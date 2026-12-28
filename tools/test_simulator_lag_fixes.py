#!/usr/bin/env python3
"""Host regression tests for the Xcode Simulator desktop-drag lag fixes.

Verifies:
1. Bounded cross-process IOSurface busy-wait budget & cooldown policy (plugin/nvmtl_busy_wait_policy.h)
   and its wiring into plugin/NVMTLDevice.m (including static CFString busy keys).
2. Per-command-buffer deduplication of nvmtlSurfaceIn in plugin/NVMTLObjects.m and cleanup in
   plugin/NVMTLEventSync.m (without disturbing test_surface_publication.py's lifted region).
3. WindowServer HIGH GPU TSG interleave priority (plugin/nvmtl_game_priority.h, plugin/nvmtl_vk.c)
   and RS_ACCESS_NICE access policy for uid 88 in kexts/NVRM/os-xnu2.cpp.
"""
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
fails = 0


def check(name, ok, detail=''):
    global fails
    print(('ok   ' if ok else 'FAIL ') + name + (f' ({detail})' if detail else ''))
    if not ok:
        fails += 1


def compile_and_run_c(code, includes):
    with tempfile.TemporaryDirectory() as td:
        src = pathlib.Path(td) / 'harness.c'
        exe = pathlib.Path(td) / 'harness'
        src.write_text(code)
        cmd = ['cc', '-Wall', '-Wextra', '-Werror', '-std=c11', '-D_POSIX_C_SOURCE=200809L']
        for inc in includes:
            cmd += ['-I', str(inc)]
        cmd += [str(src), '-o', str(exe)]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            check('C harness compiled', False, res.stderr.strip())
            return False
        run = subprocess.run([str(exe)], capture_output=True, text=True)
        if run.stdout:
            print(run.stdout.rstrip())
        if run.returncode != 0:
            if run.stderr:
                print(run.stderr.rstrip(), file=sys.stderr)
            return False
        return True


