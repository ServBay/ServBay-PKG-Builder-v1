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
import posixpath
import re
from pathlib import Path
import shutil
import stat
import struct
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
    # 6-level ($ORIGIN/../../../../../../common/...) for package/php/<series>/lib/php/extensions/<abi>/
    # and 7-level ($ORIGIN/../../../../../../../common/...) for package/php/<series>/<version>/lib/php/extensions/<abi>/
    rpath_val = compute_module_rpath(
        "php",
        series,
        f"lib/php/extensions/{ext_dir_name}/placeholder.so",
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


def compute_module_rpath(host_type: str, host_series: str, install_rel_path: str) -> str:
    """Compute exact flat + versioned-nested $ORIGIN DT_RPATH for a Linux v2 module ELF.

    install_rel_path is relative to the host prefix (e.g.
      'lib/php/extensions/no-debug-non-zts-20190902/imagick.so' for PHP, or
      'bin/pgsql2shp' / 'lib/postgis-3.so' for PostgreSQL).
    """
    if host_type not in ("php", "postgresql"):
        raise ValueError(f"Unsupported Linux module host_type: {host_type!r}")
    norm_rel = posixpath.normpath(install_rel_path.lstrip("/"))
    if norm_rel in ("", ".") or norm_rel.startswith("../"):
        raise ValueError(f"Invalid module install_rel_path: {install_rel_path!r}")
    flat_host = f"/opt/servbay/package/{host_type}/{host_series}"
    flat_dir = posixpath.dirname(posixpath.join(flat_host, norm_rel))
    rel_common = posixpath.relpath("/opt/servbay/package/common", flat_dir)
    cands = ["$ORIGIN"]
    if host_type == "postgresql":
        rel_host_lib = posixpath.relpath(posixpath.join(flat_host, "lib"), flat_dir)
        if rel_host_lib != ".":
            cands.append(f"$ORIGIN/{rel_host_lib}")
    cands.extend([
        f"$ORIGIN/{rel_common}/lib",
        f"$ORIGIN/{rel_common}/openssl/3.5/lib",
        f"$ORIGIN/../{rel_common}/lib",
        f"$ORIGIN/../{rel_common}/openssl/3.5/lib",
    ])
    return ":".join(dict.fromkeys(cands))


def _parse_elf64_dynamic_and_verneed(data: bytes) -> dict | None:
    """Pure-Python ELF64 LE parser for DT_NEEDED, DT_RPATH, DT_RUNPATH, arch, GLIBC/GLIBCXX versions."""
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    endian = ">" if data[5] == 2 else "<"
    if struct.unpack_from(endian + "H", data, 16)[0] == 1:  # ET_REL
        return None
    if data[4] != 2 or data[5] != 1:
        raise ValueError("Only 64-bit little-endian ELF binaries are supported for Linux v2")
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    if e_type not in (2, 3):
        return None
    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum = struct.unpack_from("<HH", data, 58)
    needed: list[str] = []
    rpaths: list[str] = []
    runpaths: list[str] = []
    glibc_versions: list[str] = []
    glibcxx_versions: list[str] = []

    if e_shoff and e_shnum and e_shentsize >= 64 and e_shoff + e_shnum * e_shentsize <= len(data):
        sections = [
            struct.unpack_from("<IIQQQQII", data, e_shoff + idx * e_shentsize)
            for idx in range(e_shnum)
        ]

        def read_cstr(blob: bytes, pos: int) -> str:
            if pos >= len(blob):
                return ""
            end = blob.find(b"\x00", pos)
            return (blob[pos:] if end == -1 else blob[pos:end]).decode("utf-8", errors="replace")

        for _, sh_type, _, _, sh_offset, sh_size, sh_link, sh_info in sections:
            if sh_offset + sh_size > len(data) or sh_link >= len(sections):
                continue
            str_off, str_size = sections[sh_link][4], sections[sh_link][5]
            strtab = data[str_off:str_off + str_size]
            if sh_type == 6:  # SHT_DYNAMIC
                for dpos in range(sh_offset, sh_offset + sh_size - 15, 16):
                    d_tag, d_val = struct.unpack_from("<qQ", data, dpos)
                    if d_tag == 0:
                        break
                    if d_tag == 1:  # DT_NEEDED
                        needed.append(read_cstr(strtab, d_val))
                    elif d_tag == 15:  # DT_RPATH
                        rpaths.extend(e for e in read_cstr(strtab, d_val).split(":") if e)
                    elif d_tag == 29:  # DT_RUNPATH
                        runpaths.extend(e for e in read_cstr(strtab, d_val).split(":") if e)
            elif sh_type == 0x6FFFFFFE:  # SHT_GNU_verneed
                pos, end = sh_offset, sh_offset + sh_size
                for _ in range(sh_info or 1024):
                    if pos + 16 > end:
                        break
                    _, vn_cnt, _, vn_aux, vn_next = struct.unpack_from("<HHIII", data, pos)
                    aux = pos + vn_aux
                    for _ in range(vn_cnt):
                        if aux + 16 > end:
                            break
                        _, _, _, vna_name, vna_next = struct.unpack_from("<IHHII", data, aux)
                        tag = read_cstr(strtab, vna_name)
                        if tag.startswith("GLIBC_"):
                            ver = tag[len("GLIBC_"):]
                            if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", ver):
                                glibc_versions.append(ver)
                        elif tag.startswith("GLIBCXX_"):
                            ver = tag[len("GLIBCXX_"):]
                            if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", ver):
                                glibcxx_versions.append(ver)
                        if not vna_next:
                            break
                        aux += vna_next
                    if not vn_next:
                        break
                    pos += vn_next

    return {
        "e_type": e_type,
        "e_machine": e_machine,
        "needed": needed,
        "rpaths": rpaths,
        "runpaths": runpaths,
        "glibc_versions": glibc_versions,
        "glibcxx_versions": glibcxx_versions,
    }


def verify_linux_module_elfs(
    *,
    stage_dir: Path,
    host_type: str,
    host_series: str,
    host_version: str,
    arch: str,
    runtime_common: Path,
    extension_dir: str | None = None,
    host_prefix: Path | None = None,
    max_glibc: str = "2.28",
    max_glibcxx: str = "3.4.25",
) -> None:
    """Strict pure-Python ELF closure gate for Linux v2 PHP & PostgreSQL extension modules.

    Verifies every staged ELF64 binary against BOTH flat (/package/<host>/<series>/...)
    and nested (/package/<host>/<series>/<version>/...) install layouts:
      - matching ELF architecture, GLIBC <= max_glibc, GLIBCXX <= max_glibcxx
      - DT_RPATH (not DT_RUNPATH-only) with $ORIGIN-only entries
      - DT_RPATH reaches common/lib under BOTH flat and nested layouts
      - Every non-base DT_NEEDED library physically exists in the $ORIGIN-expanded
        search directories (module stage, host prefix, or runtime_common) under BOTH layouts
    """
    expected_machine = {"x86_64": 0x3E, "arm64": 0xB7}.get(arch)
    if expected_machine is None:
        raise ValueError(f"Unsupported Linux ELF architecture: {arch!r}")
    if host_type not in ("php", "postgresql"):
        raise ValueError(f"Unsupported Linux module host_type: {host_type!r}")
    if host_type == "php" and not extension_dir:
        raise ValueError("extension_dir is required for PHP module ELF verification")

    def ver_tuple(value: str) -> tuple[int, int, int]:
        parts = tuple(int(p) for p in value.split("."))
        return parts + (0,) * (3 - len(parts))

    glibc_ceiling = ver_tuple(max_glibc)
    glibcxx_ceiling = ver_tuple(max_glibcxx)
    stage_dir = Path(stage_dir).resolve()
    runtime_common = Path(runtime_common).resolve()
    host_prefix_resolved = Path(host_prefix).resolve() if host_prefix is not None else None

    if not (runtime_common / "lib").is_dir():
        raise ValueError(f"runtime_common/lib directory missing: {runtime_common / 'lib'}")

    # Collect virtual relative paths of all staged module files under the host prefix
    staged_rel_files: set[str] = set()
    elf_items: list[tuple[Path, str]] = []
    for item in sorted(stage_dir.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        rel_in_stage = item.relative_to(stage_dir).as_posix()
        install_rel = (
            posixpath.join(extension_dir.strip("/"), rel_in_stage)
            if host_type == "php"
            else rel_in_stage
        )
        staged_rel_files.add(install_rel)
        with item.open("rb") as fh:
            if fh.read(4) == b"\x7fELF":
                elf_items.append((item, install_rel))

    if not elf_items:
        return

    virtual_root = "/opt/servbay/package"
    common_virtual = f"{virtual_root}/common"
    common_lib_virtual = f"{common_virtual}/lib"

    errors: list[str] = []
    for item, install_rel in elf_items:
        info = _parse_elf64_dynamic_and_verneed(item.read_bytes())
        if info is None:
            continue
        if info["e_machine"] != expected_machine:
            errors.append(f"{install_rel}: arch mismatch e_machine={info['e_machine']:#x} (expected {expected_machine:#x})")
            continue
        for ver in info["glibc_versions"]:
            if ver_tuple(ver) > glibc_ceiling:
                errors.append(f"{install_rel}: requires GLIBC_{ver} > {max_glibc}")
        for ver in info["glibcxx_versions"]:
            if ver_tuple(ver) > glibcxx_ceiling:
                errors.append(f"{install_rel}: requires GLIBCXX_{ver} > {max_glibcxx}")
        if not info["rpaths"]:
            if info["runpaths"]:
                errors.append(f"{install_rel}: uses DT_RUNPATH instead of DT_RPATH (--force-rpath required)")
            else:
                errors.append(f"{install_rel}: missing DT_RPATH")
            continue
        bad_entries = [e for e in info["rpaths"] if not e.startswith("$ORIGIN")]
        if bad_entries:
            errors.append(f"{install_rel}: non-$ORIGIN DT_RPATH entries {bad_entries}")
            continue

        non_base = [lib for lib in info["needed"] if lib not in STANDARD_LINUX_BASE_LIBS]

        layouts = (
            ("flat", f"{virtual_root}/{host_type}/{host_series}"),
            ("nested", f"{virtual_root}/{host_type}/{host_series}/{host_version}"),
        )
        for layout_label, host_virtual in layouts:
            elf_virtual = posixpath.join(host_virtual, install_rel)
            elf_dir_virtual = posixpath.dirname(elf_virtual)
            expanded_dirs = [
                posixpath.normpath(entry.replace("$ORIGIN", elf_dir_virtual, 1))
                for entry in info["rpaths"]
            ]
            if common_lib_virtual not in expanded_dirs:
                errors.append(
                    f"{install_rel} ({layout_label}): DT_RPATH does not reach {common_lib_virtual}; got {expanded_dirs}"
                )
            missing_libs: list[str] = []
            for lib in non_base:
                found = False
                for vdir in expanded_dirs:
                    if vdir == common_virtual or vdir.startswith(common_virtual + "/"):
                        sub = vdir[len(common_virtual):].lstrip("/")
                        cand = (runtime_common / sub / lib) if sub else (runtime_common / lib)
                        if cand.exists():
                            found = True
                            break
                    elif vdir == host_virtual or vdir.startswith(host_virtual + "/"):
                        sub = vdir[len(host_virtual):].lstrip("/")
                        rel_cand = posixpath.join(sub, lib) if sub else lib
                        if rel_cand in staged_rel_files:
                            found = True
                            break
                        if host_prefix_resolved is not None and (host_prefix_resolved / rel_cand).exists():
                            found = True
                            break
                if not found:
                    missing_libs.append(lib)
            if missing_libs:
                errors.append(
                    f"{install_rel} ({layout_label}): unresolved DT_NEEDED {missing_libs} (rpath={info['rpaths']})"
                )

    if errors:
        raise ValueError(
            f"Linux v2 module ELF verification failed ({len(errors)} issue(s)): " + "; ".join(errors[:10])
        )


def relocate_linux_module_stage(
    *,
    stage_dir: Path,
    host_type: str,
    host_series: str,
    extension_dir: str | None = None,
) -> list[tuple[str, str]]:
    """Strip debug symbols and write flat+nested $ORIGIN DT_RPATH on every staged Linux module ELF."""
    if host_type == "php" and not extension_dir:
        raise ValueError("extension_dir is required when relocating PHP module ELFs")
    stage = Path(stage_dir).resolve()
    relocated: list[tuple[str, str]] = []
    for item in sorted(stage.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        hdr = item.open("rb").read(20)
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF" or hdr[4] != 2 or hdr[5] != 1:
            continue
        if struct.unpack_from("<H", hdr, 16)[0] not in (2, 3):
            continue
        rel_in_stage = item.relative_to(stage).as_posix()
        install_rel = (
            posixpath.join(extension_dir.strip("/"), rel_in_stage)
            if host_type == "php"
            else rel_in_stage
        )
        mode = item.stat().st_mode
        if not (mode & 0o200):
            os.chmod(str(item), mode | 0o200)
        subprocess.run(["strip", "--strip-unneeded", str(item)], stderr=subprocess.DEVNULL, check=False)
        rpath = compute_module_rpath(host_type, host_series, install_rel)
        res = subprocess.run(
            ["patchelf", "--force-rpath", "--set-rpath", rpath, str(item)],
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            if "SHT_NOTE" in (res.stderr or ""):
                subprocess.run(
                    ["objcopy", "--remove-section=.note.gnu.property", str(item)],
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                subprocess.run(
                    ["patchelf", "--force-rpath", "--set-rpath", rpath, str(item)],
                    check=True,
                )
            else:
                raise subprocess.CalledProcessError(res.returncode, res.args, stderr=res.stderr)
        if not (mode & 0o200):
            os.chmod(str(item), mode)
        print(f"Relocated {host_type} module {install_rel} -> DT_RPATH={rpath}")
        relocated.append((install_rel, rpath))
    return relocated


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
    if "--relocate-module" in sys.argv[1:]:
        parser = argparse.ArgumentParser(description="Relocate staged Linux v2 module ELFs with flat+nested DT_RPATH.")
        parser.add_argument("--relocate-module", action="store_true")
        parser.add_argument("--host-type", required=True, choices=("php", "postgresql"))
        parser.add_argument("--host-series", required=True)
        parser.add_argument("--stage-dir", required=True, type=Path)
        parser.add_argument("--extension-dir", default=None)
        args = parser.parse_args()
        relocate_linux_module_stage(
            stage_dir=args.stage_dir,
            host_type=args.host_type,
            host_series=args.host_series,
            extension_dir=args.extension_dir,
        )
        return 0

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
