#!/usr/bin/env python3
"""Strip no-op Mesa Vulkan entrypoint flat-lookup weak binds from libvulkan_nouveau.dylib.

Mesa's generated Vulkan entrypoint tables reference ~2,964 unimplemented entrypoints weakly.
Linking with -undefined dynamic_lookup encodes them in LC_DYLD_INFO_ONLY as
BIND_SPECIAL_DYLIB_FLAT_LOOKUP weak pointer binds, forcing dyld4 to linearly scan every loaded
dylib in the process on every dlopen (~250 ms in a minimal process, >500 ms in AppKit/SwiftUI
processes).

This tool decodes LC_DYLD_INFO_ONLY's regular bind stream, drops only weak flat-lookup pointer
binds (addend 0) whose symbol starts with a Mesa Vulkan entrypoint prefix (_nvk_, _vk_common_,
_wsi_), zeros their 8-byte target slots in-place (identical to an unresolved weak bind), and
re-encodes the remaining binds cleanly while leaving all segment offsets, file size, LC_UUID,
rebases, lazy/weak binds, and exports intact. Re-sign the binary with `codesign -f -s -` after
patching.

usage:
  strip_nvk_flat_weak_binds.py <dylib> [--dry-run] [--out <path>]
  strip_nvk_flat_weak_binds.py --selftest
"""
import pathlib
import struct
import sys

MH_MAGIC_64 = 0xFEEDFACF
LC_SEGMENT_64 = 0x19
LC_DYLD_INFO = 0x22
LC_DYLD_INFO_ONLY = 0x80000022

BIND_TYPE_POINTER = 1
BIND_SPECIAL_DYLIB_FLAT_LOOKUP = -2
BIND_SYMBOL_FLAGS_WEAK_IMPORT = 0x01

BIND_OPCODE_MASK = 0xF0
BIND_IMMEDIATE_MASK = 0x0F

BIND_OPCODE_DONE = 0x00
BIND_OPCODE_SET_DYLIB_ORDINAL_IMM = 0x10
BIND_OPCODE_SET_DYLIB_ORDINAL_ULEB = 0x20
BIND_OPCODE_SET_DYLIB_SPECIAL_IMM = 0x30
BIND_OPCODE_SET_SYMBOL_TRAILING_FLAGS_IMM = 0x40
BIND_OPCODE_SET_TYPE_IMM = 0x50
BIND_OPCODE_SET_ADDEND_SLEB = 0x60
BIND_OPCODE_SET_SEGMENT_AND_OFFSET_ULEB = 0x70
BIND_OPCODE_ADD_ADDR_ULEB = 0x80
BIND_OPCODE_DO_BIND = 0x90
BIND_OPCODE_DO_BIND_ADD_ADDR_ULEB = 0xA0
BIND_OPCODE_DO_BIND_ADD_ADDR_IMM_SCALED = 0xB0
BIND_OPCODE_DO_BIND_ULEB_TIMES_SKIPPING_ULEB = 0xC0
BIND_OPCODE_THREADED = 0xD0

MESA_ENTRYPOINT_PREFIXES = (b"_nvk_", b"_vk_common_", b"_wsi_")
PTR_SIZE = 8
U64_MASK = (1 << 64) - 1


def read_uleb128(buf, pos):
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated ULEB128 in bind stream")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("ULEB128 overflow in bind stream")


def read_sleb128(buf, pos):
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated SLEB128 in bind stream")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if (b & 0x80) == 0:
            if shift < 64 and (b & 0x40):
                result |= -(1 << shift)
            return result, pos
        if shift > 63:
            raise ValueError("SLEB128 overflow in bind stream")


def write_uleb128(out, val):
    if val < 0:
        raise ValueError(f"negative ULEB128 value: {val}")
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return


def write_sleb128(out, val):
    while True:
        b = val & 0x7F
        val >>= 7
        if (val == 0 and (b & 0x40) == 0) or (val == -1 and (b & 0x40) != 0):
            out.append(b)
            return
        out.append(b | 0x80)


