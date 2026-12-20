#!/usr/bin/env python3
"""Stage, ELF-verify, and pack a ServBay Linux v2 package (prebuilt or source-installed).

Produces a schema-2 artifact directory containing:
  - <name>-<version>.tar.gz  (archive root matches package_layout.py package_root)
  - meta.json                (verified by package_meta.create_meta + ELF glibc<=2.28 gatekeeper)
"""

import argparse
import hashlib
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
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


package_layout = _load("linux_v2_layout", "runtime/ci/package_layout.py")
package_meta = _load("linux_v2_meta", "runtime/ci/package_meta.py")



DEFAULT_PHP_EXTENSION_NAMES = ("memcache", "memcached", "redis")
EXTENSION_CATALOG_API = os.environ.get("SERVBAY_EXTENSION_API", "https://www.servbay.com/api/v1/extension")


def _extract_php_host_abi(series: str, version: str, payload_root: Path) -> tuple[dict, str]:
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
    ext_dir_name = f"{'debug' if debug else 'no-debug'}-{'zts' if zts else 'non-zts'}-{module_api}"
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
    return host, ext_dir_name


def _version_tuple(ver: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"([0-9]+)", ver)]


def _bundle_default_php_modules(
    *,
    series: str,
    version: str,
    arch: str,
    payload_root: Path,
    base: dict,
    catalog_api: str = EXTENSION_CATALOG_API,
) -> list[dict]:
    """Download published Linux default PECL modules (memcache/memcached/redis),
    bundle their .so into payload_root/lib/php/extensions/<abi>/ with 5/6-level
    $ORIGIN RUNPATH, and return schema-2 default_modules references."""
    host, ext_dir_name = _extract_php_host_abi(series, version, payload_root)
    host_abi = host["abi"]

    qs = urllib.parse.urlencode(
        {
            "os": "linux",
            "arch": arch,
            "runtime_version": "v2",
            "name": "php-ext",
            "host_version": series,
        }
    )
    req = urllib.request.Request(f"{catalog_api}?{qs}", headers={"User-Agent": "ServBay-Builder/2.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        entries = json.loads(resp.read().decode("utf-8")).get("data", {}).get("extensions", [])

    selected: dict[str, dict] = {}
    for entry in entries:
        ext_name = entry.get("extName") or entry.get("ext_name")
        if ext_name not in DEFAULT_PHP_EXTENSION_NAMES:
            continue
        mm = (entry.get("config") or {}).get("module_manifest") or {}
        if mm.get("os") != "linux" or mm.get("arch") != arch:
            continue
        if mm.get("base") != base:
            continue
        mm_host = mm.get("host") or {}
        if mm_host.get("type") != "php" or mm_host.get("series") != series or mm_host.get("abi") != host_abi:
            continue
        cand_key = (_version_tuple(str(entry.get("version") or "0")), int(entry.get("buildRevision") or 0))
        prev = selected.get(ext_name)
        if prev is None or cand_key > prev["_sort_key"]:
            selected[ext_name] = {**entry, "_sort_key": cand_key}

    missing = [n for n in DEFAULT_PHP_EXTENSION_NAMES if n not in selected]
    if missing:
        raise RuntimeError(
            f"Missing published Linux {arch} PHP {series} default PECL modules in catalog: {missing}"
        )

    ext_dir = payload_root / "lib" / "php" / "extensions" / ext_dir_name
    ext_dir.mkdir(parents=True, exist_ok=True)
    # 5-level ($ORIGIN/../../../../../common/...) for package/php/<series>/lib/php/extensions/<abi>/
    # and 6-level ($ORIGIN/../../../../../../common/...) for package/php/<series>/<version>/lib/php/extensions/<abi>/
    rpath_val = (
        "$ORIGIN:"
        "$ORIGIN/../../../../../common/lib:$ORIGIN/../../../../../common/openssl/3.5/lib:"
        "$ORIGIN/../../../../../../common/lib:$ORIGIN/../../../../../../common/openssl/3.5/lib"
    )
    patchelf_bin = shutil.which("patchelf")

    default_modules: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="servbay-php-defmods-") as tmp:
        tmp_path = Path(tmp)
        for ext_name in DEFAULT_PHP_EXTENSION_NAMES:
            entry = selected[ext_name]
            url = entry["downloadUrl"]
            expected_sha = entry["hash"].lower()
            tgz = tmp_path / f"{ext_name}.tar.gz"
            dl_req = urllib.request.Request(url, headers={"User-Agent": "ServBay-Builder/2.0"})
            h = hashlib.sha256()
            with urllib.request.urlopen(dl_req, timeout=60) as resp, tgz.open("wb") as out_f:
                while chunk := resp.read(1 << 16):
                    h.update(chunk)
                    out_f.write(chunk)
            if h.hexdigest() != expected_sha:
                raise ValueError(f"SHA256 mismatch for {url}: expected {expected_sha}, got {h.hexdigest()}")
            extracted_so = False
            with tarfile.open(tgz, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile() and member.name.endswith(".so") and "/" not in member.name:
                        target_so = ext_dir / member.name
                        with tf.extractfile(member) as src, target_so.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        target_so.chmod(0o755)
                        if patchelf_bin:
                            subprocess.run([patchelf_bin, "--force-rpath", "--set-rpath", rpath_val, str(target_so)], check=True)
                        extracted_so = True
            if not extracted_so:
                raise ValueError(f"No flat .so found inside {url}")
            default_modules.append(
                {
                    "kind": "php-extension",
                    "name": ext_name,
                    "version": str(entry["version"]),
                    "build_revision": int(entry.get("buildRevision") or 0),
                    "sha256": expected_sha,
                    "host": {
                        "type": "php",
                        "series": series,
                        "abi": host_abi,
                    },
                }
            )
    return default_modules


def _build_core_manifest(name: str, version: str, payload_root: Path, meta: dict, default_modules: list[dict] | None = None):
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
        host, _ = _extract_php_host_abi(series, version, payload_root)
    return {
        "schema_version": 2,
        "os": "linux",
        "arch": meta["arch"],
        "minimum_os": meta["minimum_os"],
        "base": meta["base"],
        "host": host,
        "dependencies": [],
        "default_modules": list(default_modules or []),
    }


STANDARD_LINUX_BASE_LIBS = {
    "libc.so.6", "libm.so.6", "libdl.so.2", "librt.so.1", "libpthread.so.0",
    "libresolv.so.2", "libutil.so.1", "libnsl.so.1", "libcrypt.so.1",
    "libgcc_s.so.1", "libstdc++.so.6", "libanl.so.1",
    "libz.so.1", "ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1",
    "linux-vdso.so.1", "linux-vdso64.so.1",
}

SKIP_OPTIONAL_SO_PACKAGES = {"openjdk", "ollama", "dotnetsdk", "mono"}
SKIP_OPTIONAL_GUI_BINARIES = {
    "openjdk": {"appletviewer", "policytool"},
}


def _elf_dynamic_info(path: Path) -> tuple[list[str], list[str]]:
    r = subprocess.run(
        ["readelf", "-d", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    if r.returncode != 0:
        return [], []
    needed = re.findall(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]", r.stdout)
    rpaths: list[str] = []
    for raw in re.findall(r"\((?:RUNPATH|RPATH)\)\s+Library (?:runpath|rpath):\s+\[([^\]]*)\]", r.stdout):
        for entry in raw.split(":"):
            if entry:
                rpaths.append(entry)
    return needed, rpaths


def _expand_origin_dirs(elf_path: Path, rpaths: list[str], staged_root: Path, runtime_common: Path) -> list[Path]:
    staged_common = staged_root / "common"
    dirs: list[Path] = []
    for entry in rpaths:
        if not entry.startswith("$ORIGIN"):
            continue
        expanded = Path(os.path.normpath(entry.replace("$ORIGIN", str(elf_path.parent))))
        try:
            rel_to_common = expanded.relative_to(staged_common)
            dirs.append(runtime_common / rel_to_common)
        except ValueError:
            dirs.append(expanded)
    return dirs


def verify_elf_needed(payload_root: Path, pkg_name: str, runtime_common: Path | None, staged_root: Path | None = None):
    """Fail build if any packaged ELF has an unbundled or unreachable DT_NEEDED library."""
    if runtime_common is None or not shutil.which("readelf"):
        return
    resolved_staged = (staged_root or payload_root.parent).resolve()
    resolved_common = runtime_common.resolve()
    missing: list[tuple[str, list[str]]] = []
    for item in sorted(payload_root.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        if any(part == "testdata" for part in item.parts):
            continue
        if pkg_name in SKIP_OPTIONAL_SO_PACKAGES and item.parent.name not in ("bin", "sbin"):
            continue
        if item.name in SKIP_OPTIONAL_GUI_BINARIES.get(pkg_name, ()):
            continue
        try:
            with item.open("rb") as h:
                if h.read(4) != b"\x7fELF":
                    continue
        except OSError:
            continue
        needed, rpaths = _elf_dynamic_info(item)
        non_base = [lib for lib in needed if lib not in STANDARD_LINUX_BASE_LIBS]
        if not non_base:
            continue
        search_dirs = _expand_origin_dirs(item.resolve(), rpaths, resolved_staged, resolved_common)
        unresolved = [lib for lib in non_base if not any((d / lib).exists() for d in search_dirs)]
        if unresolved:
            missing.append((item.relative_to(payload_root).as_posix(), unresolved))

    if missing:
        details = "; ".join(f"{rel} needs {libs}" for rel, libs in missing[:10])
        raise ValueError(
            f"ELF DT_NEEDED/$ORIGIN gate failed for {pkg_name} ({len(missing)} binaries with unreachable libs): {details}"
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
    bundle_default_php_modules: bool = False,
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

    default_modules: list[dict] = []
    if layout["name"] == "php" and bundle_default_php_modules:
        series = ".".join(version.split(".")[:2])
        default_modules = _bundle_default_php_modules(
            series=series,
            version=version,
            arch=arch,
            payload_root=payload_root,
            base=base,
        )

    verify_elf_needed(payload_root, layout["name"], runtime_common, staged_root=staged_root)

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
        core_manifest = _build_core_manifest(layout["name"], version, payload_root, meta, default_modules=default_modules)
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
    parser.add_argument("--bundle-default-php-modules", action="store_true")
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
        bundle_default_php_modules=args.bundle_default_php_modules,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main() or 0)