# ---------------------------------------------------------------------------
# 1. Compiled C test for busy-wait policy, compositor priority, and uid policy
# ---------------------------------------------------------------------------
C_HARNESS = r'''
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "nvmtl_busy_wait_policy.h"
#include "nvmtl_game_priority.h"
#include "nvmtl_import_cache.h"
#include "nvmtl_opt_tex_cache.h"
#include "nvmtl_mem.h"
#include "nvrm_caller_policy.h"

static int fails = 0;
static void arm(const char *what, int ok)
{
    printf("%s %s\n", ok ? "ok  " : "FAIL", what);
    if (!ok) fails++;
}

static int sim_os_check_access(int right, uint32_t uid)
{
    /* Mirrors kexts/NVRM/os-xnu2.cpp os_check_access() */
    enum { RIGHT_PERFMON = 1, RIGHT_NICE = 2, RIGHT_OTHER = 3 };
    int is_admin = (uid == 0);
    if (right == RIGHT_PERFMON) return is_admin;
    if (right == RIGHT_NICE) return (is_admin || nvrm_uid_privileged(uid)) ? 1 : 0;
    return 0;
}

int main(void)
{
    /* --- Busy-wait budget --- */
    arm("WindowServer default busy-wait budget is 300 us",
        nvmtl_busy_wait_budget_ns(1, NULL) == NVMTL_BUSY_WAIT_WS_NS &&
        NVMTL_BUSY_WAIT_WS_NS == 300000ull);
    arm("Ordinary app default busy-wait budget is 10 ms",
        nvmtl_busy_wait_budget_ns(0, NULL) == NVMTL_BUSY_WAIT_APP_NS &&
        NVMTL_BUSY_WAIT_APP_NS == 10000000ull);
    arm("NVMTL_BUSY_WAIT_US=0 disables waiting",
        nvmtl_busy_wait_budget_ns(1, "0") == 0 && nvmtl_busy_wait_budget_ns(0, "0") == 0);
    arm("NVMTL_BUSY_WAIT_US=500 overrides WindowServer and app budgets",
        nvmtl_busy_wait_budget_ns(1, "500") == 500000ull &&
        nvmtl_busy_wait_budget_ns(0, "500") == 500000ull);
    arm("NVMTL_BUSY_WAIT_US accepts upper bound 100000 us",
        nvmtl_busy_wait_budget_ns(1, "100000") == 100000000ull);
    arm("NVMTL_BUSY_WAIT_US rejects invalid or over-cap values",
        nvmtl_busy_wait_budget_ns(1, "100001") == NVMTL_BUSY_WAIT_WS_NS &&
        nvmtl_busy_wait_budget_ns(1, "abc") == NVMTL_BUSY_WAIT_WS_NS &&
        nvmtl_busy_wait_budget_ns(1, "500us") == NVMTL_BUSY_WAIT_WS_NS &&
        nvmtl_busy_wait_budget_ns(0, "-5") == NVMTL_BUSY_WAIT_APP_NS);

    /* --- Busy-wait cooldown --- */
    struct nvmtl_busy_cooldown cd;
    memset(&cd, 0, sizeof cd);
    const uint64_t t0 = 1000000000ull; /* 1 s */

    arm("Cooldown initially inactive",
        !nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0));
    arm("Cooldown ignores NULL or surface_id=0 safely",
        !nvmtl_busy_cooldown_active(NULL, 42, 0, 1234, t0) &&
        !nvmtl_busy_cooldown_active(&cd, 0, 0, 1234, t0));

    nvmtl_busy_cooldown_note_timeout(&cd, 42, 0, 1234, t0);
    arm("Cooldown active right after timeout and mid-window",
        nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0) &&
        nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0 + 50000000ull) &&
        nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0 + NVMTL_BUSY_COOLDOWN_NS - 1));
    arm("Cooldown expires cleanly at 100 ms",
        !nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0 + NVMTL_BUSY_COOLDOWN_NS));
    arm("Cooldown isolated by surface_id, plane, and pid",
        !nvmtl_busy_cooldown_active(&cd, 43, 0, 1234, t0 + 1000) &&
        !nvmtl_busy_cooldown_active(&cd, 42, 1, 1234, t0 + 1000) &&
        !nvmtl_busy_cooldown_active(&cd, 42, 0, 9999, t0 + 1000));

    nvmtl_busy_cooldown_clear(&cd, 42, 0);
    arm("Cooldown clears immediately once done=1 is seen",
        !nvmtl_busy_cooldown_active(&cd, 42, 0, 1234, t0 + 1000));

    /* Eviction / slot reuse with >16 concurrent surfaces */
    memset(&cd, 0, sizeof cd);
    for (uint32_t s = 1; s <= 24; s++) {
        nvmtl_busy_cooldown_note_timeout(&cd, s, 0, 555, t0 + s * 1000ull);
    }
    int recent_active = 1;
    for (uint32_t s = 9; s <= 24; s++) {
        if (!nvmtl_busy_cooldown_active(&cd, s, 0, 555, t0 + 500000ull)) recent_active = 0;
    }
    arm("Cooldown ring retains latest 16 distinct busy surfaces cleanly", recent_active);

    /* Simulated 180 Hz WindowServer compositing loop (120 frames, ~667 ms) with continuous Simulator done=0 */
    memset(&cd, 0, sizeof cd);
    const uint64_t frame_ns = 5555555ull;
    const uint64_t ws_budget = nvmtl_busy_wait_budget_ns(1, NULL);
    uint64_t total_wait_new_ns = 0, total_wait_old_ns = 0;
    unsigned skipped_frames = 0;
    for (unsigned f = 0; f < 120; f++) {
        uint64_t now = t0 + (uint64_t)f * frame_ns;
        /* Old behavior: unconditional 10 ms wait every frame */
        total_wait_old_ns += NVMTL_BUSY_WAIT_APP_NS;
        /* New behavior: bounded 300 us wait + 100 ms cooldown */
        if (nvmtl_busy_cooldown_active(&cd, 777, 0, 4242, now)) {
            skipped_frames++;
        } else {
            total_wait_new_ns += ws_budget;
            nvmtl_busy_cooldown_note_timeout(&cd, 777, 0, 4242, now + ws_budget);
        }
    }
    arm("180 Hz Simulator loop: new policy skips >90% of frames and keeps total wait <= 3 ms",
        skipped_frames >= 110 && total_wait_new_ns <= 3000000ull);
    arm("Negative control: old 10 ms unconditional wait exceeds entire 667 ms window (1200 ms stall)",
        total_wait_old_ns == 1200000000ull && total_wait_old_ns > 120ull * frame_ns);

    /* Multi-surface 180 Hz frame cap (e.g. Simulator host + backboardd + SpringBoard + Metal view) */
    memset(&cd, 0, sizeof cd);
    uint64_t frame_waited = 0;
    uint64_t t_now = t0;
    for (uint32_t s = 100; s < 104; s++) {
        uint64_t rem = nvmtl_busy_ws_remaining_ns(&cd, ws_budget, t_now);
        if (rem) {
            uint64_t waited = rem < 120000ull ? rem : 120000ull; /* 120 us each */
            t_now += waited;
            frame_waited += waited;
            nvmtl_busy_ws_account_wait(&cd, waited, t_now);
        }
    }
    arm("Multi-surface single frame: 4 concurrent busy surfaces capped at 300 us total",
        frame_waited == ws_budget && nvmtl_busy_ws_remaining_ns(&cd, ws_budget, t_now) == 0);
    arm("Next 5 ms frame window restores full 300 us WindowServer budget",
        nvmtl_busy_ws_remaining_ns(&cd, ws_budget, t0 + NVMTL_BUSY_WS_WINDOW_NS) == ws_budget);

    /* --- Family VRAM import cache process default --- */
    arm("Import cache enabled by default in WindowServer, opt-out with 0",
        nvmtl_ic_enabled_for_process("WindowServer", NULL) == 1 &&
        nvmtl_ic_enabled_for_process("WindowServer", "") == 1 &&
        nvmtl_ic_enabled_for_process("WindowServer", "1") == 1 &&
        nvmtl_ic_enabled_for_process("WindowServer", "0") == 0);
    arm("Import cache stays opt-in for non-WindowServer processes",
        nvmtl_ic_enabled_for_process("Simulator", NULL) == 0 &&
        nvmtl_ic_enabled_for_process("backboardd", NULL) == 0 &&
        nvmtl_ic_enabled_for_process(NULL, NULL) == 0 &&
        nvmtl_ic_enabled_for_process("Simulator", "1") == 1);

    /* --- Compositor GPU priority --- */
    arm("Compositor priority applies to WindowServer when unpinned",
        nvmtl_compositor_priority_decide("WindowServer", 0, NULL) == 1 &&
        nvmtl_compositor_priority_decide("WindowServer", 0, "1") == 1);
    arm("Compositor priority refuses non-WindowServer processes",
        nvmtl_compositor_priority_decide("Simulator", 0, NULL) == 0 &&
        nvmtl_compositor_priority_decide("backboardd", 0, NULL) == 0 &&
        nvmtl_compositor_priority_decide("SpringBoard", 0, NULL) == 0 &&
        nvmtl_compositor_priority_decide("", 0, NULL) == 0 &&
        nvmtl_compositor_priority_decide(NULL, 0, NULL) == 0);
    arm("Compositor priority respects user_pinned and NVMTL_WS_GPU_PRIORITY=0 opt-out",
        nvmtl_compositor_priority_decide("WindowServer", 1, NULL) == 0 &&
        nvmtl_compositor_priority_decide("WindowServer", 0, "0") == 0);

    unsetenv("NVRM_TSG_Q0_HIGH");
    int applied = nvmtl_compositor_priority_apply("WindowServer", 0, NULL);
    arm("Compositor priority apply sets NVRM_TSG_Q0_HIGH=1 for WindowServer",
        applied == 1 && getenv("NVRM_TSG_Q0_HIGH") && !strcmp(getenv("NVRM_TSG_Q0_HIGH"), "1"));

    setenv("NVRM_TSG_Q0_HIGH", "0", 1);
    nvmtl_compositor_priority_apply("WindowServer", 0, NULL);
    arm("Negative control: apply never overwrites an existing NVRM_TSG_Q0_HIGH",
        getenv("NVRM_TSG_Q0_HIGH") && !strcmp(getenv("NVRM_TSG_Q0_HIGH"), "0"));

    unsetenv("NVRM_TSG_Q0_HIGH");
    arm("Non-WindowServer apply leaves NVRM_TSG_Q0_HIGH unset",
        nvmtl_compositor_priority_apply("backboardd", 0, NULL) == 0 &&
        getenv("NVRM_TSG_Q0_HIGH") == NULL);

    /* --- O(1) hash indexes in nvmtl_mem.h (nvmtl_mm_by_mem / nvmtl_mb_find) --- */
    {
        nvmtl_mm_state *mm = calloc(1, sizeof *mm);
        nvmtl_mb_state *mb = calloc(1, sizeof *mb);
        for (uintptr_t i = 1; i <= 5000; i++) {
            nvmtl_mm_add(mm, (const void *)(0x100000 + i * 16), 0x200000000ull + i * 4096, 4096, 0, "test", i);
        }
        nvmtl_mm_entry *m1 = nvmtl_mm_by_mem(mm, (const void *)(0x100000 + 1 * 16));
        nvmtl_mm_entry *m5000 = nvmtl_mm_by_mem(mm, (const void *)(0x100000 + 5000 * 16));
        nvmtl_mm_entry *mmiss = nvmtl_mm_by_mem(mm, (const void *)0xdeadbeef);
        nvmtl_mm_add(mm, (const void *)(0x100000 + 1 * 16), 0x900000000ull, 8192, 0, "reused", 5001);
        nvmtl_mm_entry *m1_new = nvmtl_mm_by_mem(mm, (const void *)(0x100000 + 1 * 16));
        nvmtl_mm_died(mm, (const void *)(0x100000 + 5000 * 16), 5002);
        arm("nvmtl_mm_by_mem resolves oldest, newest, reused, died, and missing handles via hash index",
            m1 && m1->seq == 1 && m5000 && m5000->died == 5002 && mmiss == NULL &&
            m1_new && m1_new->base == 0x900000000ull && m1_new->seq == 5001);

        /* Wrap past NVMTL_MB_N (4096) entries in the ring */
        for (uintptr_t i = 1; i <= NVMTL_MB_N + 100; i++) {
            nvmtl_mb_note(mb, (const void *)(0x200000 + i * 16), (const void *)0xaa, (uint64_t)i * 64);
        }
        const void *om = NULL; uint64_t oo = 0;
        int expired_old = nvmtl_mb_find(mb, (const void *)(0x200000 + 50 * 16), &om, &oo);
        int hit_edge = nvmtl_mb_find(mb, (const void *)(0x200000 + 101 * 16), &om, &oo) && oo == 101 * 64;
        int hit_newest = nvmtl_mb_find(mb, (const void *)(0x200000 + (NVMTL_MB_N + 100) * 16), &om, &oo) && oo == (NVMTL_MB_N + 100) * 64;
        int miss_never = nvmtl_mb_find(mb, (const void *)0xbadc0de, &om, &oo);
        /* Re-note same image handle -> newest offset wins */
        nvmtl_mb_note(mb, (const void *)(0x200000 + (NVMTL_MB_N + 100) * 16), (const void *)0xbb, 777);
        int hit_rebind = nvmtl_mb_find(mb, (const void *)(0x200000 + (NVMTL_MB_N + 100) * 16), &om, &oo) && om == (const void *)0xbb && oo == 777;
        arm("nvmtl_mb_find ring hash expires wrapped entries, finds live/rebound entries, and misses unknown",
            expired_old == 0 && hit_edge && hit_newest && miss_never == 0 && hit_rebind);
        free(mm->e); free(mm); free(mb);
    }

    /* --- RS_ACCESS_NICE / RS_ACCESS_PERFMON privilege separation --- */
    arm("os_check_access: root (uid 0) gets PERFMON and NICE, refused unknown",
        sim_os_check_access(1, 0) == 1 &&
        sim_os_check_access(2, 0) == 1 &&
        sim_os_check_access(3, 0) == 0);
    arm("os_check_access: _windowserver (uid 88) gets NICE only, refused PERFMON",
        sim_os_check_access(1, kNvWindowServerUid) == 0 &&
        sim_os_check_access(2, kNvWindowServerUid) == 1 &&
        sim_os_check_access(3, kNvWindowServerUid) == 0);
    arm("os_check_access: ordinary user (uid 501) refused both PERFMON and NICE",
        sim_os_check_access(1, 501) == 0 &&
        sim_os_check_access(2, 501) == 0 &&
        sim_os_check_access(3, 501) == 0);

    /* --- Optimal texture recycle cache (nvmtl_opt_tex_cache.h) --- */
    {
        arm("OTC defaults ON for WindowServer and core macOS UI processes, opt-out with 0, opt-in for other processes",
            nvmtl_otc_default_on("WindowServer", NULL) == 1 &&
            nvmtl_otc_default_on("Dock", NULL) == 1 &&
            nvmtl_otc_default_on("ControlCenter", NULL) == 1 &&
            nvmtl_otc_default_on("Finder", NULL) == 1 &&
            nvmtl_otc_default_on("SystemUIServer", NULL) == 1 &&
            nvmtl_otc_default_on("NotificationCenter", NULL) == 1 &&
            nvmtl_otc_default_on("WindowServer", "0") == 0 &&
            nvmtl_otc_default_on("ControlCenter", "0") == 0 &&
            nvmtl_otc_default_on("Simulator", NULL) == 0 &&
            nvmtl_otc_default_on("Simulator", "1") == 1 &&
            nvmtl_otc_default_on(NULL, NULL) == 0);
        arm("OTC budget scales by VRAM size",
            nvmtl_otc_budget_bytes(4ull << 30) == (32u << 20) &&
            nvmtl_otc_budget_bytes(8ull << 30) == (64u << 20));

        nvmtl_otc c;
        memset(&c, 0, sizeof c);
        nvmtl_otc_key k1 = { 512, 512, 44, 4, 0, 4, 0, 2, 1 };
        nvmtl_otc_key k2 = { 512, 512, 44, 4, 0, 5, 0, 2, 1 };
        uint64_t p1 = 0x1111, p2 = 0x2222, p3 = 0x3333, out = 0;
        uint64_t ev[8] = {0};
        unsigned nev = 99;
        int ok1 = nvmtl_otc_put(&c, &k1, 1u << 20, 1000, 3u << 20, &p1, sizeof p1, ev, 8, &nev);
        int ok2 = nvmtl_otc_put(&c, &k1, 1u << 20, 2000, 3u << 20, &p2, sizeof p2, ev, 8, &nev);
        arm("OTC parks matching entries and does not evict under budget",
            ok1 == 1 && ok2 == 1 && nev == 0 && c.count == 2 && c.bytes == (2u << 20));

        int miss_other = nvmtl_otc_take(&c, &k2, &out, sizeof out);
        int hit_lifo = nvmtl_otc_take(&c, &k1, &out, sizeof out) && out == p2;
        arm("OTC matches all key fields and pops LIFO",
            miss_other == 0 && hit_lifo == 1 && c.count == 1 && c.bytes == (1u << 20));

        /* Budget eviction: 1 MiB already parked (p1), adding 2.5 MiB into 3 MiB budget evicts p1 */
        int ok3 = nvmtl_otc_put(&c, &k2, (5u << 19), 3000, 3u << 20, &p3, sizeof p3, ev, 8, &nev);
        arm("OTC evicts oldest entry when exceeding byte budget",
            ok3 == 1 && nev == 1 && ev[0] == p1 && c.count == 1 && c.bytes == (5u << 19));

        /* Oversized single entry is refused without disturbing existing entries */
        uint64_t pbig = 0x4444;
        int okbig = nvmtl_otc_put(&c, &k1, (17u << 20), 4000, 64u << 20, &pbig, sizeof pbig, ev, 8, &nev);
        arm("OTC refuses entries larger than max single image size",
            okbig == 0 && nev == 0 && c.count == 1);

        /* TTL expiry sweeps old entries and keeps fresh ones */
        uint64_t exp[8] = {0};
        unsigned nexp0 = nvmtl_otc_expire(&c, 5000, 4000, exp, sizeof exp[0], 8);
        unsigned nexp1 = nvmtl_otc_expire(&c, 7000, 4000, exp, sizeof exp[0], 8);
        arm("OTC expires entries only once TTL has elapsed",
            nexp0 == 0 && nexp1 == 1 && exp[0] == p3 && c.count == 0 && c.bytes == 0);
    }

    return fails ? 1 : 0;
}
'''

