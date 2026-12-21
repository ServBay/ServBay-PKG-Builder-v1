#!/usr/bin/env python3
"""Clean-room macOS v2 relocation and execution smoke gate.

Simulates ServBay 2.0's Mach-O relocation (`@loader_path/...`) inside an isolated
temporary root outside `/Applications/ServBay` without deduplicating `LC_RPATH`,
verifies zero legacy `/Applications/ServBay/` references or duplicate `LC_RPATH`s
remain, re-signs modified Mach-O files, and runs smoke checks with DYLD_* cleared.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile


_META_SPEC = importlib.util.spec_from_file_location(
    "servbay_package_meta_reloc",
    Path(__file__).parents[2] / "runtime/ci/package_meta.py",
)
_META = importlib.util.module_from_spec(_META_SPEC)
_META_SPEC.loader.exec_module(_META)

MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
)
DYLIB_DEP_CMDS = frozenset({
    "LC_LOAD_DYLIB",
    "LC_LOAD_WEAK_DYLIB",
    "LC_REEXPORT_DYLIB",
    "LC_LAZY_LOAD_DYLIB",
    "LC_LOAD_UPWARD_DYLIB",
})
SERVBAY_SINGULAR_PREFIX = "/Applications/ServBay/package"
SERVBAY_PLURAL_PREFIX = "/Applications/ServBay/packages"


def loader_reference(binary_dir: Path, target: Path) -> str:
    """Compute `@loader_path/...` from binary_dir to target (mirrors macos_relocation.rs)."""
    rel = os.path.relpath(str(target), str(binary_dir))
    rel = rel.replace(os.sep, "/")
    if rel == ".":
        return "@loader_path"
    return f"@loader_path/{rel}"


def strip_servbay_prefix(path: str) -> str | None:
    """Return suffix relative to package root, rejecting plural `/Applications/ServBay/packages`."""
    if path == SERVBAY_PLURAL_PREFIX or path.startswith(SERVBAY_PLURAL_PREFIX + "/"):
        raise ValueError(f"Forbidden plural ServBay prefix in Mach-O path: {path}")
    if path == SERVBAY_SINGULAR_PREFIX:
        return ""
    if path.startswith(SERVBAY_SINGULAR_PREFIX + "/"):
        suffix = path[len(SERVBAY_SINGULAR_PREFIX) + 1:]
        norm = posixpath.normpath(suffix)
        if norm == ".." or norm.startswith("../"):
            raise ValueError(f"Escaping ServBay Mach-O path: {path}")
        return "" if norm == "." else norm
    return None


def parse_macho_paths(otool_output: str) -> dict:
    """Extract per-slice id, deps, and rpaths from `otool -l` output."""
    slices = re.split(r"(?m)^(?=Mach header\b)", otool_output)
    slices = [chunk for chunk in slices if "Load command " in chunk]
    if not slices:
        slices = [otool_output]

    ids, deps, rpaths = [], [], []
    per_slice_rpaths = []
    for chunk in slices:
        slice_r = []
        current_cmd = None
        for raw_line in chunk.splitlines():
            line = raw_line.strip()
            if line.startswith("cmd "):
                parts = line.split()
                current_cmd = parts[1] if len(parts) > 1 else None
                continue
            if current_cmd == "LC_ID_DYLIB" and line.startswith("name "):
                ids.append(line[5:].split(" (offset", 1)[0].strip())
            elif current_cmd in DYLIB_DEP_CMDS and line.startswith("name "):
                deps.append(line[5:].split(" (offset", 1)[0].strip())
            elif current_cmd == "LC_RPATH" and line.startswith("path "):
                rp = line[5:].split(" (offset", 1)[0].strip()
                rpaths.append(rp)
                slice_r.append(rp)
        per_slice_rpaths.append(slice_r)
    return {"ids": ids, "deps": deps, "rpaths": rpaths, "per_slice_rpaths": per_slice_rpaths}


def is_macho_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    if "testdata" in path.parts:
        return False
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    if magic not in MACHO_MAGICS:
        return False
    kind = subprocess.run(["/usr/bin/file", "-b", str(path)], check=True, capture_output=True, text=True).stdout
    return "Mach-O" in kind


def relocate_macho_file(binary_path: Path, reloc_root: Path) -> bool:
    """Relocate one Mach-O binary in-place without deduplicating LC_RPATH; returns True if modified."""
    out = subprocess.run(["/usr/bin/otool", "-l", str(binary_path)], check=True, capture_output=True, text=True).stdout
    _META.inspect_macho_load_commands(out, str(binary_path.relative_to(reloc_root)))
    parsed = parse_macho_paths(out)

    binary_dir = binary_path.parent
    args = []
    seen_changes = set()
    seen_rpath_changes = set()

    for old_id in parsed["ids"]:
        suffix = strip_servbay_prefix(old_id)
        if suffix is not None:
            new_id = loader_reference(binary_dir, reloc_root / suffix)
            if new_id != old_id:
                args.extend(["-id", new_id])
                break

    for old_dep in parsed["deps"]:
        suffix = strip_servbay_prefix(old_dep)
        if suffix is not None:
            new_dep = loader_reference(binary_dir, reloc_root / suffix)
            pair = (old_dep, new_dep)
            if new_dep != old_dep and pair not in seen_changes:
                seen_changes.add(pair)
                args.extend(["-change", old_dep, new_dep])

    # Deliberately refuse to deduplicate LC_RPATHs: if two paths collapse to the same
    # relocated value, install_name_tool or our post-check MUST fail loudly!
    for slice_rpaths in parsed["per_slice_rpaths"]:
        projected = {}
        for old_rp in slice_rpaths:
            suffix = strip_servbay_prefix(old_rp)
            new_rp = loader_reference(binary_dir, reloc_root / suffix) if suffix is not None else old_rp
            canon = _META._normalize_macho_rpath(new_rp)
            if canon in projected:
                raise ValueError(
                    f"Post-relocation duplicate LC_RPATH in {binary_path.relative_to(reloc_root)}: "
                    f"{old_rp!r} -> {new_rp!r} conflicts with {projected[canon]!r}"
                )
            projected[canon] = old_rp
            if suffix is not None and new_rp != old_rp and (old_rp, new_rp) not in seen_rpath_changes:
                seen_rpath_changes.add((old_rp, new_rp))
                args.extend(["-rpath", old_rp, new_rp])

    if not args:
        return False

    orig_mode = binary_path.stat().st_mode
    if not (orig_mode & 0o200):
        binary_path.chmod(orig_mode | 0o200)
    try:
        subprocess.run(["/usr/bin/install_name_tool", *args, str(binary_path)], check=True, capture_output=True, text=True)
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(binary_path)], check=True, capture_output=True, text=True)
    finally:
        if not (orig_mode & 0o200):
            binary_path.chmod(orig_mode)

    # Re-inspect after relocation: ZERO /Applications/ServBay/ references and ZERO duplicate LC_RPATHs may remain.
    after = subprocess.run(["/usr/bin/otool", "-l", str(binary_path)], check=True, capture_output=True, text=True).stdout
    _META.inspect_macho_load_commands(after, str(binary_path.relative_to(reloc_root)))
    after_parsed = parse_macho_paths(after)
    for field in ("ids", "deps", "rpaths"):
        for val in after_parsed[field]:
            if "/Applications/ServBay/" in val:
                raise ValueError(
                    f"Unrelocated /Applications/ServBay/ path remained in {binary_path.relative_to(reloc_root)} ({field}): {val}"
                )
    return True


def relocate_tree(tree_root: Path, reloc_root: Path) -> tuple[int, int]:
    """Relocate all Mach-O files under tree_root relative to reloc_root."""
    machos = [path for path in sorted(tree_root.rglob("*")) if is_macho_file(path)]
    if not machos:
        return 0, 0
    modified = 0
    workers = min(8, os.cpu_count() or 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(relocate_macho_file, path, reloc_root) for path in machos]
        for fut in futures:
            if fut.result():
                modified += 1
    return len(machos), modified


def clean_exec_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DYLD_", "LD_", "SERVBAY_"))
    }
    env["LC_ALL"] = "C"
    return env


def package_smoke_commands(name: str, version: str, reloc_root: Path) -> list[list[str]]:
    major = _META.package_metadata(name, version)["major"]
    candidates = {
        "php": [
            [str(reloc_root / "php" / major / "bin/php"), "-n", "-v"],
            [str(reloc_root / "php" / major / "bin/php-cgi"), "-n", "-v"],
            [str(reloc_root / "php" / major / "sbin/php-fpm"), "-n", "-v"],
        ],
        "postgresql": [
            [str(reloc_root / "postgresql" / major / "bin/psql"), "-V"],
            [str(reloc_root / "postgresql" / major / "bin/initdb"), "--version"],
        ],
        "mysql": [
            [str(reloc_root / "mysql" / major / "bin/mysql"), "-V"],
            [str(reloc_root / "mysql" / major / "bin/mysqld"), "--version"],
        ],
        "mariadb": [
            [str(reloc_root / "mariadb" / major / "bin/mariadb"), "-V"],
        ],
        "apache": [
            [str(reloc_root / "apache/sbin/httpd"), "-v"],
        ],
        "nginx": [
            [str(reloc_root / "nginx/sbin/nginx"), "-v"],
        ],
        "dnsmasq": [
            [str(reloc_root / "dnsmasq/sbin/dnsmasq"), "-v"],
        ],
        "memcached": [
            [str(reloc_root / "memcached/bin/memcached"), "-V"],
        ],
        "git": [
            [str(reloc_root / "git/bin/git"), "--version"],
        ],
        "subversion": [
            [str(reloc_root / "subversion/bin/svn"), "--version", "--quiet"],
        ],
        "python": [
            [str(reloc_root / "python" / major / f"bin/python{major}"), "-V"],
        ],
        "ruby": [
            [str(reloc_root / "ruby" / major / "bin/ruby"), "-v"],
        ],
        "redis": [
            [str(reloc_root / "redis" / major / "bin/redis-server"), "-v"],
        ],
    }
    return [cmd for cmd in candidates.get(name, []) if Path(cmd[0]).is_file()]


def copy_common_runtime(common_src: Path, common_dst: Path) -> None:
    """Copy common/ runtime libraries (excluding heavy headers/static) into reloc_root/common."""
    common_dst.mkdir(parents=True, exist_ok=True)
    for sub in ("lib", "openssl", "imap-uw", "share", "etc"):
        src = common_src / sub
        if src.exists():
            shutil.copytree(src, common_dst / sub, symlinks=True, ignore=shutil.ignore_patterns("*.a", "pkgconfig"))


def verify_package(package_tar: Path, name: str, version: str, common_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="sb-reloc-verify-") as tmp:
        reloc_root = Path(tmp) / "relocated-root"
        reloc_root.mkdir()
        with tarfile.open(package_tar, "r:gz") as tf:
            tf.extractall(reloc_root, filter="tar")
        total, modified = relocate_tree(reloc_root, reloc_root)
        smoke_cmds = package_smoke_commands(name, version, reloc_root)
        if modified > 0 and smoke_cmds:
            copy_common_runtime(common_dir, reloc_root / "common")
            relocate_tree(reloc_root / "common", reloc_root)
        env = clean_exec_env()
        for cmd in smoke_cmds:
            res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                raise RuntimeError(
                    f"Relocated smoke command failed ({' '.join(cmd)}): rc={res.returncode}\n"
                    f"stdout={res.stdout}\nstderr={res.stderr}"
                )
        print(
            f"[verify_macos_relocation] PASS package={name}-{version}: "
            f"macho={total}, relocated={modified}, smoke_cmds={len(smoke_cmds)}"
        )


def verify_module(module_dir: Path, host_tar: Path, common_dir: Path) -> None:
    meta_file = module_dir / "meta.json"
    if not meta_file.is_file():
        meta_file = module_dir / "candidate.json"
    payload_meta = json.loads(meta_file.read_text())
    meta = payload_meta["meta"] if payload_meta.get("publishable") is False else payload_meta
    manifest = json.loads((module_dir / meta["manifest_filename"]).read_text())
    module_tar = module_dir / meta["filename"]
    host = manifest["host"]

    with tempfile.TemporaryDirectory(prefix="sb-reloc-mod-verify-") as tmp:
        reloc_root = Path(tmp) / "relocated-root"
        reloc_root.mkdir()
        with tarfile.open(host_tar, "r:gz") as tf:
            tf.extractall(reloc_root, filter="tar")
        host_prefix = reloc_root / host["type"] / host["series"]

        if host["type"] == "php":
            first_install = manifest["files"][0]["install_path"]
            ext_rel_dir = posixpath.dirname(first_install)
            ext_dir = host_prefix / ext_rel_dir if ext_rel_dir else host_prefix
            ext_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(module_tar, "r:gz") as tf:
                tf.extractall(ext_dir, filter="tar")
            host_total, host_reloc = relocate_tree(host_prefix, reloc_root)
            copy_common_runtime(common_dir, reloc_root / "common")
            relocate_tree(reloc_root / "common", reloc_root)

            provides = manifest["provides"]
            args = [
                str(host_prefix / "bin/php"),
                "-n",
                "-d", "display_errors=stderr",
                "-d", f"extension_dir={ext_dir}",
            ]
            for ext_name in sorted(provides, key=lambda v: v != "psr"):
                directive = "zend_extension=" if ext_name == "xdebug" else "extension="
                args.extend(["-d", directive + str(ext_dir / f"{ext_name}.so")])
            code = (
                "echo json_encode(array_map(function($n){$r=new ReflectionExtension($n);"
                "return array($r->getName(),$r->getVersion());},array("
                + ",".join(json.dumps(n) for n in provides)
                + ")));"
            )
            res = subprocess.run(args + ["-r", code], env=clean_exec_env(), capture_output=True, text=True, timeout=30)
            if res.returncode != 0 or res.stderr.strip():
                raise RuntimeError(
                    f"Relocated PHP module load failed ({meta['name']}): rc={res.returncode}\n"
                    f"stdout={res.stdout}\nstderr={res.stderr}"
                )
            print(
                f"[verify_macos_relocation] PASS php-module={meta['name']}-{meta['version']} "
                f"(php {host['series']}): tree_macho={host_total} (reloc={host_reloc}), "
                f"loaded={res.stdout.strip()}"
            )
        else:
            with tarfile.open(module_tar, "r:gz") as tf:
                tf.extractall(host_prefix, filter="tar")
            total, modified = relocate_tree(host_prefix, reloc_root)
            print(
                f"[verify_macos_relocation] PASS pgsql-module={meta['name']}-{meta['version']} "
                f"(pg {host['series']}): macho={total}, relocated={modified}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    p_pkg = sub.add_parser("package")
    p_pkg.add_argument("--package", required=True, type=Path)
    p_pkg.add_argument("--name", required=True)
    p_pkg.add_argument("--version", required=True)
    p_pkg.add_argument("--common-dir", required=True, type=Path)

    p_mod = sub.add_parser("module")
    p_mod.add_argument("--module-dir", required=True, type=Path)
    p_mod.add_argument("--host-archive", required=True, type=Path)
    p_mod.add_argument("--common-dir", required=True, type=Path)

    args = parser.parse_args()
    if args.mode == "package":
        verify_package(args.package, args.name, args.version, args.common_dir)
    else:
        verify_module(args.module_dir, args.host_archive, args.common_dir)


if __name__ == "__main__":
    main()
