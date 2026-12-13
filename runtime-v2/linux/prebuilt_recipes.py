#!/usr/bin/env python3
"""Declarative prebuilt Linux v2 package catalog and staging engine.

Covers upstream-distributed Linux x86_64 + arm64 packages (23 packages total) that
do not require compiling against ServBay Linux Devlib. Every staged payload is
normalized to the exact `package_layout.package_layout(..., os="linux")` tree
before `build_linux_pkg.py` runs ELF verification and schema-2 packing.
"""

import argparse
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Dict, Optional
import urllib.request
import zipfile


ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


package_layout = _load("linux_prebuilt_layout", "runtime/ci/package_layout.py")


@dataclass(frozen=True)
class PrebuiltSpec:
    name: str
    url_templates: Dict[str, str]  # arch ("x86_64" | "arm64") -> URL template with {version}
    archive_kind: str  # "tar", "zip", "raw_bin", "raw_file"
    stage_mode: str  # "strip1_tree", "tree", "single_bin", "raw_file", "rust_components"
    binary_relpath: str = ""  # relative inside package_root for single_bin / raw_file
    source_member: str = ""  # optional filename inside archive for single_bin


def _arch_map(x86_64_url: str, arm64_url: Optional[str] = None) -> Dict[str, str]:
    return {"x86_64": x86_64_url, "arm64": arm64_url or x86_64_url}


