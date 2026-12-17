#!/usr/bin/env python3
"""Verify every PE executable/DLL in a Windows ARM64 staging directory is true 0xAA64."""

import argparse
from pathlib import Path
import struct
import sys


PE_EXTENSIONS = {".exe", ".dll", ".pyd", ".ocx"}
EXPECTED_MACHINE = {"arm64": 0xAA64, "x86_64": 0x8664}


def _rva_to_offset(sec_data: bytes, num_sections: int, rva: int):
    for i in range(num_sections):
        s_off = i * 40
        if s_off + 40 > len(sec_data):
            break
        vsize, vrva, rsize, rptr = struct.unpack_from("<IIII", sec_data, s_off + 8)
        if vrva <= rva < vrva + max(vsize, rsize):
            return rptr + (rva - vrva)
    return None


def pe_info(path: Path):
    """Return (machine, is_clr_ilonly, is_arm64x) for a PE file, or None if not PE."""
    with path.open("rb") as handle:
        head = handle.read(64)
        if len(head) < 64 or head[:2] != b"MZ":
            return None
        offset = struct.unpack_from("<I", head, 60)[0]
        handle.seek(offset)
        pe_sig_coff = handle.read(24)
        if len(pe_sig_coff) < 24 or pe_sig_coff[:4] != b"PE\0\0":
            return None
        machine, num_sections = struct.unpack_from("<HH", pe_sig_coff, 4)
        opt_size = struct.unpack_from("<H", pe_sig_coff, 20)[0]
        opt = handle.read(opt_size)
        sec_data = handle.read(num_sections * 40)
        is_clr_ilonly = False
        is_arm64x = False
        if len(opt) >= 2:
            magic = struct.unpack_from("<H", opt, 0)[0]
            dd_off = 96 if magic == 0x010B else (112 if magic == 0x020B else None)
            if dd_off is not None:
                # ECMA-335 pure-IL (.NET AnyCPU / satellite resource) check
                if len(opt) >= dd_off + 15 * 8:
                    clr_rva, clr_size = struct.unpack_from("<II", opt, dd_off + 14 * 8)
                    if clr_rva > 0 and clr_size >= 72:
                        f_off = _rva_to_offset(sec_data, num_sections, clr_rva)
                        if f_off is not None:
                            handle.seek(f_off)
                            cor20 = handle.read(20)
                            if len(cor20) >= 20:
                                flags = struct.unpack_from("<I", cor20, 16)[0]
                                if (flags & 0x1) and not (flags & 0x2):
                                    is_clr_ilonly = True
                # Microsoft ARM64X hybrid PE32+ check (e.g. vcruntime140_1.dll from VS ARM64 Redist)
                if magic == 0x020B and machine == 0x8664 and len(opt) >= dd_off + 11 * 8:
                    lc_rva, lc_size = struct.unpack_from("<II", opt, dd_off + 10 * 8)
                    if lc_rva > 0 and lc_size >= 0xD0:
                        f_off = _rva_to_offset(sec_data, num_sections, lc_rva)
                        if f_off is not None:
                            handle.seek(f_off)
                            lc = handle.read(0xD0)
                            if len(lc) >= 0xD0:
                                struct_sz = struct.unpack_from("<I", lc, 0)[0]
                                chpe_ptr = struct.unpack_from("<Q", lc, 0xC8)[0]
                                if struct_sz >= 0xD0 and chpe_ptr != 0:
                                    is_arm64x = True
        return machine, is_clr_ilonly, is_arm64x


def pe_machine(path: Path):
    info = pe_info(path)
    return None if info is None else info[0]


CROSS_TARGET_SHIM_PARTS = (
    "/TestHostNetFramework/",
    "/TestHost/",
    "/packs/Microsoft.NETCore.App.Host.win-arm/",
    "/Microsoft.DiaSymReader.Native.",
    "/Microsoft.VisualStudio.TestTools.CppUnitTestFramework",
    "/containerize.exe",
    "/dbghelp.dll",
    "/shims/",
    "/DotnetTools/",
    "/Extensions/dump/DumpMinitool.x86.exe",
    "/pip/_vendor/distlib/",
    "/setuptools/cli",
    "/setuptools/gui",
    "/jansi-native/Windows/x86/",
    "/jansi-native/Windows/x86_64/",
    "/jline-native/Windows/x86/",
    "/jline-native/Windows/x86_64/",
    "/usr/bin/",
    "/usr/lib/",
    "/usr/libexec/",
    "/Microsoft.NETCore.App.Host.win-x64/",
    "/Microsoft.NETCore.App.Host.win-x86/",
    "/Containers/containerize/",
    "/Microsoft.DiaSymReader.Native.amd64.dll",
    "/tcl/nmake/",
)


def _is_cross_target_shim(rel_posix: str) -> bool:
    padded = "/" + rel_posix
    return any(part in padded for part in CROSS_TARGET_SHIM_PARTS)


def verify_tree(root: Path, arch: str, *, allow_x64_prism=False, allow_cross_shims=False, allow_no_pe=False):
    expected = EXPECTED_MACHINE[arch]
    allowed = {expected}
    if arch == "arm64" and allow_x64_prism:
        allowed.add(0x8664)
    checked, failures = 0, []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in PE_EXTENSIONS:
            continue
        info = pe_info(path)
        if info is None:
            continue
        machine, is_clr_ilonly, is_arm64x = info
        checked += 1
        if arch == "arm64" and machine == 0x014C and is_clr_ilonly:
            continue
        if arch == "arm64" and is_arm64x:
            continue
        if arch == "arm64" and allow_cross_shims and _is_cross_target_shim(path.relative_to(root).as_posix()):
            continue
        if machine not in allowed:
            failures.append(f"{path.relative_to(root)}: unexpected PE machine {machine:#06x} (expected {expected:#06x})")
    if checked == 0 and not allow_no_pe:
        failures.append(f"{root}: no PE binaries found")
    return checked, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--arch", choices=("arm64", "x86_64"), default="arm64")
    parser.add_argument("--allow-prism-x64", action="store_true",
                        help="Explicitly allow x86_64 PE binaries for verified Prism-compat packages (redis)")
    parser.add_argument("--allow-cross-shims", action="store_true",
                        help="Allow official upstream cross-target SDK shims (e.g. .NET SDK TestHostNetFramework/DotnetTools)")
    parser.add_argument("--allow-no-pe", action="store_true",
                        help="Allow pure script/JVM archives with zero PE binaries (e.g. maven, phpmyadmin, adminer, composer)")
    args = parser.parse_args()
    checked, failures = verify_tree(
        Path(args.root), args.arch,
        allow_x64_prism=args.allow_prism_x64,
        allow_cross_shims=args.allow_cross_shims,
        allow_no_pe=args.allow_no_pe,
    )
    if failures:
        for item in failures:
            print(f"[FAIL] {item}", file=sys.stderr)
        return 1
    print(f"PE verification PASSED ({checked} binaries verified for windows/{args.arch})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