def parse_macho64(data):
    if len(data) < 32:
        raise ValueError("file too small for Mach-O 64 header")
    magic, _cpu, _sub, _ft, ncmds, sizeofcmds, _flags, _res = struct.unpack_from("<IIIIIIII", data, 0)
    if magic != MH_MAGIC_64:
        raise ValueError(f"not a 64-bit little-endian Mach-O (magic=0x{magic:08x})")
    off = 32
    end = 32 + sizeofcmds
    if end > len(data):
        raise ValueError("load commands extend past EOF")
    segments = []
    dyld_info = None
    for _ in range(ncmds):
        if off + 8 > end:
            raise ValueError("truncated load command header")
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmdsize < 8 or off + cmdsize > end:
            raise ValueError(f"invalid load command size {cmdsize} at offset {off}")
        if cmd == LC_SEGMENT_64:
            if cmdsize < 72:
                raise ValueError("truncated LC_SEGMENT_64")
            segname_raw, vmaddr, vmsize, fileoff, filesize, maxprot, initprot, nsects, sflags = struct.unpack_from(
                "<16sQQQQIIII", data, off + 8
            )
            segname = segname_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
            segments.append({
                "name": segname,
                "vmaddr": vmaddr,
                "vmsize": vmsize,
                "fileoff": fileoff,
                "filesize": filesize,
                "maxprot": maxprot,
                "initprot": initprot,
            })
        elif cmd in (LC_DYLD_INFO, LC_DYLD_INFO_ONLY):
            if cmdsize < 48:
                raise ValueError("truncated LC_DYLD_INFO")
            fields = struct.unpack_from("<IIIIIIIIIIII", data, off)
            dyld_info = {
                "lc_off": off,
                "cmd": cmd,
                "bind_off": fields[4],
                "bind_size": fields[5],
            }
        off += cmdsize
    if dyld_info is None:
        raise ValueError("no LC_DYLD_INFO / LC_DYLD_INFO_ONLY load command found")
    return segments, dyld_info


def decode_bind_stream(stream):
    binds = []
    pos = 0
    n = len(stream)
    dylib_ordinal = 0
    sym_name = b""
    sym_flags = 0
    bind_type = 0
    addend = 0
    seg_idx = 0
    seg_off = 0

    while pos < n:
        byte = stream[pos]
        pos += 1
        opcode = byte & BIND_OPCODE_MASK
        imm = byte & BIND_IMMEDIATE_MASK

        if opcode == BIND_OPCODE_DONE:
            # Regular bind stream ends at DONE; trailing bytes must only be DONE padding.
            if any(b != 0 for b in stream[pos:]):
                raise ValueError(f"non-zero bytes after BIND_OPCODE_DONE at offset {pos - 1}")
            break
        elif opcode == BIND_OPCODE_SET_DYLIB_ORDINAL_IMM:
            dylib_ordinal = imm
        elif opcode == BIND_OPCODE_SET_DYLIB_ORDINAL_ULEB:
            dylib_ordinal, pos = read_uleb128(stream, pos)
        elif opcode == BIND_OPCODE_SET_DYLIB_SPECIAL_IMM:
            dylib_ordinal = 0 if imm == 0 else (imm | -16)
        elif opcode == BIND_OPCODE_SET_SYMBOL_TRAILING_FLAGS_IMM:
            sym_flags = imm
            nul = stream.find(b"\x00", pos)
            if nul < 0:
                raise ValueError("unterminated symbol name in bind stream")
            sym_name = bytes(stream[pos:nul])
            pos = nul + 1
        elif opcode == BIND_OPCODE_SET_TYPE_IMM:
            bind_type = imm
        elif opcode == BIND_OPCODE_SET_ADDEND_SLEB:
            addend, pos = read_sleb128(stream, pos)
        elif opcode == BIND_OPCODE_SET_SEGMENT_AND_OFFSET_ULEB:
            seg_idx = imm
            seg_off, pos = read_uleb128(stream, pos)
        elif opcode == BIND_OPCODE_ADD_ADDR_ULEB:
            delta, pos = read_uleb128(stream, pos)
            seg_off = (seg_off + delta) & U64_MASK
        elif opcode == BIND_OPCODE_DO_BIND:
            binds.append((dylib_ordinal, sym_name, sym_flags, bind_type, addend, seg_idx, seg_off))
            seg_off = (seg_off + PTR_SIZE) & U64_MASK
        elif opcode == BIND_OPCODE_DO_BIND_ADD_ADDR_ULEB:
            binds.append((dylib_ordinal, sym_name, sym_flags, bind_type, addend, seg_idx, seg_off))
            delta, pos = read_uleb128(stream, pos)
            seg_off = (seg_off + PTR_SIZE + delta) & U64_MASK
        elif opcode == BIND_OPCODE_DO_BIND_ADD_ADDR_IMM_SCALED:
            binds.append((dylib_ordinal, sym_name, sym_flags, bind_type, addend, seg_idx, seg_off))
            seg_off = (seg_off + PTR_SIZE + imm * PTR_SIZE) & U64_MASK
        elif opcode == BIND_OPCODE_DO_BIND_ULEB_TIMES_SKIPPING_ULEB:
            count, pos = read_uleb128(stream, pos)
            skip, pos = read_uleb128(stream, pos)
            for _ in range(count):
                binds.append((dylib_ordinal, sym_name, sym_flags, bind_type, addend, seg_idx, seg_off))
                seg_off = (seg_off + PTR_SIZE + skip) & U64_MASK
        elif opcode == BIND_OPCODE_THREADED:
            raise ValueError("BIND_OPCODE_THREADED is not supported")
        else:
            raise ValueError(f"unknown bind opcode 0x{byte:02x} at offset {pos - 1}")
    return binds


