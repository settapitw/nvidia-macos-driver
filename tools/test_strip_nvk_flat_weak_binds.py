#!/usr/bin/env python3
"""Host verification for stripping Mesa flat-weak binds and nvencvt fast-path guards."""
import pathlib
import subprocess
import sys

root = pathlib.Path(__file__).resolve().parents[1]
fails = 0


def check(name, ok, detail=""):
    global fails
    print(("ok   " if ok else "FAIL ") + name + (f" ({detail})" if detail else ""))
    fails += 0 if ok else 1


r = subprocess.run(
    [sys.executable, str(root / "tools/strip_nvk_flat_weak_binds.py"), "--selftest"],
    capture_output=True,
    text=True,
)
check("strip_nvk_flat_weak_binds.py --selftest passes", r.returncode == 0, (r.stdout + r.stderr).strip())

build_nvk = (root / "build/build_nvk.sh").read_text()
check(
    "build_nvk.sh invokes strip_nvk_flat_weak_binds.py after strip -S",
    'strip -S "$OUT/libvulkan_nouveau.dylib"\npython3 -I "$HERE/tools/strip_nvk_flat_weak_binds.py" "$OUT/libvulkan_nouveau.dylib"' in build_nvk,
)

dev = (root / "plugin/NVMTLDevice.m").read_text()
fn = dev.split("static void nvmtl_nvencvt_register")[1].split("\n}\n")[0]
check(
    "nvmtl_nvencvt_register skips processes without VideoToolbox loaded",
    'dlsym(RTLD_DEFAULT, "VTRegisterVideoEncoderWithInfo")' in fn
    and 'dlsym(RTLD_DEFAULT, "VTRegisterVideoDecoderWithInfo")' in fn,
)
check(
    "nvmtl_nvencvt_register skips delegated sandboxed Apple processes when decoder-only on Ampere",
    "nvmtl_decode_is_delegated(me)" in fn and 'nvmtl_gen_is(gen, "Ampere")' in fn,
)

inst = (root / "package/install.sh").read_text()
check(
    "install.sh strips com.apple.quarantine from installed GPU bundles",
    '/usr/bin/xattr -dr com.apple.quarantine "$GB/NVMTLDriver.bundle" "$GB/nvmtl"' in inst,
)

lib = (root / "plugin/NVMTLLibraryLoad.m").read_text()
gl_fn = lib.split("static uint32_t nvmtl_gl_uniform_index")[1].split("\n}\n")[0]
check(
    "nvmtl_gl_uniform_index checks rangeOfString:expected before nvmtl_air_names and caches result",
    "[fn->_air rangeOfString:expected].location == NSNotFound" in gl_fn
    and gl_fn.index("rangeOfString:expected") < gl_fn.index("nvmtl_air_names(fn)")
    and "objc_setAssociatedObject(fn, &kNVMTLGLUniformIndex" in gl_fn,
)

print(f"{fails} failed" if fails else "all passed")
sys.exit(1 if fails else 0)
