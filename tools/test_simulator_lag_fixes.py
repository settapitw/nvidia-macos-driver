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
    arm("WindowServer default busy-wait budget is 1.5 ms",
        nvmtl_busy_wait_budget_ns(1, NULL) == NVMTL_BUSY_WAIT_WS_NS &&
        NVMTL_BUSY_WAIT_WS_NS == 1500000ull);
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
        /* New behavior: bounded 1.5 ms wait + 100 ms cooldown */
        if (nvmtl_busy_cooldown_active(&cd, 777, 0, 4242, now)) {
            skipped_frames++;
        } else {
            total_wait_new_ns += ws_budget;
            nvmtl_busy_cooldown_note_timeout(&cd, 777, 0, 4242, now + ws_budget);
        }
    }
    arm("180 Hz Simulator loop: new policy skips >90% of frames and keeps total wait <= 15 ms",
        skipped_frames >= 110 && total_wait_new_ns <= 15000000ull);
    arm("Negative control: old 10 ms unconditional wait exceeds entire 667 ms window (1200 ms stall)",
        total_wait_old_ns == 1200000000ull && total_wait_old_ns > 120ull * frame_ns);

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

    return fails ? 1 : 0;
}
'''

c_ok = compile_and_run_c(C_HARNESS, [ROOT / 'plugin', ROOT / 'kexts/NVRM'])
check('Compiled C harness for busy-wait, compositor priority, and privilege checks passed', c_ok)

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

# WindowServer GPU priority & kernel RS_ACCESS_NICE wiring
init_seg = vk_c.split('static int nvmtl_vk_initialize(void)')[1].split('DEVICE_FNS(LOAD_D)')[0]
prio_idx = init_seg.find('nvmtl_compositor_priority_apply(getprogname(), g_live_pre.pinned, getenv("NVMTL_WS_GPU_PRIORITY"))')
dev_idx = init_seg.find('VKCK(pvkCreateDevice(')
check('nvmtl_vk.c applies WindowServer compositor priority before vkCreateDevice',
      0 <= prio_idx < dev_idx)

acc_fn = osx2.split('NvBool NV_API_CALL os_check_access(RsAccessRight accessRight)')[1].split('\n}\n')[0]
check('os-xnu2.cpp keeps RS_ACCESS_PERFMON root-only and grants RS_ACCESS_NICE to root + WindowServer',
      'if (accessRight == RS_ACCESS_PERFMON) return os_is_administrator();' in acc_fn
      and 'if (accessRight == RS_ACCESS_NICE) return (os_is_administrator() || nvrm_uid_privileged((uint32_t)kauth_getuid())) ? NV_TRUE : NV_FALSE;' in acc_fn
      and 'return NV_FALSE;' in acc_fn
      and 'return NV_TRUE;' not in acc_fn)

print(f'\nTotal failures: {fails}')
sys.exit(1 if fails else 0)