c_ok = compile_and_run_c(C_HARNESS, [ROOT / 'plugin', ROOT / 'kexts/NVRM'])
check('Compiled C harness for busy-wait, import cache, mem/bind hash, compositor priority, and privilege checks passed', c_ok)

# ---------------------------------------------------------------------------
# 2. Source-wiring checks
# ---------------------------------------------------------------------------
dev_m = (ROOT / 'plugin/NVMTLDevice.m').read_text()
obj_h = (ROOT / 'plugin/NVMTLObjects.h').read_text()
obj_m = (ROOT / 'plugin/NVMTLObjects.m').read_text()
evt_m = (ROOT / 'plugin/NVMTLEventSync.m').read_text()
vk_c = (ROOT / 'plugin/nvmtl_vk.c').read_text()
osx2 = (ROOT / 'kexts/NVRM/os-xnu2.cpp').read_text()

# NVMTLDevice.m wiring
inc_lock = dev_m.find('#include <os/lock.h>')
inc_pol = dev_m.find('#include "nvmtl_busy_wait_policy.h"')
check('NVMTLDevice.m includes <os/lock.h> before nvmtl_busy_wait_policy.h',
      0 <= inc_lock < inc_pol)

vram_tag_seg = dev_m[dev_m.index('nvmtl_vram_tag_key_get('):inc_lock]
check('NVMTLDevice.m uses static CFSTR VRAM tag keys for planes 0..3',
      'CFSTR("NVMTLVramAt:p0")' in vram_tag_seg and 'nvmtl_vram_tag_key_get(' in vram_tag_seg)

