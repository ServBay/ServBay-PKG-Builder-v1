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
import re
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



def _build_core_manifest(name: str, version: str, payload_root: Path, meta: dict):
    if name not in ("php", "postgresql"):
        return None
    if name == "postgresql":
        major = str(meta["major"])
        host = {
            "type": "postgresql",
            "series": major,
            "version": version,
            "abi": {"major": int(major)},
        }
    else:
        series = str(meta["major"])
        inc = payload_root / "include" / "php"
        zm = (inc / "Zend" / "zend_modules.h").read_text(encoding="utf-8", errors="replace")
        ze = (inc / "Zend" / "zend_extensions.h").read_text(encoding="utf-8", errors="replace")
        pc = (inc / "main" / "php_config.h").read_text(encoding="utf-8", errors="replace")
        m_mod = re.search(r"#define\s+ZEND_MODULE_API_NO\s+(\d+)", zm)
        m_ext = re.search(r"#define\s+ZEND_EXTENSION_API_NO\s+(\d+)", ze)
        if not m_mod or not m_ext:
            raise ValueError("Unable to extract PHP ZEND_MODULE_API_NO / ZEND_EXTENSION_API_NO from staged headers")
        module_api = int(m_mod.group(1))
        zend_ext_api = int(m_ext.group(1))
        zts = bool(re.search(r"^\s*#define\s+ZTS\s+1\b", pc, re.M))
        debug = bool(re.search(r"^\s*#define\s+ZEND_DEBUG\s+1\b", pc, re.M))
        suffix = ("ZTS" if zts else "NTS") + (",debug" if debug else "")
        host = {
            "type": "php",
            "series": series,
            "version": version,
            "abi": {
                "module_api": module_api,
                "zend_extension_api": zend_ext_api,
                "extension_build": f"API{module_api},{suffix}",
                "zend_extension_build": f"API{zend_ext_api},{suffix}",
                "zts": zts,
                "debug": debug,
            },
        }
    return {
        "schema_version": 2,
        "os": "linux",
        "arch": meta["arch"],
        "minimum_os": meta["minimum_os"],
        "base": meta["base"],
        "host": host,
        "dependencies": [],
        "default_modules": [],
    }


STANDARD_LINUX_BASE_LIBS = {
    "libc.so.6", "libm.so.6", "libdl.so.2", "librt.so.1", "libpthread.so.0",
    "libresolv.so.2", "libutil.so.1", "libnsl.so.1", "libcrypt.so.1",
    "libgcc_s.so.1", "libstdc++.so.6", "libanl.so.1", "libatomic.so.1",
    "libz.so.1", "ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1",
    "linux-vdso.so.1", "linux-vdso64.so.1",
}

SKIP_OPTIONAL_SO_PACKAGES = {"openjdk", "ollama", "dotnetsdk", "mono"}


def _elf_needed(path: Path) -> list[str]:
    r = subprocess.run(
        ["readelf", "-d", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    if r.returncode != 0:
        return []
    return re.findall(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]", r.stdout)


def verify_elf_needed(payload_root: Path, pkg_name: str, runtime_common: Path | None):
    """Fail build if any packaged ELF binary has an unbundled DT_NEEDED library."""
    if runtime_common is None or not shutil.which("readelf"):
        return
    available = set(STANDARD_LINUX_BASE_LIBS)
    for lib_dir in (runtime_common / "lib", runtime_common / "openssl" / "3.5" / "lib"):
        if lib_dir.is_dir():
            for entry in lib_dir.iterdir():
                if ".so" in entry.name:
                    available.add(entry.name)
    for item in payload_root.rglob("*.so*"):
        available.add(item.name)

    missing: list[tuple[str, list[str]]] = []
    for item in sorted(payload_root.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        if any(part == "testdata" for part in item.parts):
            continue
        if pkg_name in SKIP_OPTIONAL_SO_PACKAGES and item.parent.name not in ("bin", "sbin"):
            continue
        try:
            with item.open("rb") as h:
                if h.read(4) != b"\x7fELF":
                    continue
        except OSError:
            continue
        needed = _elf_needed(item)
        unbundled = [lib for lib in needed if lib not in available]
        if unbundled:
            missing.append((item.relative_to(payload_root).as_posix(), unbundled))

    if missing:
        details = "; ".join(f"{rel} needs {libs}" for rel, libs in missing[:10])
        raise ValueError(
            f"ELF DT_NEEDED gate failed for {pkg_name} ({len(missing)} binaries with unbundled libs): {details}"
        )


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
    runtime_common: Path | None = None,
):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise ValueError(f"Unsafe package version (only [A-Za-z0-9._-] allowed, no '+'): {version!r}")
    layout = package_layout.package_layout(name, version, os="linux", arch=arch)
    package_root = layout["package_root"]
    entrypoint = layout["entrypoint"]["path"]

    staged_root = Path(staged_root).resolve()
    payload_root = staged_root / package_root
    if not payload_root.is_dir():
        raise ValueError(f"Staged Linux package directory missing expected root: {payload_root}")
    if not (staged_root / entrypoint).exists():
        raise ValueError(f"Staged Linux package missing declared entrypoint: {entrypoint}")

    verify_elf_needed(payload_root, layout["name"], runtime_common)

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
        core_manifest = _build_core_manifest(layout["name"], version, payload_root, meta)
        if core_manifest is not None:
            meta["package_manifest"] = core_manifest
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
    parser.add_argument("--runtime-common", type=Path, default=None)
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
        runtime_common=args.runtime_common,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main() or 0)
