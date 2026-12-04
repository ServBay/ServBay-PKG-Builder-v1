#!/usr/bin/env python3
"""Verify every PE executable/DLL in a Windows ARM64 staging directory is true 0xAA64."""

import argparse
from pathlib import Path
import struct
import sys


PE_EXTENSIONS = {".exe", ".dll", ".pyd", ".ocx"}
EXPECTED_MACHINE = {"arm64": 0xAA64, "x86_64": 0x8664}


def pe_machine(path: Path):
    with path.open("rb") as handle:
        data = handle.read(4096)
    if len(data) < 64 or data[:2] != b"MZ":
        return None
    offset = struct.unpack_from("<I", data, 60)[0]
    if offset + 6 > len(data):
        with path.open("rb") as handle:
            handle.seek(offset)
            pe_hdr = handle.read(6)
    else:
        pe_hdr = data[offset:offset + 6]
    if len(pe_hdr) < 6 or pe_hdr[:4] != b"PE\0\0":
        return None
    return struct.unpack_from("<H", pe_hdr, 4)[0]


def verify_tree(root: Path, arch: str, *, allow_x64_prism=False):
    expected = EXPECTED_MACHINE[arch]
    allowed = {expected}
    if arch == "arm64" and allow_x64_prism:
        allowed.add(0x8664)
    checked, failures = 0, []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in PE_EXTENSIONS:
            continue
        machine = pe_machine(path)
        if machine is None:
            continue
        checked += 1
        if machine not in allowed:
            failures.append(f"{path.relative_to(root)}: unexpected PE machine {machine:#06x} (expected {expected:#06x})")
    if checked == 0:
        failures.append(f"{root}: no PE binaries found")
    return checked, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--arch", choices=("arm64", "x86_64"), default="arm64")
    parser.add_argument("--allow-prism-x64", action="store_true",
                        help="Explicitly allow x86_64 PE binaries for verified Prism-compat packages (redis, pinggy)")
    args = parser.parse_args()
    checked, failures = verify_tree(Path(args.root), args.arch, allow_x64_prism=args.allow_prism_x64)
    if failures:
        for item in failures:
            print(f"[FAIL] {item}", file=sys.stderr)
        return 1
    print(f"PE verification PASSED ({checked} binaries verified for windows/{args.arch})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