busy_seg = dev_m[inc_pol:dev_m.index('// Shared family-VRAM imports', inc_pol)]
check('NVMTLDevice.m uses static CFSTR busy keys for planes 0..3',
      'CFSTR("NVMTLBusyAt:p0")' in busy_seg and 'nvmtl_busy_key_get(' in busy_seg)
check('NVMTLDevice.m wires bounded budget, frame cap, and cooldown with unfair lock in nvmtl_busy_wait',
      all(tok in busy_seg for tok in (
          'nvmtl_busy_wait_budget_ns(',
          'nvmtl_busy_ws_remaining_ns(',
          'nvmtl_busy_ws_account_wait(',
          'nvmtl_busy_cooldown_active(',
          'nvmtl_busy_cooldown_note_timeout(',
          'nvmtl_busy_cooldown_clear(',
          'os_unfair_lock_lock(&g_busy_cd_lock)',
      )))

ic_seg = dev_m[dev_m.index('// Shared family-VRAM imports', inc_pol):dev_m.index('static int nvmtl_surface_image_create(', inc_pol)]
check('NVMTLDevice.m enables import cache via nvmtl_ic_enabled_for_process and rate-limits expiry',
      'nvmtl_ic_enabled_for_process(getprogname(), e)' in ic_seg
      and 'g_ic_last_expire_ns' in ic_seg)