PREBUILT_SPECS: Dict[str, PrebuiltSpec] = {
    "caddy": PrebuiltSpec(
        name="caddy",
        url_templates=_arch_map(
            "https://github.com/caddyserver/caddy/releases/download/v{version}/caddy_{version}_linux_amd64.tar.gz",
            "https://github.com/caddyserver/caddy/releases/download/v{version}/caddy_{version}_linux_arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="single_bin",
        binary_relpath="bin/caddy",
        source_member="caddy",
    ),
    "node": PrebuiltSpec(
        name="node",
        url_templates=_arch_map(
            "https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.xz",
            "https://nodejs.org/dist/v{version}/node-v{version}-linux-arm64.tar.xz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "go": PrebuiltSpec(
        name="go",
        url_templates=_arch_map(
            "https://go.dev/dl/go{version}.linux-amd64.tar.gz",
            "https://go.dev/dl/go{version}.linux-arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "rust": PrebuiltSpec(
        name="rust",
        url_templates=_arch_map(
            "https://static.rust-lang.org/dist/rust-{version}-x86_64-unknown-linux-gnu.tar.xz",
            "https://static.rust-lang.org/dist/rust-{version}-aarch64-unknown-linux-gnu.tar.xz",
        ),
        archive_kind="tar",
        stage_mode="rust_components",
    ),
    "deno": PrebuiltSpec(
        name="deno",
        url_templates=_arch_map(
            "https://github.com/denoland/deno/releases/download/v{version}/deno-x86_64-unknown-linux-gnu.zip",
            "https://github.com/denoland/deno/releases/download/v{version}/deno-aarch64-unknown-linux-gnu.zip",
        ),
        archive_kind="zip",
        stage_mode="single_bin",
        binary_relpath="bin/deno",
        source_member="deno",
    ),
    "bun": PrebuiltSpec(
        name="bun",
        url_templates=_arch_map(
            "https://github.com/oven-sh/bun/releases/download/bun-v{version}/bun-linux-x64.zip",
            "https://github.com/oven-sh/bun/releases/download/bun-v{version}/bun-linux-aarch64.zip",
        ),
        archive_kind="zip",
        stage_mode="single_bin",
        binary_relpath="bin/bun",
        source_member="bun",
    ),
    "dotnetsdk": PrebuiltSpec(
        name="dotnetsdk",
        url_templates=_arch_map(
            "https://builds.dotnet.microsoft.com/dotnet/Sdk/{version}/dotnet-sdk-{version}-linux-x64.tar.gz",
            "https://builds.dotnet.microsoft.com/dotnet/Sdk/{version}/dotnet-sdk-{version}-linux-arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="tree",
    ),
    "openjdk": PrebuiltSpec(
        name="openjdk",
        url_templates=_arch_map(
            "https://api.adoptium.net/v3/binary/version/jdk-{version}/linux/x64/jdk/hotspot/normal/eclipse",
            "https://api.adoptium.net/v3/binary/version/jdk-{version}/linux/aarch64/jdk/hotspot/normal/eclipse",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "mailpit": PrebuiltSpec(
        name="mailpit",
        url_templates=_arch_map(
            "https://github.com/axllent/mailpit/releases/download/v{version}/mailpit-linux-amd64.tar.gz",
            "https://github.com/axllent/mailpit/releases/download/v{version}/mailpit-linux-arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="single_bin",
        binary_relpath="bin/mailpit",
        source_member="mailpit",
    ),
    "meilisearch": PrebuiltSpec(
        name="meilisearch",
        url_templates=_arch_map(
            "https://github.com/meilisearch/meilisearch/releases/download/v{version}/meilisearch-linux-amd64",
            "https://github.com/meilisearch/meilisearch/releases/download/v{version}/meilisearch-linux-aarch64",
        ),
        archive_kind="raw_bin",
        stage_mode="single_bin",
        binary_relpath="bin/meilisearch",
    ),
    "typesense": PrebuiltSpec(
        name="typesense",
        url_templates=_arch_map(
            "https://dl.typesense.org/releases/{version}/typesense-server-{version}-linux-amd64.tar.gz",
            "https://dl.typesense.org/releases/{version}/typesense-server-{version}-linux-arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="single_bin",
        binary_relpath="bin/typesense-server",
        source_member="typesense-server",
    ),
    "minio": PrebuiltSpec(
        name="minio",
        url_templates=_arch_map(
            "https://dl.min.io/server/minio/release/linux-amd64/archive/minio.{version}",
            "https://dl.min.io/server/minio/release/linux-arm64/archive/minio.{version}",
        ),
        archive_kind="raw_bin",
        stage_mode="single_bin",
        binary_relpath="bin/minio",
    ),
    "frp": PrebuiltSpec(
        name="frp",
        url_templates=_arch_map(
            "https://github.com/fatedier/frp/releases/download/v{version}/frp_{version}_linux_amd64.tar.gz",
            "https://github.com/fatedier/frp/releases/download/v{version}/frp_{version}_linux_arm64.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="single_bin",
        binary_relpath="bin/frpc",
        source_member="frpc",
    ),
    "ngrok": PrebuiltSpec(
        name="ngrok",
        url_templates=_arch_map(
            "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-amd64.tgz",
            "https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz",
        ),
        archive_kind="tar",
        stage_mode="single_bin",
        binary_relpath="bin/ngrok",
        source_member="ngrok",
    ),
    "cloudflared": PrebuiltSpec(
        name="cloudflared",
        url_templates=_arch_map(
            "https://github.com/cloudflare/cloudflared/releases/download/{version}/cloudflared-linux-amd64",
            "https://github.com/cloudflare/cloudflared/releases/download/{version}/cloudflared-linux-arm64",
        ),
        archive_kind="raw_bin",
        stage_mode="single_bin",
        binary_relpath="bin/cloudflared",
    ),
    "pinggy": PrebuiltSpec(
        name="pinggy",
        url_templates=_arch_map(
            "https://github.com/Pinggy-io/cli-js/releases/download/v{version}/pinggy-linux-x64",
            "https://github.com/Pinggy-io/cli-js/releases/download/v{version}/pinggy-linux-arm64",
        ),
        archive_kind="raw_bin",
        stage_mode="single_bin",
        binary_relpath="bin/pinggy",
    ),
    "mongodb": PrebuiltSpec(
        name="mongodb",
        url_templates=_arch_map(
            "https://fastdl.mongodb.org/linux/mongodb-linux-x86_64-rhel8-{version}.tgz",
            "https://fastdl.mongodb.org/linux/mongodb-linux-aarch64-rhel8-{version}.tgz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "mongosh": PrebuiltSpec(
        name="mongosh",
        url_templates=_arch_map(
            "https://downloads.mongodb.com/compass/mongosh-{version}-linux-x64.tgz",
            "https://downloads.mongodb.com/compass/mongosh-{version}-linux-arm64.tgz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "mongotools": PrebuiltSpec(
        name="mongotools",
        url_templates=_arch_map(
            "https://fastdl.mongodb.org/tools/db/mongodb-database-tools-rhel88-x86_64-{version}.tgz",
            "https://fastdl.mongodb.org/tools/db/mongodb-database-tools-rhel88-aarch64-{version}.tgz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "composer": PrebuiltSpec(
        name="composer",
        url_templates=_arch_map(
            "https://getcomposer.org/download/{version}/composer.phar",
        ),
        archive_kind="raw_bin",
        stage_mode="single_bin",
        binary_relpath="bin/composer",
    ),
    "maven": PrebuiltSpec(
        name="maven",
        url_templates=_arch_map(
            "https://archive.apache.org/dist/maven/maven-3/{version}/binaries/apache-maven-{version}-bin.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
    "ollama": PrebuiltSpec(
        name="ollama",
        url_templates=_arch_map(
            "https://github.com/ollama/ollama/releases/download/v{version}/ollama-linux-amd64.tar.zst",
            "https://github.com/ollama/ollama/releases/download/v{version}/ollama-linux-arm64.tar.zst",
        ),
        archive_kind="tar_zst",
        stage_mode="tree",
    ),
    "adminer": PrebuiltSpec(
        name="adminer",
        url_templates=_arch_map(
            "https://github.com/vrana/adminer/releases/download/v{version}/adminer-{version}.php",
        ),
        archive_kind="raw_file",
        stage_mode="raw_file",
        binary_relpath="index.php",
    ),
    "phpmyadmin": PrebuiltSpec(
        name="phpmyadmin",
        url_templates=_arch_map(
            "https://files.phpmyadmin.net/phpMyAdmin/{version}/phpMyAdmin-{version}-all-languages.tar.gz",
        ),
        archive_kind="tar",
        stage_mode="strip1_tree",
    ),
}


SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _resolve_zulu_linux_openjdk_url(version: str, arch: str) -> str:
    zulu_arch = "x64" if arch == "x86_64" else "aarch64"
    api_url = (
        "https://api.azul.com/metadata/v1/zulu/packages/"
        f"?java_version={version}&os=linux_glibc&arch={zulu_arch}"
        "&archive_type=tar.gz&java_package_type=jdk&javafx_bundled=false"
        "&crac_supported=false&release_status=ga&availability_types=CA"
        "&latest=true&page_size=10"
    )
    req = urllib.request.Request(api_url, headers={"User-Agent": "ServBay-Builder/2.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    for item in items:
        jver = ".".join(str(x) for x in (item.get("java_version") or []))
        if jver == version and item.get("download_url"):
            return item["download_url"]
    if items and items[0].get("download_url"):
        return items[0]["download_url"]
    raise ValueError(f"Unable to resolve Azul Zulu Linux glibc OpenJDK {version} ({arch})")


def resolve_download_url(name: str, version: str, arch: str, *, override_url: Optional[str] = None) -> str:
    if name not in PREBUILT_SPECS:
        raise ValueError(f"Unsupported Linux prebuilt package: {name}")
    if arch not in ("x86_64", "arm64"):
        raise ValueError(f"Unsupported Linux arch: {arch}")
    if not SAFE_VERSION_RE.fullmatch(version):
        raise ValueError(f"Unsafe package version (only [A-Za-z0-9._-] allowed, no '+'): {version!r}")
    if override_url:
        return override_url
    if name == "openjdk":
        return _resolve_zulu_linux_openjdk_url(version, arch)
    return PREBUILT_SPECS[name].url_templates[arch].format(version=version)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_extract_tar(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Unsafe tar member path: {member.name}")
        tf.extractall(dest, filter="tar")


def _safe_extract_zip(archive: Path, dest: Path) -> None:
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
                raise ValueError(f"Unsafe zip member path: {info.filename}")
        zf.extractall(dest)


def stage_prebuilt_archive(
    *,
    name: str,
    version: str,
    arch: str,
    archive_path: Path,
    staged_root: Path,
    expected_sha256: Optional[str] = None,
) -> dict:
    if name not in PREBUILT_SPECS:
        raise ValueError(f"Unsupported Linux prebuilt package: {name}")
    spec = PREBUILT_SPECS[name]
    layout = package_layout.package_layout(name, version, os="linux", arch=arch)
    archive_path = Path(archive_path).resolve()
    if not archive_path.is_file():
        raise ValueError(f"Input archive does not exist: {archive_path}")

    actual_sha = _sha256(archive_path)
    if expected_sha256 and actual_sha != expected_sha256.lower():
        raise ValueError(f"SHA256 mismatch for {archive_path.name}: expected {expected_sha256}, got {actual_sha}")

    payload_root = Path(staged_root).resolve() / layout["package_root"]
    if payload_root.exists():
        shutil.rmtree(payload_root)
    payload_root.mkdir(parents=True, exist_ok=True)

    if spec.stage_mode == "raw_file":
        target = payload_root / spec.binary_relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive_path, target)
    elif spec.archive_kind == "raw_bin":
        target = payload_root / spec.binary_relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive_path, target)
        target.chmod(0o755)
    else:
        with tempfile.TemporaryDirectory(prefix="servbay-linux-prebuilt-") as tmp:
            extract_dir = Path(tmp) / "extract"
            extract_dir.mkdir()
            if spec.archive_kind == "tar":
                _safe_extract_tar(archive_path, extract_dir)
            elif spec.archive_kind == "tar_zst":
                subprocess.run(["tar", "--zstd", "-xf", str(archive_path), "-C", str(extract_dir)], check=True)
            elif spec.archive_kind == "zip":
                _safe_extract_zip(archive_path, extract_dir)
            else:
                raise ValueError(f"Unsupported archive_kind: {spec.archive_kind}")

            if spec.stage_mode == "tree":
                shutil.copytree(extract_dir, payload_root, symlinks=True, dirs_exist_ok=True)
            elif spec.stage_mode == "strip1_tree":
                entries = [p for p in extract_dir.iterdir()]
                src_root = entries[0] if len(entries) == 1 and entries[0].is_dir() else extract_dir
                shutil.copytree(src_root, payload_root, symlinks=True, dirs_exist_ok=True)
            elif spec.stage_mode == "single_bin":
                matches = [p for p in extract_dir.rglob(spec.source_member) if p.is_file()]
                if not matches:
                    raise ValueError(f"Could not find {spec.source_member!r} inside {archive_path.name}")
                target = payload_root / spec.binary_relpath
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(matches[0], target)
                target.chmod(0o755)
            elif spec.stage_mode == "rust_components":
                entries = [p for p in extract_dir.iterdir()]
                src_root = entries[0] if len(entries) == 1 and entries[0].is_dir() else extract_dir
                for comp in sorted(src_root.iterdir()):
                    if comp.is_dir() and (comp / "manifest.in").is_file():
                        for sub in ("bin", "lib", "libexec", "share"):
                            sub_dir = comp / sub
                            if sub_dir.is_dir():
                                shutil.copytree(sub_dir, payload_root / sub, symlinks=True, dirs_exist_ok=True)
            else:
                raise ValueError(f"Unsupported stage_mode: {spec.stage_mode}")

    # Prune foreign-OS / foreign-arch jline-native & jansi-native libraries bundled in Maven 3.10+
    if name == "maven":
        keep_arch = "arm64" if arch == "arm64" else "x86_64"
        for native_root_name in ("jline-native", "jansi-native"):
            native_root = payload_root / "lib" / native_root_name
            if not native_root.is_dir():
                continue
            for os_dir in list(native_root.iterdir()):
                if not os_dir.is_dir():
                    continue
                if os_dir.name != "Linux":
                    shutil.rmtree(os_dir, ignore_errors=True)
                    continue
                for arch_dir in list(os_dir.iterdir()):
                    if arch_dir.is_dir() and arch_dir.name != keep_arch:
                        shutil.rmtree(arch_dir, ignore_errors=True)

    # Ensure entrypoint is present and executable (when non-PHP script)
    entrypoint = Path(staged_root).resolve() / layout["entrypoint"]["path"]
    if not entrypoint.exists():
        raise ValueError(f"Staged prebuilt payload missing expected entrypoint: {layout['entrypoint']['path']}")
    if not entrypoint.name.endswith(".php") and entrypoint.is_file():
        mode = stat.S_IMODE(entrypoint.stat().st_mode)
        entrypoint.chmod(mode | 0o755)

    return {
        "name": layout["name"],
        "version": version,
        "arch": arch,
        "package_root": layout["package_root"],
        "entrypoint": layout["entrypoint"]["path"],
        "source_sha256": actual_sha,
        "source_bytes": archive_path.stat().st_size,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List supported Linux prebuilt packages")
    parser.add_argument("--name")
    parser.add_argument("--version")
    parser.add_argument("--arch", choices=("x86_64", "arm64"))
    parser.add_argument("--input-archive", type=Path, help="Use a local archive instead of downloading")
    parser.add_argument("--source-url", help="Override upstream download URL")
    parser.add_argument("--expected-sha256", help="Verify input archive SHA256")
    parser.add_argument("--staged-root", type=Path)
    parser.add_argument("--save-source-to", type=Path, help="Persist downloaded source archive to this path")
    args = parser.parse_args()

    if args.list:
        print(json.dumps(sorted(PREBUILT_SPECS), indent=2))
        return 0

    for req in ("name", "version", "arch", "staged_root"):
        if not getattr(args, req):
            parser.error(f"--{req.replace('_', '-')} is required")

    url = resolve_download_url(args.name, args.version, args.arch, override_url=args.source_url)
    with tempfile.TemporaryDirectory(prefix="servbay-linux-dl-") as tmp:
        if args.input_archive:
            archive_path = args.input_archive
        else:
            filename = Path(url.split("?", 1)[0]).name or f"{args.name}-{args.version}"
            archive_path = Path(tmp) / filename
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.7.1"})
            with urllib.request.urlopen(req, timeout=180) as resp, archive_path.open("wb") as out:
                shutil.copyfileobj(resp, out, length=1 << 20)
        result = stage_prebuilt_archive(
            name=args.name,
            version=args.version,
            arch=args.arch,
            archive_path=archive_path,
            staged_root=args.staged_root,
            expected_sha256=args.expected_sha256,
        )
        if args.save_source_to:
            dest = args.save_source_to.resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive_path, dest)
            result["source_path"] = str(dest)
        result["source_url"] = url
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
