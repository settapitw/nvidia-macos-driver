#!/usr/bin/env python3
"""Host verification for RTX 3050 high-refresh desktop lag fixes:
  1. Unplaced 256 MB BAR1 enables zero-copy flips (nvrmAutoGoFlipAllowed), while <256 MB stays on copy path.
  2. A registered hardware vblank callback that goes silent after a mode switch or DPMS wake is unregistered and
     re-registered (nvrmHwVblStaleDue, vblFire, reflip, switchMode).
  3. flipWake + waitFlipDone synchronize via sFlipWakeEv under sFlipWaitLock so a flip-occurred event arriving
     between getFlipPendingStatus and IOLockSleepDeadline is never lost (no 250 us stall per race), and vramGrant
     releases NVRMDisplayGate across nvu_zero_wide so BAR1 clears do not stall 180 Hz flips.
  4. nv_iop_convert_row copies BGRA -> 8-bit scanout with 64-bit stores across all alignments and odd widths."""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[1])
nvrm_cpp = (root / "kexts/NVRM/NVRM.cpp").read_text(encoding="utf-8")
fb_cpp = (root / "kexts/NVRMFB/fb/nvrm-fb.cpp").read_text(encoding="utf-8")
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("ok   " if ok else "FAIL ") + name + (f" ({detail})" if detail and not ok else ""))
    if not ok:
        fails += 1


cxx = os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
cc = os.environ.get("CC") or shutil.which("clang") or shutil.which("cc")

# --- 1. Unplaced 256 MB BAR1 flip policy ---
check("NVRM::autoGo consults nvrmAutoGoFlipAllowed",
      "nvrmAutoGoFlipAllowed(s->fBar1Placed, bar1MB)" in nvrm_cpp)

policy_harness = r'''
#include <cstdio>
#include "nvrm_startup_policy.h"
int main() {
    int bad = 0;
#ifdef CONTROL_512
    auto fn = [](bool placed, unsigned long long mb) { return placed || mb >= 512; };
#else
    auto fn = nvrmAutoGoFlipAllowed;
#endif
    if (!fn(false, 256)) { puts("FAIL unplaced 256 MB BAR1 blocked flip"); bad++; }
    if (!fn(false, 512)) { puts("FAIL unplaced 512 MB BAR1 blocked flip"); bad++; }
    if (!fn(false, 8192)) { puts("FAIL unplaced 8 GB BAR1 blocked flip"); bad++; }
    if (!fn(true, 256))  { puts("FAIL placed 256 MB BAR1 blocked flip"); bad++; }
    if (!fn(true, 64))   { puts("FAIL placed 64 MB BAR1 blocked flip"); bad++; }
    if (fn(false, 128))  { puts("FAIL unplaced 128 MB BAR1 allowed flip"); bad++; }
    if (fn(false, 64))   { puts("FAIL unplaced 64 MB BAR1 allowed flip"); bad++; }
    if (fn(false, 0))    { puts("FAIL unplaced 0 MB BAR1 allowed flip"); bad++; }
    return bad;
}
'''

# --- 2. Silent hardware vblank recovery ---
vbl_start = fb_cpp.index("void NVRMNVDAFramebuffer::vblFire(")
vbl_body = fb_cpp[vbl_start:fb_cpp.index("\n}\n", vbl_start)]
reflip_start = fb_cpp.index("bool NVRMNVDAFramebuffer::reflip()")
reflip_body = fb_cpp[reflip_start:fb_cpp.index("\n}\n", reflip_start)]
check("vblFire checks nvrmHwVblStaleDue and re-requests hw vblank",
      "nvrmHwVblStaleDue(" in vbl_body and "unregisterVblankIntrCallback(" in vbl_body and "me->fHwVblWanted = true;" in vbl_body)
check("reflip resets fHwVblTries and fHwVblSilentTicks on wake",
      "fHwVblTries = 0; fHwVblSilentTicks = 0;" in reflip_body)

hwvbl_harness = r'''
#include <cstdio>
#include "nvrm-fb-safety.h"
int main() {
    int bad = 0;
#ifdef CONTROL_NEVER_RECOVER
    auto fn = [](bool, bool, unsigned, unsigned, unsigned) { return false; };
#else
    auto fn = nvrmHwVblStaleDue;
#endif
    if (fn(true, true, kNvrmHwVblStaleTicks - 1, 0, 12)) { puts("FAIL triggered before threshold"); bad++; }
    if (!fn(true, true, kNvrmHwVblStaleTicks, 0, 12))    { puts("FAIL did not trigger at threshold"); bad++; }
    if (!fn(true, true, kNvrmHwVblStaleTicks, 11, 12))   { puts("FAIL did not trigger on last retry"); bad++; }
    if (fn(true, true, kNvrmHwVblStaleTicks, 12, 12))    { puts("FAIL exceeded retry budget"); bad++; }
    if (fn(false, true, kNvrmHwVblStaleTicks, 0, 12))    { puts("FAIL triggered with no callback"); bad++; }
    if (fn(true, false, kNvrmHwVblStaleTicks, 0, 12))    { puts("FAIL triggered on inactive/sleeping head"); bad++; }
    return bad;
}
'''