# Per-CB nvmtlSurfaceIn deduplication wiring
check('NVMTLObjects.h declares _surfSyncedInCb on NVMTLCommandBuffer',
      'NSMutableSet *_surfSyncedInCb;' in obj_h)

cb_fn = obj_m.split('static void nvmtl_surface_in_for_cb(')[1].split('\n}\n')[0]
check('nvmtl_surface_in_for_cb skips repeated sync when already synced in same CB and seed unchanged',
      '[cb->_surfSyncedInCb containsObject:r]' in cb_fn
      and 'IOSurfaceGetSeed(r->_surf) == r->_surfSeed' in cb_fn
      and '[cb->_surfSyncedInCb addObject:r];' in cb_fn)

# Ensure test_surface_publication.py's lifted region still matches its invariant
y0 = obj_m.index('- (void)nvmtlY422SurfaceIn {')
y1 = obj_m.index('\n}\n', y0) + 3
check('NVMTLObjects.m preserves nvmtlY422SurfaceIn -> nvmtlSurfaceIn adjacency for test_surface_publication.py',
      obj_m[y1:].startswith('- (void)nvmtlSurfaceIn {'))

finish_fn = evt_m.split('- (void)nvmtlFinishExecution:')[1].split('\n}\n')[0]
check('NVMTLEventSync.m clears _surfSyncedInCb on command-buffer completion',
      '[_surfSyncedInCb removeAllObjects]; _surfSyncedInCb = nil;' in finish_fn)