def encode_bind_stream(binds):
    out = bytearray()
    cur_dylib = None
    cur_sym = None
    cur_flags = None
    cur_type = None
    cur_addend = 0
    cur_seg = None
    cur_off = None

    for dylib_ordinal, sym_name, sym_flags, bind_type, addend, seg_idx, seg_off in binds:
        if dylib_ordinal != cur_dylib:
            if dylib_ordinal <= 0:
                out.append(BIND_OPCODE_SET_DYLIB_SPECIAL_IMM | (dylib_ordinal & 0x0F))
            elif dylib_ordinal < 16:
                out.append(BIND_OPCODE_SET_DYLIB_ORDINAL_IMM | dylib_ordinal)
            else:
                out.append(BIND_OPCODE_SET_DYLIB_ORDINAL_ULEB)
                write_uleb128(out, dylib_ordinal)
            cur_dylib = dylib_ordinal

        if sym_name != cur_sym or sym_flags != cur_flags:
            out.append(BIND_OPCODE_SET_SYMBOL_TRAILING_FLAGS_IMM | (sym_flags & 0x0F))
            out.extend(sym_name)
            out.append(0)
            cur_sym = sym_name
            cur_flags = sym_flags

        if bind_type != cur_type:
            out.append(BIND_OPCODE_SET_TYPE_IMM | (bind_type & 0x0F))
            cur_type = bind_type

        if addend != cur_addend:
            out.append(BIND_OPCODE_SET_ADDEND_SLEB)
            write_sleb128(out, addend)
            cur_addend = addend

        if seg_idx != cur_seg or seg_off != cur_off:
            if seg_idx >= 16:
                raise ValueError(f"segment index {seg_idx} exceeds 4-bit immediate")
            out.append(BIND_OPCODE_SET_SEGMENT_AND_OFFSET_ULEB | seg_idx)
            write_uleb128(out, seg_off)
            cur_seg = seg_idx
            cur_off = seg_off

        out.append(BIND_OPCODE_DO_BIND)
        cur_off = (cur_off + PTR_SIZE) & U64_MASK

    out.append(BIND_OPCODE_DONE)
    while len(out) % 8 != 0:
        out.append(BIND_OPCODE_DONE)
    return bytes(out)


def should_drop_bind(entry):
    dylib_ordinal, sym_name, sym_flags, bind_type, addend, _seg_idx, _seg_off = entry
    if dylib_ordinal != BIND_SPECIAL_DYLIB_FLAT_LOOKUP:
        return False
    if (sym_flags & BIND_SYMBOL_FLAGS_WEAK_IMPORT) == 0:
        return False
    if bind_type != BIND_TYPE_POINTER or addend != 0:
        return False
    return sym_name.startswith(MESA_ENTRYPOINT_PREFIXES)