# --- 3. flipWake / waitFlipDone lost-wakeup race + vramGrant lock release ---
w0 = fb_cpp.index("static IOLock *sFlipWaitLock;")
w1 = fb_cpp.index("\n}\n", fb_cpp.index("bool NVRMNVDAFramebuffer::waitFlipDone(uint64_t limitUs)")) + 3
waiter_src = fb_cpp[w0:w1]
waiter_methods = waiter_src[waiter_src.index("void NVRMNVDAFramebuffer::flipWake"):].replace("NVRMNVDAFramebuffer::", "")
waiter_statics = waiter_src[:waiter_src.index("void NVRMNVDAFramebuffer::flipWake")]
waiter_control = waiter_methods.replace("if (__atomic_load_n(&sFlipWakeEv[h], __ATOMIC_ACQUIRE) == gen)\n            ", "")
check("waitFlipDone negative control differs from shipped code", waiter_control != waiter_methods)

vg_start = fb_cpp.index("bool NVRMNVDAFramebuffer::vramGrant(")
vg_body = fb_cpp[vg_start:fb_cpp.index("\n}\n", vg_start)]
check("vramGrant unlocks NVRMDisplayGate around nvu_zero_wide and relocks before publishing",
      vg_body.index("gate.unlock();") < vg_body.index("nvu_zero_wide(kva") < vg_body.index("gate.relock();") < vg_body.index("gAllocations.insert("))

wake_fixture = r'''
#include <cassert>
#include <cstdint>
#include <cstdio>
using SInt32 = int32_t; using NvBool = bool;
enum { NV_TRUE = 1, NV_FALSE = 0, NVKMS_KAPI_LAYER_PRIMARY_IDX = 0 };
static int64_t gClock = 0;
static uint64_t mach_absolute_time() { gClock += 1000; return (uint64_t)gClock; }
static void IOSleep(unsigned ms) { gClock += (int64_t)ms * 1000000; }
enum { kMicrosecondScale = 1000, THREAD_UNINT = 0 };
using event_t = void *;
struct IOLock { int held = 0; };
static IOLock gLock;
static IOLock *IOLockAlloc() { return &gLock; }
static void IOLockFree(IOLock *) {}
static bool OSCompareAndSwapPtr(void *o, void *n, void *volatile *p) { if (*p != o) return false; *p = n; return true; }
static void IOLockLock(IOLock *l) { assert(!l->held); l->held = 1; }
static void IOLockUnlock(IOLock *l) { assert(l->held); l->held = 0; }
static int gWakes = 0, gSleeps = 0;
static void IOLockWakeup(IOLock *l, event_t, bool) { assert(l->held); gWakes++; }
static void clock_interval_to_deadline(uint64_t v, uint64_t scale, uint64_t *out) { *out = (uint64_t)gClock + v * scale; }
static int IOLockSleepDeadline(IOLock *l, event_t, uint64_t deadline, int) {
    assert(l->held); gSleeps++; if ((int64_t)deadline > gClock) gClock = (int64_t)deadline; return 0; }
STATICS
struct FB;
static FB *gCurFb = nullptr;
struct Kms {
    int polls = 0;
    bool raceOnPoll1 = true;
    bool getFlipPendingStatus(void *, unsigned head, int, NvBool *pending);
};
struct FB {
    Kms *fKms = nullptr; void *fDev = this; unsigned fHead = 0;
    METHODS
};
bool Kms::getFlipPendingStatus(void *, unsigned head, int, NvBool *pending) {
    polls++;
    if (polls == 1) {
        *pending = NV_TRUE;
        // Simulate flip-occurred firing right after getFlipPendingStatus reads pending=TRUE,
        // before waitFlipDone enters IOLockSleepDeadline.
        if (raceOnPoll1 && gCurFb) gCurFb->flipWake(head);
        return true;
    }
    *pending = NV_FALSE;
    return true;
}
int main() {
    Kms k; FB fb; fb.fKms = &k; gCurFb = &fb;
    assert(fb.waitFlipDone(6944));
    assert(k.polls == 2);
    assert(gWakes == 1);
    assert(gSleeps == 0 && "lost wakeup caused an unnecessary 250 us sleep");
    // Normal pending case (no race wake): sleeps until next poll.
    k.polls = 0; k.raceOnPoll1 = false; gSleeps = 0;
    assert(fb.waitFlipDone(6944));
    assert(k.polls == 2 && gSleeps == 1);
    puts("OK");
    return 0;
}
'''

