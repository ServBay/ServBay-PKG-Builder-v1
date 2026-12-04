#!/usr/bin/env python3
"""Stage, ELF-verify, and pack a ServBay Linux v2 package (prebuilt or source-installed).

Produces a schema-2 artifact directory containing:
  - <name>-<version>.tar.gz  (archive root matches package_layout.py package_root)
  - meta.json                (verified by package_meta.create_meta + ELF glibc<=2.28 gatekeeper)
"""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


package_layout = _load("linux_v2_layout", "runtime/ci/package_layout.py")
package_meta = _load("linux_v2_meta", "runtime/ci/package_meta.py")


def pack_staged_linux_package(
    *,
    staged_root: Path,
    name: str,
    version: str,
    arch: str,
    build_revision: int,
    producer: dict,
    base: dict,
    source: dict,
    output_dir: Path,
    max_glibc: str = "2.28",
):
    layout = package_layout.package_layout(name, version, os="linux", arch=arch)
    package_root = layout["package_root"]
    entrypoint = layout["entrypoint"]["path"]

    staged_root = Path(staged_root).resolve()
    payload_root = staged_root / package_root
    if not payload_root.is_dir():
        raise ValueError(f"Staged Linux package directory missing expected root: {payload_root}")
    if not (staged_root / entrypoint).exists():
        raise ValueError(f"Staged Linux package missing declared entrypoint: {entrypoint}")

    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_name = f"{layout['name']}-{version}.tar.gz"

    with tempfile.TemporaryDirectory(prefix=".linux-v2-pack-", dir=output_dir) as tmp:
        tmp_dir = Path(tmp)
        archive_path = tmp_dir / archive_name
        with tarfile.open(archive_path, "w:gz") as tf:
            for item in sorted(payload_root.rglob("*")):
                arcname = item.relative_to(staged_root).as_posix()
                info = tf.gettarinfo(str(item), arcname=arcname)
                # Strip setuid/setgid bits defensively
                info.mode = stat.S_IMODE(info.mode) & 0o777
                if item.is_file() and not item.is_symlink():
                    with item.open("rb") as handle:
                        tf.addfile(info, handle)
                else:
                    tf.addfile(info)

        # Enforce pure-Python ELF64 arch + $ORIGIN RUNPATH + glibc <= 2.28 ceiling
        actual_min_os = package_meta.minimum_os_from_elf_archive(
            archive_path, arch, baseline="2.28", max_glibc=max_glibc
        )

        identity = {
            "runtime_version": "v2",
            "os": "linux",
            "kind": "package",
            "name": layout["name"],
            "version": version,
            "arch": arch,
            "build_revision": build_revision,
        }
        meta = package_meta.create_meta(
            archive_path, identity, producer, base, actual_min_os, source=source
        )
        meta_path = tmp_dir / "meta.json"
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        os.replace(archive_path, output_dir / archive_name)
        os.replace(meta_path, output_dir / "meta.json")

    return {
        "artifact_name": package_meta.artifact_name(identity),
        "archive": str(output_dir / archive_name),
        "meta_path": str(output_dir / "meta.json"),
        "meta": meta,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged-root", required=True, type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--arch", required=True, choices=("x86_64", "arm64"))
    parser.add_argument("--build-revision", type=int, default=0)
    parser.add_argument("--producer-json", required=True, type=Path)
    parser.add_argument("--base-json", required=True, type=Path)
    parser.add_argument("--source-json", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--max-glibc", default="2.28")
    args = parser.parse_args()

    result = pack_staged_linux_package(
        staged_root=args.staged_root,
        name=args.name,
        version=args.version,
        arch=args.arch,
        build_revision=args.build_revision,
        producer=json.loads(args.producer_json.read_text(encoding="utf-8")),
        base=json.loads(args.base_json.read_text(encoding="utf-8")),
        source=json.loads(args.source_json.read_text(encoding="utf-8")),
        output_dir=args.output_dir,
        max_glibc=args.max_glibc,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main() or 0)