check('NVMTLEventSync.m gives nvmtl.execution QOS_CLASS_USER_INTERACTIVE',
      'dispatch_queue_create("nvmtl.execution", dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL, QOS_CLASS_USER_INTERACTIVE, 0))' in evt_m)

# WindowServer GPU priority & address snapshot caching in nvmtl_vk.c
init_seg = vk_c.split('static int nvmtl_vk_initialize(void)')[1].split('DEVICE_FNS(LOAD_D)')[0]
prio_idx = init_seg.find('nvmtl_compositor_priority_apply(getprogname(), g_live_pre.pinned, getenv("NVMTL_WS_GPU_PRIORITY"))')
dev_idx = init_seg.find('VKCK(pvkCreateDevice(')
check('nvmtl_vk.c applies WindowServer compositor priority before vkCreateDevice',
      0 <= prio_idx < dev_idx)

snap_fn = vk_c.split('static int nvmtl_address_snapshot(')[1].split('\n}\n')[0]
check('nvmtl_address_snapshot caches addresses and stages table on stack with buf_hi/tex_hi',
      'g_dummyAddr' in snap_fn and 'page->address' in snap_fn
      and 't->buf_hi[which]' in snap_fn and 't->tex_hi[which]' in snap_fn
      and 'memcpy(addresses, tmp, sizeof tmp);' in snap_fn)