# --- 4. Wide 64-bit BGRA copy-path row converter ---
pixel_harness = r'''
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "nv_iop_pixel.h"
int main(void) {
    const unsigned lens[] = { 0, 1, 2, 3, 4, 5, 7, 8, 9, 15, 16, 17, 63, 64, 65, 1920 };
    static uint32_t sbuf[2048], dbuf[2048];
    const uint32_t canary = 0xDEADBEEFu;
    int bad = 0;
    for (unsigned so = 0; so < 2; so++) {
        for (unsigned d0 = 0; d0 < 2; d0++) {
            for (unsigned li = 0; li < sizeof(lens) / sizeof(lens[0]); li++) {
                const unsigned n = lens[li];
                for (unsigned i = 0; i < 2048; i++) { sbuf[i] = 0x10000000u + i * 0x010203u; dbuf[i] = canary; }
                uint32_t *dst = dbuf + 1 + d0;
                const uint32_t *src = sbuf + 1 + so;
                if (nv_iop_convert_row(dst, src, n, NV_IOP_FMT_BGRA, 0) != 0) { bad++; continue; }
                if (dst[-1] != canary || dst[n] != canary) { printf("FAIL canary so=%u do=%u n=%u\n", so, d0, n); bad++; }
                for (unsigned i = 0; i < n; i++) {
                    if (dst[i] != src[i]) { printf("FAIL mismatch so=%u do=%u n=%u i=%u\n", so, d0, n, i); bad++; break; }
                }
            }
        }
    }
    return bad;
}
'''

with tempfile.TemporaryDirectory() as d:
    td = pathlib.Path(d)

    # 1. Policy + control
    (td / "pol.cpp").write_text(policy_harness)
    subprocess.run([cxx, "-std=c++17", "-Wall", "-Werror", "-I", str(root / "kexts/NVRM"), str(td / "pol.cpp"), "-o", str(td / "pol")], check=True)
    r = subprocess.run([str(td / "pol")], capture_output=True, text=True)
    check("nvrmAutoGoFlipAllowed admits unplaced 256 MB BAR1 and refuses <256 MB", r.returncode == 0, r.stdout.strip())
    subprocess.run([cxx, "-std=c++17", "-DCONTROL_512", "-I", str(root / "kexts/NVRM"), str(td / "pol.cpp"), "-o", str(td / "pol_ctl")], check=True)
    rc = subprocess.run([str(td / "pol_ctl")], capture_output=True, text=True)
    check("negative control (512 MB cutoff) fails on unplaced 256 MB BAR1", rc.returncode != 0)

    # 2. Stale hw vblank + control
    (td / "vbl.cpp").write_text(hwvbl_harness)
    subprocess.run([cxx, "-std=c++17", "-Wall", "-Werror", "-I", str(root / "kexts/NVRMFB/fb"), str(td / "vbl.cpp"), "-o", str(td / "vbl")], check=True)
    r = subprocess.run([str(td / "vbl")], capture_output=True, text=True)
    check("nvrmHwVblStaleDue triggers at 60 silent ticks on active heads within retry budget", r.returncode == 0, r.stdout.strip())
    subprocess.run([cxx, "-std=c++17", "-DCONTROL_NEVER_RECOVER", "-I", str(root / "kexts/NVRMFB/fb"), str(td / "vbl.cpp"), "-o", str(td / "vbl_ctl")], check=True)
    rc = subprocess.run([str(td / "vbl_ctl")], capture_output=True, text=True)
    check("negative control (no stale hw vblank recovery) fails", rc.returncode != 0)

    # 3. flipWake / waitFlipDone + control
    (td / "wake.cpp").write_text(wake_fixture.replace("STATICS", waiter_statics).replace("METHODS", waiter_methods))
    subprocess.run([cxx, "-std=c++17", "-Wall", "-Werror", str(td / "wake.cpp"), "-o", str(td / "wake")], check=True)
    r = subprocess.run([str(td / "wake")], capture_output=True, text=True)
    check("waitFlipDone never loses a flipWake event between poll and sleep", r.returncode == 0 and r.stdout.strip() == "OK", r.stderr.strip())
    (td / "wake_ctl.cpp").write_text(wake_fixture.replace("STATICS", waiter_statics).replace("METHODS", waiter_control))
    subprocess.run([cxx, "-std=c++17", str(td / "wake_ctl.cpp"), "-o", str(td / "wake_ctl")], check=True)
    rc = subprocess.run([str(td / "wake_ctl")], capture_output=True, text=True)
    check("negative control (waitFlipDone without wake generation check) fails", rc.returncode != 0)

    # 4. Wide BGRA copy path
    (td / "px.c").write_text(pixel_harness)
    subprocess.run([cc, "-O2", "-Wall", "-Werror", "-I", str(root / "kexts/NVRM/accel"), str(td / "px.c"), "-o", str(td / "px")], check=True)
    r = subprocess.run([str(td / "px")], capture_output=True, text=True)
    check("nv_iop_convert_row 64-bit BGRA copy passes all alignments and odd widths", r.returncode == 0, r.stdout.strip())

print("FAILED" if fails else "PASS")
sys.exit(1 if fails else 0)