def strip_flat_weak_binds_bytes(raw_bytes):
    buf = bytearray(raw_bytes)
    segments, dyld_info = parse_macho64(buf)
    bind_off = dyld_info["bind_off"]
    bind_size = dyld_info["bind_size"]
    if bind_off + bind_size > len(buf):
        raise ValueError("bind stream extends past EOF")

    orig_stream = bytes(buf[bind_off:bind_off + bind_size])
    binds = decode_bind_stream(orig_stream)

    kept = []
    dropped = []
    kept_flat = []
    for b in binds:
        if should_drop_bind(b):
            dropped.append(b)
        else:
            kept.append(b)
            if b[0] == BIND_SPECIAL_DYLIB_FLAT_LOOKUP:
                kept_flat.append(b)

    if not dropped:
        return bytes(buf), {
            "total": len(binds),
            "dropped": 0,
            "kept": len(kept),
            "kept_flat": len(kept_flat),
            "orig_bind_size": bind_size,
            "new_bind_size": bind_size,
            "nonzero_slots_zeroed": 0,
        }

    nonzero_zeroed = 0
    for _ord, sym, _fl, _ty, _ad, seg_idx, seg_off in dropped:
        if seg_idx < 0 or seg_idx >= len(segments):
            raise ValueError(f"dropped bind {sym!r} has invalid seg_idx {seg_idx}")
        seg = segments[seg_idx]
        if seg_off + PTR_SIZE > seg["filesize"]:
            raise ValueError(f"dropped bind {sym!r} offset 0x{seg_off:x} outside segment {seg['name']}")
        file_pos = seg["fileoff"] + seg_off
        if file_pos + PTR_SIZE > len(buf):
            raise ValueError(f"dropped bind {sym!r} file offset 0x{file_pos:x} past EOF")
        if buf[file_pos:file_pos + PTR_SIZE] != b"\x00" * PTR_SIZE:
            buf[file_pos:file_pos + PTR_SIZE] = b"\x00" * PTR_SIZE
            nonzero_zeroed += 1

    new_stream = encode_bind_stream(kept)
    if len(new_stream) > bind_size:
        raise ValueError(f"re-encoded bind stream ({len(new_stream)} B) exceeds original ({bind_size} B)")

    decoded_check = decode_bind_stream(new_stream)
    if decoded_check != kept:
        raise RuntimeError("round-trip verification of re-encoded bind stream failed")

    buf[bind_off:bind_off + len(new_stream)] = new_stream
    if len(new_stream) < bind_size:
        buf[bind_off + len(new_stream):bind_off + bind_size] = b"\x00" * (bind_size - len(new_stream))
    struct.pack_into("<I", buf, dyld_info["lc_off"] + 20, len(new_stream))

    return bytes(buf), {
        "total": len(binds),
        "dropped": len(dropped),
        "kept": len(kept),
        "kept_flat": len(kept_flat),
        "orig_bind_size": bind_size,
        "new_bind_size": len(new_stream),
        "nonzero_slots_zeroed": nonzero_zeroed,
        "kept_flat_sample": [b[1].decode("ascii", errors="replace") for b in kept_flat[:10]],
    }