# Kernel RS_ACCESS_NICE wiring
acc_fn = osx2.split('NvBool NV_API_CALL os_check_access(RsAccessRight accessRight)')[1].split('\n}\n')[0]
check('os-xnu2.cpp keeps RS_ACCESS_PERFMON root-only and grants RS_ACCESS_NICE to root + WindowServer',
      'if (accessRight == RS_ACCESS_PERFMON) return os_is_administrator();' in acc_fn
      and 'if (accessRight == RS_ACCESS_NICE) return (os_is_administrator() || nvrm_uid_privileged((uint32_t)kauth_getuid())) ? NV_TRUE : NV_FALSE;' in acc_fn
      and 'return NV_FALSE;' in acc_fn
      and 'return NV_TRUE;' not in acc_fn)

# Optimal texture recycle cache + WindowServer default NVMTL_IMAGE_POOL wiring
check('NVMTLDevice.m wires optimal texture recycle park into newTextureWithDescriptor:',
      'nvmtl_otc_take_image(&okey, &t->_i)' in dev_m and 't->_oparkable = YES;' in dev_m)
check('NVMTLObjects.m parks eligible optimal textures on dealloc before nvmtl_vk_image_destroy',
      'nvmtl_otc_put_image(&_i, &_okey);' in obj_m)
img_pool_fn = vk_c.split('static int image_pool_bind(nvk_image *out)')[1].split('\n}\n')[0]
check('nvmtl_vk.c defaults NVMTL_IMAGE_POOL on for WindowServer with 24 MiB cap and NVMTL_IMAGE_POOL=0 opt-out',
      '!strcmp(pn, "WindowServer")' in img_pool_fn and "e[0] != '0'" in img_pool_fn
      and 'NVMTL_WS_IMG_POOL_MAX' in img_pool_fn and 'mr->size > max_bytes' in img_pool_fn
      and '#define NVMTL_WS_IMG_POOL_MAX (24u << 20)' in vk_c)

# Global descriptor set recycle pool wiring
vk_h = (ROOT / 'plugin/nvmtl_vk.h').read_text()
check('nvmtl_vk.h carries kind on nvk_setref and stores nvk_setref in dcache',
      'typedef struct { void *pool, *set; uint8_t kind; } nvk_setref;' in vk_h
      and 'nvk_setref dcache[32];' in vk_h)
retire_fn = vk_c.split('static void nvmtl_cmd_retire(nvk_cmdbuf *c)')[1].split('\n}\n')[0]
check('nvmtl_vk.c recycles eligible descriptor sets on retire only when keep > 0',
      'nvmtl_desc_free_refs_locked(c->dcache, c->ndcache, 1);' in retire_fn
      and 'nvmtl_desc_free_refs_locked(c->sets, c->nsets, keep > 0);' in retire_fn
      and 'g_desc_free[gl][--g_desc_nfree[gl]]' in vk_c)

# Direct ivars in NVMTLEmbedded.m + NVMTLResSet 64-slot hash cache + encoder _lastRetainedPs
emb_m = (ROOT / 'plugin/NVMTLEmbedded.m').read_text()
check('NVMTLEmbedded.m caches static samplers and embedded plan on NVMTLFunction ivars without objc_getAssociatedObject',
      'objc_getAssociatedObject' not in emb_m
      and 'fn->_staticSamplersReady' in emb_m
      and 'fn->_embeddedPlanReady' in emb_m
      and 'fn->_staticKeepMask' in emb_m
      and 'fn->_embeddedKeepMask' in emb_m)
check('NVMTLObjects.h/m use 64-slot O(1) direct-mapped cache in NVMTLResSet, cached stage functions, and _lastRetainedPs',
      'const void *_mru[64];' in obj_h
      and 'NVMTLRenderPipelineState *_lastRetainedPs;' in obj_h
      and 'nvmtl_resset_slot(' in obj_m
      and 'if (selected != _lastRetainedPs)' in obj_m
      and 'if (p != _lastRetainedPs)' in obj_m
      and '_ps->_descVert' in obj_m and '_ps->_descFrag' in obj_m)

