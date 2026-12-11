#!/usr/bin/env python3
"""Daily delta checker & dispatcher for ServBay v2 Linux dual-arch and Windows ARM64.

Compares active versions in runtime-v2/config/packages.conf, runtime-v2/config/modules.json,
and runtime-windows/windows-packages.txt against live objects on https://dl-v2.servbay.com
via HTTP HEAD, and dispatches only missing/updated builds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request

CDN_BASE = os.environ.get("BASE_V2_DOWNLOAD_URL", "https://dl-v2.servbay.com").rstrip("/")
BUILDER_REPO = os.environ.get("GITHUB_REPOSITORY", "ServBay/ServBay-PKG-Builder-v1")

# Permanently excluded from Linux/Windows v2 package builds (built into Yes! or blocked upstream)
EXCLUDED_PACKAGES = {"dnsmasq", "ai-gateway", "disk-cleaner", "mcp", "typesense"}

# Supported Linux v2 core packages & active series filter
LINUX_CORE_PACKAGES = {
    "nginx", "apache", "caddy", "mysql", "mariadb", "postgresql", "mongodb",
    "mongosh", "mongotools", "redis", "memcached", "php", "node", "go", "bun",
    "deno", "rust", "dotnetsdk", "openjdk", "python", "ruby", "mono", "git",
    "composer", "maven", "adminer", "phpmyadmin", "ollama", "minio", "meilisearch",
    "cloudflared", "frp", "ngrok", "pinggy", "mailpit",
}

WIN_ARM64_NATIVE = {"nginx", "apache", "postgresql", "mariadb", "mysql", "memcached"}
WIN_ARM64_PREBUILT = {
    "caddy", "redis", "node", "go", "bun", "deno", "rust", "dotnetsdk", "openjdk",
    "python", "ruby", "git", "composer", "maven", "adminer", "phpmyadmin", "ollama",
    "minio", "meilisearch", "cloudflared", "frp", "ngrok", "pinggy", "mailpit", "openssl",
}

# Active multi-version series tracked for Linux & Windows ARM64
ACTIVE_SERIES = {
    "postgresql": {"16", "17", "18"},
    "mariadb": {"11.4", "11.8"},
    "mysql": {"8.4"},
    "node": {"20", "22", "24"},
    "go": {"1.26", "1.27"},
    "dotnetsdk": {"8", "9", "10"},
    "openjdk": {"17", "21"},
    "python": {"3.12", "3.13"},
    "php": {"7.0", "7.1", "7.2", "7.3", "7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5", "8.6"},
}


def version_key(ver: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"([0-9]+)", ver)]


def series_of(pkg: str, ver: str) -> str:
    parts = ver.split(".")
    if pkg in ("postgresql", "node", "dotnetsdk", "openjdk"):
        return parts[0]
    if pkg in ("mariadb", "mysql", "go", "python", "php"):
        return ".".join(parts[:2])
    return "latest"


def head_exists(url: str) -> bool:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "ServBay-Updater/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return False
        raise


def sha256_url(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "ServBay-Updater/2.0"})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=180) as resp:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_packages_conf(path: Path) -> dict[str, dict[str, str]]:
    """Return latest version per (pkg, series) from runtime-v2/config/packages.conf."""
    latest: dict[str, dict[str, str]] = {}
    name_map = {"httpd": "apache", "nodejs": "node", "golang": "go", "dotnet": "dotnetsdk"}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cols = line.split()
        if len(cols) < 2:
            continue
        pkg = name_map.get(cols[0], cols[0])
        ver = cols[1]
        if pkg in EXCLUDED_PACKAGES:
            continue
        ser = series_of(pkg, ver)
        if pkg in ACTIVE_SERIES and ser not in ACTIVE_SERIES[pkg]:
            continue
        cur = latest.setdefault(pkg, {}).get(ser)
        if cur is None or version_key(ver) > version_key(cur):
            latest[pkg][ser] = ver
    return latest


def mod_source_url(name: str, ver: str, modules_cfg: dict) -> str | None:
    if name == "vector":
        return f"https://github.com/pgvector/pgvector/archive/refs/tags/v{ver}.tar.gz"
    if name == "zhparser":
        return f"https://github.com/amutu/zhparser/archive/refs/tags/v{ver}.tar.gz"
    if name == "postgis":
        return f"https://download.osgeo.org/postgis/source/postgis-{ver}.tar.gz"
    if name == "pgrouting":
        return f"https://github.com/pgRouting/pgrouting/archive/refs/tags/v{ver}.tar.gz"
    if name == "pg_jieba":
        pin = modules_cfg.get("recipes", {}).get("pg_jieba", {}).get("source_pins", {}).get(ver)
        return pin["url"] if pin else f"https://github.com/jaiminpan/pg_jieba/archive/refs/tags/v{ver}.tar.gz"
    if name == "phalcon":
        return f"https://github.com/phalcon/cphalcon/archive/refs/tags/v{ver}.tar.gz"
    if name == "scws":
        return f"https://github.com/naizhao/scws/archive/refs/tags/v{ver}.tar.gz"
    if name == "swoole" and ver == "6.2.0-dev":
        return "https://github.com/swoole/swoole-src/archive/88fc55029c.tar.gz"
    if name == "redis":
        return f"https://pecl.php.net/get/redis-{ver}.tgz"
    return f"https://pecl.php.net/get/{name}-{ver}.tgz"


def gh_dispatch(repo: str, workflow: str, fields: dict[str, str], dry_run: bool, ref: str = "main") -> None:
    label = f"{repo}/{workflow} {fields}"
    if dry_run:
        print(f"[DRY-RUN] dispatch {label}")
        return
    cmd = ["gh", "workflow", "run", workflow, "-R", repo, "--ref", ref]
    for k, v in fields.items():
        cmd.extend(["-f", f"{k}={v}"])
    print(f"[DISPATCH] {label}")
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scope", choices=("all", "linux", "windows-arm64"), default="all")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-dispatches", type=int, default=20)
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    desired = parse_packages_conf(repo_root / "runtime-v2/config/packages.conf")
    modules_cfg = json.loads((repo_root / "runtime-v2/config/modules.json").read_text(encoding="utf-8"))

    dispatched = 0

    def can_dispatch() -> bool:
        return dispatched < args.max_dispatches

    # 1. Linux v2 dual-arch core packages
    if args.scope in ("all", "linux"):
        print("=== Checking Linux v2 Dual-Arch Core Packages ===")
        for pkg in sorted(LINUX_CORE_PACKAGES):
            for ser, ver in sorted(desired.get(pkg, {}).items()):
                ux = f"{CDN_BASE}/Linux/packages/x86_64/{pkg}/{pkg}-{ver}.tar.gz"
                ua = f"{CDN_BASE}/Linux/packages/arm64/{pkg}/{pkg}-{ver}.tar.gz"
                if head_exists(ux) and head_exists(ua):
                    continue
                if not can_dispatch():
                    print(f"[LIMIT] deferring linux core {pkg} {ver}")
                    continue
                if pkg == "caddy":
                    curl = f"https://github.com/caddyserver/caddy/archive/refs/tags/v{ver}.tar.gz"
                    csha = "<caddy-src-sha>" if args.dry_run else sha256_url(curl)
                    gh_dispatch(BUILDER_REPO, "build-linux-v2.yml", {
                        "package": "caddy", "version": ver, "mode": "source",
                        "source_url": curl, "source_sha256": csha, "build_revision": "0",
                    }, args.dry_run)
                else:
                    gh_dispatch(BUILDER_REPO, "build-linux-v2.yml", {
                        "package": pkg, "version": ver, "build_revision": "0",
                    }, args.dry_run)
                dispatched += 1

        # 2. Linux v2 dual-arch PostgreSQL & PHP extensions (only for already-live host cores)
        print("=== Checking Linux v2 Dual-Arch Modules ===")
        recipe_to_mod = {"phpredis": "redis", "pgvector": "vector"}
        for host_type, ext_dir in (("postgresql", "pgsql-ext"), ("php", "php-ext")):
            for ser, mods in sorted(modules_cfg.get("hosts", {}).get(host_type, {}).items()):
                hver = desired.get(host_type, {}).get(ser)
                if not hver:
                    continue
                ux = f"{CDN_BASE}/Linux/packages/x86_64/{host_type}/{host_type}-{hver}.tar.gz"
                ua = f"{CDN_BASE}/Linux/packages/arm64/{host_type}/{host_type}-{hver}.tar.gz"
                if not (head_exists(ux) and head_exists(ua)):
                    continue
                host_shas_cache: tuple[str, str] | None = None
                for rname, mver in sorted(mods.items()):
                    if rname == "psr":
                        continue  # bundled into phalcon 4.x
                    mname = recipe_to_mod.get(rname, rname)
                    prefix = "pgsql" if host_type == "postgresql" else "php"
                    mx = f"{CDN_BASE}/Linux/{ext_dir}/x86_64/{ser}/ext-{mname}-{mver}-{prefix}{ser}.tar.gz"
                    ma = f"{CDN_BASE}/Linux/{ext_dir}/arm64/{ser}/ext-{mname}-{mver}-{prefix}{ser}.tar.gz"
                    if head_exists(mx) and head_exists(ma):
                        continue
                    if not can_dispatch():
                        print(f"[LIMIT] deferring linux mod {host_type} {ser} {mname} {mver}")
                        continue
                    murl = mod_source_url(mname, mver, modules_cfg)
                    if not murl:
                        continue
                    if not args.dry_run:
                        if host_shas_cache is None:
                            host_shas_cache = (sha256_url(ux), sha256_url(ua))
                        msha = sha256_url(murl)
                    else:
                        host_shas_cache = ("<sha-x86_64>", "<sha-arm64>")
                        msha = "<mod-sha>"
                    gh_dispatch(BUILDER_REPO, "build-linux-v2-modules.yml", {
                        "host_type": host_type, "host_series": ser, "host_version": hver,
                        "host_package_url_x86_64": ux, "host_package_sha256_x86_64": host_shas_cache[0],
                        "host_package_url_arm64": ua, "host_package_sha256_arm64": host_shas_cache[1],
                        "module_name": mname, "module_version": mver,
                        "module_source_url": murl, "module_source_sha256": msha,
                        "build_revision": "0",
                    }, args.dry_run)
                    dispatched += 1

    # 3. Windows ARM64 v2 core packages + pgvector
    if args.scope in ("all", "windows-arm64"):
        print("=== Checking Windows ARM64 v2 Core Packages ===")
        for pkg in sorted(WIN_ARM64_PREBUILT | WIN_ARM64_NATIVE):
            for ser, ver in sorted(desired.get(pkg, {}).items()):
                url = f"{CDN_BASE}/Windows/packages/arm64/{pkg}/{pkg}-{ver}-windows-arm64.7z"
                if head_exists(url):
                    continue
                if not can_dispatch():
                    print(f"[LIMIT] deferring win-arm64 core {pkg} {ver}")
                    continue
                if pkg == "caddy":
                    gh_dispatch(BUILDER_REPO, "build-windows-v2-caddy.yml", {
                        "version": ver, "arch": "all", "build_revision": "0",
                    }, args.dry_run)
                elif pkg in WIN_ARM64_NATIVE:
                    gh_dispatch(BUILDER_REPO, "build-windows-arm64-native.yml", {
                        "package": pkg, "version": ver, "build_revision": "0",
                    }, args.dry_run)
                else:
                    gh_dispatch(BUILDER_REPO, "build-windows-arm64-v2-package.yml", {
                        "package": pkg, "version": ver, "build_revision": "0",
                    }, args.dry_run)
                dispatched += 1

        print("=== Checking Windows ARM64 v2 pgvector ===")
        pg_mods = modules_cfg.get("hosts", {}).get("postgresql", {})
        for ser in sorted(ACTIVE_SERIES["postgresql"]):
            hver = desired.get("postgresql", {}).get(ser)
            vver = pg_mods.get(ser, {}).get("pgvector")
            if not (hver and vver):
                continue
            pg_url = f"{CDN_BASE}/Windows/packages/arm64/postgresql/postgresql-{hver}-windows-arm64.7z"
            ext_url = f"{CDN_BASE}/Windows/pgsql-ext/arm64/{ser}/ext-vector-{vver}-pgsql{ser}.7z"
            if head_exists(ext_url) or not head_exists(pg_url):
                continue
            if not can_dispatch():
                continue
            pg_sha = "<pg-sha>" if args.dry_run else sha256_url(pg_url)
            gh_dispatch(BUILDER_REPO, "build-windows-pgvector.yml", {
                "pg_major": ser, "pg_version": hver, "pgvector_version": vver,
                "arch": "arm64", "pg_package_url": pg_url, "pg_package_sha256": pg_sha,
                "build_revision": "0",
            }, args.dry_run)
            dispatched += 1

    print(f"Done. Total dispatched: {dispatched} (dry_run={args.dry_run})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