def selftest():
    # Construct a minimal valid Mach-O 64 image with one __DATA segment and LC_DYLD_INFO_ONLY
    # containing a mix of two-level binds, Mesa flat-weak binds, and a non-Mesa flat-weak bind.
    data_fileoff = 0x1000
    data_size = 0x100
    bind_off = 0x1100

    orig_binds = [
        (1, b"_malloc", 0, BIND_TYPE_POINTER, 0, 0, 0x00),
        (BIND_SPECIAL_DYLIB_FLAT_LOOKUP, b"_nvk_AcquireDrmDisplayEXT", BIND_SYMBOL_FLAGS_WEAK_IMPORT, BIND_TYPE_POINTER, 0, 0, 0x08),
        (BIND_SPECIAL_DYLIB_FLAT_LOOKUP, b"_vk_common_CmdDrawMeshTasksEXT", BIND_SYMBOL_FLAGS_WEAK_IMPORT, BIND_TYPE_POINTER, 0, 0, 0x10),
        (BIND_SPECIAL_DYLIB_FLAT_LOOKUP, b"_wsi_CreateWaylandSurfaceKHR", BIND_SYMBOL_FLAGS_WEAK_IMPORT, BIND_TYPE_POINTER, 0, 0, 0x18),
        (BIND_SPECIAL_DYLIB_FLAT_LOOKUP, b"_drmGetDevices2", BIND_SYMBOL_FLAGS_WEAK_IMPORT, BIND_TYPE_POINTER, 0, 0, 0x20),
        (BIND_SPECIAL_DYLIB_FLAT_LOOKUP, b"_nvk_StrongUnresolved", 0, BIND_TYPE_POINTER, 0, 0, 0x28),
        (2, b"_CFRelease", 0, BIND_TYPE_POINTER, 8, 0, 0x30),
    ]
    raw_bind = encode_bind_stream(orig_binds)
    seg_lc = struct.pack(
        "<II16sQQQQIIII",
        LC_SEGMENT_64, 72, b"__DATA".ljust(16, b"\x00"),
        0x10000, data_size, data_fileoff, data_size, 3, 3, 0, 0,
    )
    dyld_lc = struct.pack(
        "<IIIIIIIIIIII",
        LC_DYLD_INFO_ONLY, 48, 0, 0, bind_off, len(raw_bind), 0, 0, 0, 0, 0, 0,
    )
    hdr = struct.pack("<IIIIIIII", MH_MAGIC_64, 0x01000007, 3, 6, 2, len(seg_lc) + len(dyld_lc), 0, 0)
    img = bytearray(bind_off + len(raw_bind))
    img[0:len(hdr)] = hdr
    img[len(hdr):len(hdr) + len(seg_lc)] = seg_lc
    img[len(hdr) + len(seg_lc):len(hdr) + len(seg_lc) + len(dyld_lc)] = dyld_lc
    # Pre-populate a dropped slot with non-zero bytes to verify zeroing.
    struct.pack_into("<Q", img, data_fileoff + 0x08, 0xDEADBEEF)
    struct.pack_into("<Q", img, data_fileoff + 0x20, 0xCAFEBABE)
    img[bind_off:bind_off + len(raw_bind)] = raw_bind

    patched, stats = strip_flat_weak_binds_bytes(bytes(img))
    assert stats["total"] == 7, stats
    assert stats["dropped"] == 3, stats
    assert stats["kept"] == 4, stats
    assert stats["kept_flat"] == 2, stats
    assert stats["nonzero_slots_zeroed"] == 1, stats
    assert struct.unpack_from("<Q", patched, data_fileoff + 0x08)[0] == 0
    assert struct.unpack_from("<Q", patched, data_fileoff + 0x20)[0] == 0xCAFEBABE

    _segs, info = parse_macho64(patched)
    decoded = decode_bind_stream(patched[info["bind_off"]:info["bind_off"] + info["bind_size"]])
    assert [b[1] for b in decoded] == [b"_malloc", b"_drmGetDevices2", b"_nvk_StrongUnresolved", b"_CFRelease"], decoded
    assert decoded[3][4] == 8  # addend preserved

    # Idempotent on second run.
    patched2, stats2 = strip_flat_weak_binds_bytes(patched)
    assert stats2["dropped"] == 0 and patched2 == patched
    print("selftest PASS")
    return 0


def main(argv):
    if "--selftest" in argv:
        return selftest()
    dry_run = "--dry-run" in argv
    out_path = None
    args = []
    i = 1
    while i < len(argv):
        if argv[i] == "--dry-run":
            i += 1
        elif argv[i] == "--out" and i + 1 < len(argv):
            out_path = pathlib.Path(argv[i + 1])
            i += 2
        else:
            args.append(argv[i])
            i += 1
    if len(args) != 1:
        sys.stderr.write("usage: strip_nvk_flat_weak_binds.py <dylib> [--dry-run] [--out <path>] | --selftest\n")
        return 2

    target = pathlib.Path(args[0])
    patched, stats = strip_flat_weak_binds_bytes(target.read_bytes())
    print(
        f"{target.name}: binds {stats['total']} -> {stats['kept']} "
        f"(dropped {stats['dropped']} Mesa flat-weak, kept_flat {stats['kept_flat']}, "
        f"bind_size {stats['orig_bind_size']} -> {stats['new_bind_size']} B, "
        f"zeroed {stats['nonzero_slots_zeroed']} non-zero slot(s))"
    )
    if stats.get("kept_flat_sample"):
        print(f"  kept flat sample: {', '.join(stats['kept_flat_sample'])}")
    if not dry_run and stats["dropped"] > 0:
        dest = out_path or target
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_bytes(patched)
        tmp.chmod(target.stat().st_mode)
        tmp.replace(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