# Kernel NVRM event wakeup elision and os_map_kernel_space chat gating
nvrm_cpp = (ROOT / 'kexts/NVRM/NVRM.cpp').read_text()
osx_cpp = (ROOT / 'kexts/NVRM/os-xnu.cpp').read_text()
post_fn = nvrm_cpp.split('nv_post_event(nv_event_t *event')[1].split('\n}\n')[0]
wait_fn = nvrm_cpp.split('NVRMUserClient::sWaitEvent(')[1].split('\n}\n')[0]
map_fn = osx_cpp.split('void *NV_API_CALL os_map_kernel_space(')[1].split('NvU64 nv_xnu_phys_for_kernel_va')[0]
check('NVRM.cpp elides thread_wakeup in nv_post_event when fEvtWaiters == 0 with seq_cst Dekker ordering',
      'volatile SInt32 fEvtWaiters = 0;' in nvrm_cpp
      and '__atomic_add_fetch(&c->fEvtSeq, 1u, __ATOMIC_SEQ_CST)' in post_fn
      and '__atomic_load_n(&c->fEvtWaiters, __ATOMIC_SEQ_CST) > 0' in post_fn
      and '__atomic_add_fetch(&me->fEvtWaiters, 1, __ATOMIC_SEQ_CST)' in wait_fn
      and '__atomic_sub_fetch(&me->fEvtWaiters, 1, __ATOMIC_SEQ_CST)' in wait_fn)
check('os-xnu.cpp gates normal os_map_kernel_space kprintf behind nv_xnu_chat() while keeping error logs unconditional',
      'if (nv_xnu_chat()) kprintf("NVRM-xnu: >os_map_kernel_space' in map_fn
      and 'if (nv_xnu_chat()) kprintf("NVRM-xnu:   mapped ->' in map_fn
      and 'kprintf("NVRM-xnu:   withPhysicalAddress FAILED' in map_fn)

# Draw/compositor hot-path caching & allocation elision
bda_fn = vk_c.split('uint64_t nvmtl_vk_buffer_address(nvk_buffer *b)')[1].split('\n}\n')[0]
check('nvmtl_vk.h/c cache buffer device address atomically on nvk_buffer.bda',
      'uint64_t bda;' in vk_h
      and '__atomic_load_n(&b->bda, __ATOMIC_RELAXED)' in bda_fn
      and '__atomic_store_n(&b->bda, a, __ATOMIC_RELAXED)' in bda_fn)

snap_md_fn = vk_c.split('static VkDescriptorSet nvmtl_snapshot_set_md(')[-1].split('\nstatic VkDescriptorSet nvmtl_snapshot_set_c(')[0]
check('nvmtl_snapshot_set_md walks active descriptor bits with __builtin_ctzll',
      '__builtin_ctzll(bits)' in snap_md_fn and 'bi[nbi++]' in snap_md_fn and 'ii[nii++]' in snap_md_fn)

check('nvmtl_vk.c deduplicates fetch sets, index/vertex buffers, and graphics dynamic state',
      all(tok in vk_c for tok in (
          'static void nvmtl_bind_graphics_fetch_set(',
          'nvmtl_bind_index_buffer(',
          'c->dyn_vp_valid',
          'c->dyn_sc_valid',
          'c->dyn_cull_valid',
          'c->dyn_topo_valid',
          'c->dyn_depth_valid',
          'c->dyn_st_valid',
          'c->dyn_st_ref_valid',
          'c->dyn_blend_valid',
          'c->dyn_dbias_valid',
          'c->dyn_poly_valid',
          'c->dyn_prov_valid',
          'c->dyn_dclip_valid',
          'c->vb_valid',
          '!strcmp(pn, "ControlCenter")',
      )))

check('NVMTLEmbedded.m uses flat static sampler arrays and parked sampler fast-paths',
      'uint32_t _staticSlots[32]; __strong id _staticObjs[32]; uint32_t _staticCount;' in obj_h
      and 'nvmtl_vk_parked_samplers_empty(&cb->_c, set)' in emb_m
      and 'nvmtl_vk_parked_sampler_is(&cb->_c, set, slot, &s->_s)' in emb_m)

end_fn = obj_m.split('- (void)endEncoding {')[1].split('\n- (void)setViewport:')[0]
check('NVMTLObjects.m guards endEncoding visibility dict, lazy-allocates pixel sampler dicts, and skips unchanged buffer binds',
      'if (_visRecords.count)' in end_fn
      and 'if (ps || _fragmentSamplers)' in obj_m
      and 'if (ps || _vertexSamplers)' in obj_m
      and 'if (sameObj && i < 29 && _vbufOff[i] == off && !nvmtl_hz_mode() && !nvmtl_trace_on()) return;' in obj_m
      and 'if (sameObj && i < 31 && _fbufOff[i] == off && !nvmtl_hz_mode() && !nvmtl_trace_on()) return;' in obj_m)

print(f'\nTotal failures: {fails}')
sys.exit(1 if fails else 0)
