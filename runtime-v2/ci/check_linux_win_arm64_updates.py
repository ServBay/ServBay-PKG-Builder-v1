#!/usr/bin/env python3
"""Daily delta checker & dispatcher for ServBay v2 Linux dual-arch, Windows x64, and Windows ARM64.

Compares desired versions in runtime-v2/config/packages.conf, runtime-v2/config/modules.json,
and the live Windows v1 x64 catalog against live ServBay v2 catalogs (https://www.servbay.com/api/v1/package
and /api/v1/extension), resolves verified upstream source URLs + SHA256s where required, and dispatches
only missing/updated builds with auto_publish=true so Uploader publishes automatically on success.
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
import urllib.parse
import urllib.request

CDN_BASE = os.environ.get("BASE_V2_DOWNLOAD_URL", "https://dl-v2.servbay.com").rstrip("/")
PACKAGE_API = os.environ.get("SERVBAY_PACKAGE_API", "https://www.servbay.com/api/v1/package")
EXTENSION_API = os.environ.get("SERVBAY_EXTENSION_API", "https://www.servbay.com/api/v1/extension")
BUILDER_REPO = os.environ.get("GITHUB_REPOSITORY", "ServBay/ServBay-PKG-Builder-v1")
UA = {"User-Agent": "ServBay-Updater/2.0"}

# Permanently excluded from Linux/Windows v2 package builds (built into Yes!, removed from Yes!, or blocked upstream)
EXCLUDED_PACKAGES = {"dnsmasq", "ai-gateway", "disk-cleaner", "mcp", "typesense", "simple-acme", "ngrok", "pinggy"}

# Linux v2 core packages split by build mode
LINUX_PREBUILT_PACKAGES = {
    "adminer", "bun", "cloudflared", "composer", "deno", "dotnetsdk", "frp", "go",
    "mailpit", "maven", "meilisearch", "minio", "mongodb", "mongosh", "mongotools",
    "node", "ollama", "openjdk", "phpmyadmin", "rust",
}
LINUX_SOURCE_PACKAGES = {
    "caddy", "nginx", "apache", "redis", "memcached", "git", "python", "ruby",
    "postgresql", "php", "mariadb", "mysql", "mono",
}
LINUX_CORE_PACKAGES = LINUX_PREBUILT_PACKAGES | LINUX_SOURCE_PACKAGES

# Windows ARM64 v2 packages split by workflow
WIN_ARM64_NATIVE = {"nginx", "mariadb", "mysql", "postgresql", "cloudflared", "minio", "meilisearch"}
WIN_ARM64_PREBUILT = {
    "apache", "memcached", "openssl", "redis", "node", "go", "bun", "deno", "rust",
    "dotnetsdk", "openjdk", "python", "ruby", "git", "composer", "maven", "adminer",
    "phpmyadmin", "ollama", "frp", "mailpit",
}

# Ordinary Windows x64 v2 packages repacked from live Windows v1 x64 via build-windows-v2-incremental.yml
WIN_X64_INCREMENTAL_SUPPORTED = {
    "nginx", "redis", "python", "node", "composer",
    "go", "ruby", "openjdk", "maven", "mysql", "mariadb", "mongodb",
    "apache", "git", "openssl", "phpmyadmin", "mongosh", "mongotools",
    "adminer", "dotnetsdk", "mailpit", "ollama", "minio", "meilisearch",
    "memcached", "rust", "deno", "bun", "cloudflared", "frp",
}

# Active multi-version series tracked for Linux & Windows ARM64
ACTIVE_SERIES = {
    "adminer": {"5", "6"},
    "composer": {"2", "2.2"},
    "postgresql": {"14", "15", "16", "17", "18"},
    "mariadb": {"10.11", "11.4", "11.8", "12.3", "13.1"},
    "mongodb": {"7.0", "8.0", "8.2", "8.3"},
    "mysql": {"8.0", "8.4", "9.7"},
    "node": {"20", "22", "24", "25", "26"},
    "go": {"1.25", "1.26", "1.27"},
    "dotnetsdk": {"8", "9", "10", "11"},
    "openjdk": {"11", "17", "21", "25", "27"},
    "python": {"3.11", "3.12", "3.13", "3.14", "3.15"},
    "php": {"7.0", "7.1", "7.2", "7.3", "7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5", "8.6"},
    "redis": {"6.2", "7.0", "7.2", "7.4", "8.0", "8.2", "8.4", "8.6", "8.8", "8.10", "8.12"},
    "ruby": {"3.3", "3.4", "4.0"},
}

WIN_X64_PG_SERIES = {"14", "15", "16", "17", "18"}

# Windows v2 PHP (x64 + arm64) via ServBay/PHP-Windows-Portable -> build-windows-v2-php.yml
PHP_PORTABLE_REPO = "ServBay/PHP-Windows-Portable"
PHP_PORTABLE_COLLECTOR_REF = "5f30d8e7fa7bc6448013919a37a2c65ee95051af"
WIN_PHP_ACTIVE_SERIES = ("8.2", "8.3", "8.4", "8.5", "8.6")


def version_key(ver: str):
    parts = re.findall(r"\d+|[A-Za-z]+", str(ver))
    out = []
    for p in parts:
        if p.isdigit():
            out.append((0, int(p), ""))
        else:
            out.append((1, 0, p.lower()))
    return out


def series_of(pkg: str, ver: str) -> str:
    parts = ver.split(".")
    if pkg in ("postgresql", "node", "dotnetsdk", "openjdk"):
        return parts[0]
    if pkg in ("mariadb", "mongodb", "mysql", "go", "python", "php", "redis", "ruby"):
        return ".".join(parts[:2])
    if pkg == "composer":
        return "2.2" if ver.startswith("2.2.") else "2"
    if pkg == "adminer":
        return parts[0]
    return "latest"


def normalize_api_major(pkg: str, api_major: str, ver: str) -> str:
    if pkg == "dotnetsdk" and api_major.endswith(".0"):
        return api_major[:-2]
    if pkg in ("postgresql", "node", "openjdk", "mariadb", "mongodb", "mysql", "go", "python", "php", "redis", "ruby", "composer", "adminer"):
        return series_of(pkg, ver)
    return "latest"


def http_headers(url: str) -> dict[str, str]:
    headers = dict(UA)
    if "api.github.com" in url:
        tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        headers["Accept"] = "application/vnd.github+json"
    return headers


def head_exists(url: str) -> bool:
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers=http_headers(url))
        if method == "GET":
            req.add_header("Range", "bytes=0-0")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return 200 <= resp.status < 300 or resp.status == 206
        except urllib.error.HTTPError as exc:
            if exc.code == 405 and method == "HEAD":
                continue
            if exc.code in (403, 404, 410):
                return False
            return False
        except Exception:
            return False
    return False


def fetch_json(url: str) -> dict | list:
    req = urllib.request.Request(url, headers=http_headers(url))
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sha256_url(url: str) -> str:
    req = urllib.request.Request(url, headers=http_headers(url))
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=240) as resp:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def fetch_package_catalog(
    os_name: str,
    cpu_arch: str,
    runtime_version: str,
    *,
    raw_major: bool = False,
) -> dict[tuple[str, str], dict]:
    qs = urllib.parse.urlencode({
        "uid": "00000000-0000-0000-0000-000000000000",
        "app_version": "2.0.0",
        "os": os_name,
        "cpu_arch": cpu_arch,
        "runtime_version": runtime_version,
    })
    payload = fetch_json(f"{PACKAGE_API}?{qs}")
    packages = (payload.get("data") or {}).get("packages") or []
    result: dict[tuple[str, str], dict] = {}
    for pkg in packages:
        name = pkg.get("name", "")
        for row in pkg.get("versions") or []:
            lv = str(row.get("latestVersion") or "")
            if not lv:
                continue
            raw_m = str(row.get("majorVersion") or "0")
            ser = raw_m if raw_major else normalize_api_major(name, raw_m, lv)
            cur = result.get((name, ser))
            if cur is None or version_key(lv) > version_key(cur["latestVersion"]):
                result[(name, ser)] = row
    return result


def fetch_extension_catalog(os_name: str, arch: str, ext_group: str, host_series: str) -> dict[str, dict]:
    qs = urllib.parse.urlencode({
        "os": os_name,
        "arch": arch,
        "runtime_version": "v2",
        "name": ext_group,
        "host_version": host_series,
    })
    try:
        payload = fetch_json(f"{EXTENSION_API}?{qs}")
    except Exception:
        return {}
    entries = (payload.get("data") or {}).get("extensions") or []
    out: dict[str, dict] = {}
    for e in entries:
        ename = str(e.get("extName") or e.get("ext_name") or "")
        ver = str(e.get("version") or "")
        if not ename or not ver:
            continue
        cur = out.get(ename)
        if cur is None or version_key(ver) > version_key(str(cur.get("version") or "")):
            out[ename] = e
    return out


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


def parse_all_packages_conf(path: Path) -> dict[str, dict[str, str]]:
    """Unfiltered latest version per (pkg, series) from runtime-v2/config/packages.conf."""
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
        ser = series_of(pkg, ver)
        cur = latest.setdefault(pkg, {}).get(ser)
        if cur is None or version_key(ver) > version_key(cur):
            latest[pkg][ser] = ver
    return latest


def first_valid_url(candidates: list[str]) -> str | None:
    for url in candidates:
        if url and head_exists(url):
            return url
    return None


def resolve_upstream_source_url(pkg: str, ver: str) -> str | None:
    mm = ".".join(ver.split(".")[:2])
    cands: list[str] = []
    if pkg == "caddy":
        cands = [f"https://github.com/caddyserver/caddy/archive/refs/tags/v{ver}.tar.gz"]
    elif pkg == "nginx":
        cands = [f"https://nginx.org/download/nginx-{ver}.tar.gz"]
    elif pkg == "apache":
        cands = [
            f"https://archive.apache.org/dist/httpd/httpd-{ver}.tar.bz2",
            f"https://archive.apache.org/dist/httpd/httpd-{ver}.tar.gz",
        ]
    elif pkg == "redis":
        cands = [f"https://github.com/redis/redis/archive/refs/tags/{ver}.tar.gz"]
    elif pkg == "memcached":
        cands = [f"https://www.memcached.org/files/memcached-{ver}.tar.gz"]
    elif pkg == "git":
        cands = [f"https://www.kernel.org/pub/software/scm/git/git-{ver}.tar.xz"]
    elif pkg == "python":
        cands = [f"https://www.python.org/ftp/python/{ver}/Python-{ver}.tar.xz"]
    elif pkg == "ruby":
        cands = [f"https://cache.ruby-lang.org/pub/ruby/{mm}/ruby-{ver}.tar.xz"]
    elif pkg == "postgresql":
        cands = [f"https://ftp.postgresql.org/pub/source/v{ver}/postgresql-{ver}.tar.bz2"]
    elif pkg == "php":
        cands = [
            f"https://www.php.net/distributions/php-{ver}.tar.xz",
            f"https://www.php.net/distributions/php-{ver}.tar.gz",
            f"https://github.com/php/php-src/archive/refs/tags/php-{ver}.tar.gz",
        ]
    elif pkg == "mariadb":
        cands = [f"https://archive.mariadb.org/mariadb-{ver}/source/mariadb-{ver}.tar.gz"]
    elif pkg == "mysql":
        cands = [
            f"https://cdn.mysql.com/Downloads/MySQL-{mm}/mysql-{ver}.tar.gz",
            f"https://cdn.mysql.com/Downloads/MySQL-{mm}/mysql-boost-{ver}.tar.gz",
        ]
    elif pkg == "mono":
        cands = [
            f"https://download.mono-project.com/sources/mono/mono-{ver}.tar.xz",
            f"https://dl.winehq.org/mono/sources/mono/mono-{ver}.tar.xz",
        ]
    elif pkg == "cloudflared":
        cands = [f"https://github.com/cloudflare/cloudflared/archive/refs/tags/{ver}.tar.gz"]
    elif pkg == "minio":
        tag = ver if ver.startswith("RELEASE.") else f"RELEASE.{ver}"
        cands = [f"https://github.com/minio/minio/archive/refs/tags/{tag}.tar.gz"]
    elif pkg == "meilisearch":
        cands = [f"https://github.com/meilisearch/meilisearch/archive/refs/tags/v{ver}.tar.gz"]
    return first_valid_url(cands)


def gh_release_asset_url(repo: str, tag: str | None, pattern: str) -> str | None:
    try:
        if tag:
            rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
            rels = [rel]
        else:
            rels = fetch_json(f"https://api.github.com/repos/{repo}/releases?per_page=8")
        rx = re.compile(pattern)
        for r in rels:
            for a in r.get("assets") or []:
                name = a.get("name", "")
                if rx.search(name):
                    return a.get("browser_download_url")
    except Exception:
        return None
    return None


def resolve_win_arm64_prebuilt_url(pkg: str, ver: str) -> str | None:
    major = ver.split(".")[0]
    mm = ".".join(ver.split(".")[:2])
    if pkg == "node":
        return first_valid_url([f"https://nodejs.org/dist/v{ver}/node-v{ver}-win-arm64.zip"])
    if pkg == "go":
        return first_valid_url([f"https://go.dev/dl/go{ver}.windows-arm64.zip"])
    if pkg == "bun":
        return first_valid_url([f"https://github.com/oven-sh/bun/releases/download/bun-v{ver}/bun-windows-aarch64.zip"])
    if pkg == "deno":
        return first_valid_url([f"https://github.com/denoland/deno/releases/download/v{ver}/deno-aarch64-pc-windows-msvc.zip"])
    if pkg == "rust":
        return first_valid_url([f"https://static.rust-lang.org/dist/rust-{ver}-aarch64-pc-windows-msvc.tar.xz"])
    if pkg == "dotnetsdk":
        try:
            meta = fetch_json(f"https://builds.dotnet.microsoft.com/dotnet/release-metadata/{mm}/releases.json")
            for rel in meta.get("releases") or []:
                sdks = [rel.get("sdk")] + (rel.get("sdks") or [])
                for sdk in sdks:
                    if sdk and sdk.get("version") == ver:
                        for f in sdk.get("files") or []:
                            if f.get("rid") == "win-arm64" and str(f.get("url", "")).endswith(".zip"):
                                return f["url"]
        except Exception:
            return None
        return None
    if pkg == "openjdk":
        try:
            qs = urllib.parse.urlencode({
                "java_version": ver,
                "os": "windows",
                "arch": "arm",
                "hw_bitness": "64",
                "archive_type": "zip",
                "java_package_type": "jdk",
                "release_status": "ga",
                "availability_types": "CA",
                "latest": "true",
            })
            rows = fetch_json(f"https://api.azul.com/metadata/v1/zulu/packages/?{qs}")
            if isinstance(rows, list) and rows:
                return rows[0].get("download_url")
        except Exception:
            return None
        return None
    if pkg == "python":
        return gh_release_asset_url(
            "astral-sh/python-build-standalone",
            None,
            rf"^cpython-{re.escape(ver)}\+\d+-aarch64-pc-windows-msvc-install_only\.tar\.gz$",
        )
    if pkg == "ruby":
        return first_valid_url([
            f"https://github.com/oneclick/rubyinstaller2/releases/download/RubyInstaller-{ver}-1/rubyinstaller-{ver}-1-arm.7z",
            f"https://github.com/oneclick/rubyinstaller2/releases/download/RubyInstaller-{ver}-2/rubyinstaller-{ver}-2-arm.7z",
            f"https://github.com/oneclick/rubyinstaller2/releases/download/RubyInstaller-{ver}-1/rubyinstaller-{ver}-1-arm64.7z",
            f"https://github.com/oneclick/rubyinstaller2/releases/download/RubyInstaller-{ver}-2/rubyinstaller-{ver}-2-arm64.7z",
        ])
    if pkg == "git":
        return gh_release_asset_url(
            "git-for-windows/git",
            f"v{ver}.windows.1",
            r"MinGit-.*-arm64\.zip$",
        )
    if pkg == "composer":
        return first_valid_url([f"https://getcomposer.org/download/{ver}/composer.phar"])
    if pkg == "maven":
        return first_valid_url([f"https://archive.apache.org/dist/maven/maven-{major}/{ver}/binaries/apache-maven-{ver}-bin.zip"])
    if pkg == "adminer":
        return first_valid_url([
            f"https://github.com/vrana/adminer/releases/download/v{ver}/adminer-{ver}-mysql-en.php",
            f"https://github.com/vrana/adminer/releases/download/v{ver}/adminer-{ver}.php",
        ])
    if pkg == "phpmyadmin":
        return first_valid_url([f"https://files.phpmyadmin.net/phpMyAdmin/{ver}/phpMyAdmin-{ver}-all-languages.zip"])
    if pkg == "ollama":
        return first_valid_url([f"https://github.com/ollama/ollama/releases/download/v{ver}/ollama-windows-arm64.zip"])
    if pkg == "frp":
        return first_valid_url([f"https://github.com/fatedier/frp/releases/download/v{ver}/frp_{ver}_windows_arm64.zip"])
    if pkg == "mailpit":
        return first_valid_url([f"https://github.com/axllent/mailpit/releases/download/v{ver}/mailpit-windows-arm64.zip"])
    if pkg == "redis":
        return gh_release_asset_url("redis-windows/redis-windows", ver, r"Redis-.*-Windows-x64-msys2\.zip$")
    if pkg == "apache":
        return gh_release_asset_url("ServBay/Apache-Windows-Portable", f"apache-{ver}-win-arm64", r"\.(zip|7z)$")
    if pkg == "memcached":
        return gh_release_asset_url("ServBay/Memcached-Windows-Portable", f"memcached-{ver}-win-arm64", r"\.(zip|7z)$")
    if pkg == "openssl":
        return gh_release_asset_url("ServBay/OpenSSL-Windows-Portable", f"openssl-{ver}-win-arm64", r"\.(zip|7z)$")
    return None


def resolve_win_arm64_openssl_zip() -> tuple[str, str]:
    """Find latest ServBay/OpenSSL-Windows-Portable ARM64 zip for native MSVC builds."""
    url = gh_release_asset_url("ServBay/OpenSSL-Windows-Portable", None, r"openssl-3\.5\..*arm64.*\.zip$")
    if not url:
        return "", ""
    return url, url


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
        print(f"[DRY-RUN] dispatch {label}", flush=True)
        return
    cmd = ["gh", "workflow", "run", workflow, "-R", repo, "--ref", ref]
    for k, v in fields.items():
        cmd.extend(["-f", f"{k}={v}"])
    env = None
    if repo != BUILDER_REPO:
        upstream_tok = os.environ.get("UPSTREAM_GH_TOKEN") or os.environ.get("GH_TOKEN")
        if upstream_tok:
            env = dict(os.environ)
            env["GH_TOKEN"] = upstream_tok
    print(f"[DISPATCH] {label}", flush=True)
    subprocess.run(cmd, check=True, env=env)


def win_php_toolset(series: str, arch: str) -> str:
    major_minor = tuple(int(p) for p in series.split(".")[:2])
    if major_minor >= (8, 6):
        return "vs18"
    if arch == "arm64" or major_minor >= (8, 4):
        return "vs17"
    return "vs16"


def fetch_win_php_extensions(api_arch: str) -> list[dict]:
    url = (
        f"{EXTENSION_API}?runtime_version=v2&os=windows&arch={urllib.parse.quote(api_arch)}"
        "&type=php-ext"
    )
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    return data.get("data", {}).get("extensions", [])


def next_win_php_module_revision(api_arch: str, series: str, ext_rows: list[dict]) -> int:
    max_rev = -1
    for row in ext_rows:
        host_ser = str(row.get("hostVersion") or row.get("majorVersion") or "")
        if host_ser == series:
            try:
                rev = int(row.get("buildRevision", 0))
            except (TypeError, ValueError):
                rev = 0
            if rev > max_rev:
                max_rev = rev
    min_rev = 1 if api_arch == "x86_64" else 0
    return max(max_rev + 1, min_rev)


def _gh_api_json(endpoint: str, *, use_upstream_token: bool = False) -> dict:
    env = None
    if use_upstream_token:
        tok = os.environ.get("UPSTREAM_GH_TOKEN") or os.environ.get("GH_TOKEN")
        if tok:
            env = dict(os.environ)
            env["GH_TOKEN"] = tok
    out = subprocess.check_output(["gh", "api", endpoint], text=True, env=env)
    return json.loads(out)


def find_php_portable_run(version: str, arch: str, cache: dict) -> dict | None:
    if "runs" not in cache:
        data = _gh_api_json(
            f"repos/{PHP_PORTABLE_REPO}/actions/workflows/build.yml/runs?per_page=50",
            use_upstream_token=True,
        )
        cache["runs"] = data.get("workflow_runs", [])
        cache["artifacts"] = {}
    core_name = f"php-build-artifacts-{arch}-nts"
    ext_suffix = f"-{version}-{arch}-nts"
    for run in cache["runs"]:
        if (
            run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or run.get("event") != "workflow_dispatch"
        ):
            continue
        rid = run["id"]
        if rid not in cache["artifacts"]:
            adata = _gh_api_json(
                f"repos/{PHP_PORTABLE_REPO}/actions/runs/{rid}/artifacts?per_page=100",
                use_upstream_token=True,
            )
            cache["artifacts"][rid] = adata.get("artifacts", [])
        arts = cache["artifacts"][rid]
        has_core = False
        has_ext = False
        for art in arts:
            if art.get("expired") is not False or art.get("size_in_bytes", 0) <= 0:
                continue
            wr = art.get("workflow_run") or {}
            if wr.get("id") != rid or wr.get("head_sha") != run.get("head_sha"):
                continue
            name = art.get("name", "")
            if name == core_name:
                has_core = True
            elif name.startswith("extension-") and name.endswith(ext_suffix):
                has_ext = True
        if has_core and has_ext:
            return {
                "id": rid,
                "run_attempt": int(run.get("run_attempt", 1)),
                "head_sha": str(run["head_sha"]),
            }
    return None


def dispatch_php_portable_build(version: str, arch: str, dry_run: bool) -> None:
    if re.search(r"(alpha|beta|rc)\d*$", version, re.IGNORECASE):
        fields = {
            "version_type": "testing",
            "testing_tag": f"php-{version}",
            "arch": arch,
            "thread_safe": "nts",
            "build_extensions": "true",
            "create_release": "true",
        }
    else:
        fields = {
            "version_type": "stable",
            "stable_version": version,
            "arch": arch,
            "thread_safe": "nts",
            "build_extensions": "true",
            "create_release": "true",
        }
    gh_dispatch(PHP_PORTABLE_REPO, "build.yml", fields, dry_run)


def is_live_at_least(catalog: dict[tuple[str, str], dict], pkg: str, ser: str, ver: str) -> bool:
    row = catalog.get((pkg, ser))
    if not row:
        return False
    return version_key(row["latestVersion"]) >= version_key(ver)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scope", choices=("all", "linux", "windows-x64", "windows-arm64"), default="all")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-dispatches", type=int, default=30)
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    desired = parse_packages_conf(repo_root / "runtime-v2/config/packages.conf")
    desired_all = parse_all_packages_conf(repo_root / "runtime-v2/config/packages.conf")
    modules_cfg = json.loads((repo_root / "runtime-v2/config/modules.json").read_text(encoding="utf-8"))

    dispatched = 0
    errors = 0

    def can_dispatch(track_used: int, track_cap: int) -> bool:
        return dispatched < args.max_dispatches and track_used < track_cap

    # Fair per-track soft cap when running scope=all so one track cannot starve others
    if args.scope == "all":
        per_track_cap = max(6, args.max_dispatches // 3)
    else:
        per_track_cap = args.max_dispatches

    # =========================================================================
    # 1. Linux v2 Dual-Arch (x86_64 + arm64) Core Packages + Modules
    # =========================================================================
    if args.scope in ("all", "linux"):
        track_used = 0
        print("=== Checking Linux v2 Dual-Arch Core Packages ===", flush=True)
        lin_x64 = fetch_package_catalog("linux", "x86_64", "v2")
        lin_arm = fetch_package_catalog("linux", "arm64", "v2")

        for pkg in sorted(LINUX_CORE_PACKAGES):
            for ser, ver in sorted(desired.get(pkg, {}).items()):
                if is_live_at_least(lin_x64, pkg, ser, ver) and is_live_at_least(lin_arm, pkg, ser, ver):
                    continue
                if not can_dispatch(track_used, per_track_cap):
                    print(f"[LIMIT] deferring linux core {pkg} {ver}", flush=True)
                    continue
                try:
                    if pkg in LINUX_SOURCE_PACKAGES:
                        surl = resolve_upstream_source_url(pkg, ver)
                        if not surl:
                            print(f"[SKIP-NO-SOURCE] linux source {pkg} {ver}", flush=True)
                            continue
                        ssha = "<source-sha256>" if args.dry_run else sha256_url(surl)
                        gh_dispatch(BUILDER_REPO, "build-linux-v2.yml", {
                            "package": pkg,
                            "version": ver,
                            "mode": "source",
                            "source_url": surl,
                            "source_sha256": ssha,
                            "build_revision": "0",
                            "auto_publish": "true",
                        }, args.dry_run)
                    else:
                        gh_dispatch(BUILDER_REPO, "build-linux-v2.yml", {
                            "package": pkg,
                            "version": ver,
                            "mode": "prebuilt",
                            "build_revision": "0",
                            "auto_publish": "true",
                        }, args.dry_run)
                    dispatched += 1
                    track_used += 1
                except Exception as exc:
                    print(f"[WARN] linux core {pkg} {ver} dispatch error: {exc}", flush=True)
                    errors += 1

        print("=== Checking Linux v2 Dual-Arch Modules ===", flush=True)
        recipe_to_mod = {"phpredis": "redis", "pgvector": "vector"}
        for host_type, ext_group in (("postgresql", "pgsql-ext"), ("php", "php-ext")):
            active_host_series = ACTIVE_SERIES.get(host_type, set())
            for ser, mods in sorted(modules_cfg.get("hosts", {}).get(host_type, {}).items()):
                if active_host_series and ser not in active_host_series:
                    continue
                hrow_x = lin_x64.get((host_type, ser))
                hrow_a = lin_arm.get((host_type, ser))
                if not (hrow_x and hrow_a):
                    continue
                hver = str(hrow_x["latestVersion"])
                if hver != str(hrow_a["latestVersion"]):
                    continue
                ux = hrow_x["downloadUrl"]
                ua = hrow_a["downloadUrl"]
                live_ext_x = fetch_extension_catalog("linux", "x86_64", ext_group, ser)
                live_ext_a = fetch_extension_catalog("linux", "arm64", ext_group, ser)
                host_shas_cache: tuple[str, str] | None = None
                for rname, mver in sorted(mods.items()):
                    if rname == "psr":
                        continue
                    mname = recipe_to_mod.get(rname, rname)
                    ex_x = live_ext_x.get(mname)
                    ex_a = live_ext_a.get(mname)
                    if (ex_x and version_key(ex_x["version"]) >= version_key(mver)
                            and ex_a and version_key(ex_a["version"]) >= version_key(mver)):
                        continue
                    if not can_dispatch(track_used, per_track_cap):
                        print(f"[LIMIT] deferring linux mod {host_type} {ser} {mname} {mver}", flush=True)
                        continue
                    try:
                        murl = mod_source_url(mname, mver, modules_cfg)
                        if not murl or not head_exists(murl):
                            print(f"[SKIP-NO-SOURCE] linux mod {host_type} {ser} {mname} {mver}", flush=True)
                            continue
                        if not args.dry_run:
                            if host_shas_cache is None:
                                sx = hrow_x.get("hash") or sha256_url(ux)
                                sa = hrow_a.get("hash") or sha256_url(ua)
                                host_shas_cache = (sx, sa)
                            msha = sha256_url(murl)
                        else:
                            host_shas_cache = ("<sha-x86_64>", "<sha-arm64>")
                            msha = "<mod-sha>"
                        gh_dispatch(BUILDER_REPO, "build-linux-v2-modules.yml", {
                            "host_type": host_type,
                            "host_series": ser,
                            "host_version": hver,
                            "host_package_url_x86_64": ux,
                            "host_package_sha256_x86_64": host_shas_cache[0],
                            "host_package_url_arm64": ua,
                            "host_package_sha256_arm64": host_shas_cache[1],
                            "module_name": mname,
                            "module_version": mver,
                            "module_source_url": murl,
                            "module_source_sha256": msha,
                            "build_revision": "0",
                            "auto_publish": "true",
                        }, args.dry_run)
                        dispatched += 1
                        track_used += 1
                    except Exception as exc:
                        print(f"[WARN] linux mod {host_type} {ser} {mname} {mver} error: {exc}", flush=True)
                        errors += 1

    # =========================================================================
    # 2. Windows x64 v2 (Ordinary v1->v2 incremental + Caddy + PostgreSQL + pgvector)
    # =========================================================================
    win_v2_x64: dict[tuple[str, str], dict] = {}
    win_v2_arm: dict[tuple[str, str], dict] = {}
    if args.scope in ("all", "windows-x64", "windows-arm64"):
        win_v2_x64 = fetch_package_catalog("windows", "x86_64", "v2")
        win_v2_arm = fetch_package_catalog("windows", "arm64", "v2")

    caddy_dispatched = False
    php_portable_cache: dict = {}
    if args.scope in ("all", "windows-x64"):
        track_used = 0
        print("=== Checking Windows x64 v2 Ordinary Packages (v1 -> v2 incremental) ===", flush=True)
        win_v1_x64 = fetch_package_catalog("windows", "x64", "v1", raw_major=True)
        win_v2_x64_raw = fetch_package_catalog("windows", "x86_64", "v2", raw_major=True)
        # Align major mapping with runtime-windows/ci/select_v2_update.py (e.g. cloudflared -> "0")
        import importlib.util as _ilu
        _pm_spec = _ilu.spec_from_file_location("servbay_package_meta", Path(__file__).resolve().parents[2] / "runtime/ci/package_meta.py")
        _pm_mod = _ilu.module_from_spec(_pm_spec)
        _pm_spec.loader.exec_module(_pm_mod)
        for (pkg, raw_ser), row1 in sorted(win_v1_x64.items()):
            if pkg not in WIN_X64_INCREMENTAL_SUPPORTED:
                continue
            v1_ver = str(row1["latestVersion"])
            try:
                ser = str(_pm_mod.package_metadata(pkg, v1_ver)["major"])
            except Exception:
                ser = str(raw_ser)
            row2 = win_v2_x64_raw.get((pkg, ser)) or win_v2_x64_raw.get((pkg, raw_ser))
            if row2 and version_key(row2["latestVersion"]) >= version_key(v1_ver):
                continue
            # Only auto-upgrade series that already exist in v2 (or single-series packages)
            if not row2 and pkg in ("go", "mariadb", "mongodb", "mysql", "node", "openjdk", "python", "ruby"):
                continue
            # select_v2_update.py allows 3-part -> 4-part OpenJDK patch releases (e.g. 11.0.33 -> 11.0.33.1)
            # while still rejecting ambiguous/5-part tuple divergences (e.g. 17.0.21.0.3)
            if pkg == "openjdk" and row2:
                v1_len = len(v1_ver.split("."))
                v2_len = len(str(row2["latestVersion"]).split("."))
                if v1_len != v2_len and not (v2_len == 3 and v1_len == 4):
                    print(f"[SKIP-JDK-TUPLE] win-x64 openjdk {ser}: v1={v1_ver} vs v2={row2['latestVersion']}", flush=True)
                    continue
            if not can_dispatch(track_used, per_track_cap):
                print(f"[LIMIT] deferring win-x64 incremental {pkg} [{ser}] {v1_ver}", flush=True)
                continue
            try:
                major_arg = str(ser)
                fields = {
                    "pkg": pkg,
                    "minimum_os": "10.0",
                    "build_revision": "0",
                    "continue_build": "true",
                    "upload_dry_run": "false",
                }
                if major_arg and major_arg != "0":
                    fields["major"] = major_arg
                gh_dispatch(BUILDER_REPO, "build-windows-v2-incremental.yml", fields, args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-x64 incremental {pkg} {ser} error: {exc}", flush=True)
                errors += 1

        # Windows Caddy (x64 + arm64 dual build)
        caddy_ver = desired.get("caddy", {}).get("latest")
        if caddy_ver and (not is_live_at_least(win_v2_x64, "caddy", "latest", caddy_ver)
                          or not is_live_at_least(win_v2_arm, "caddy", "latest", caddy_ver)):
            if can_dispatch(track_used, per_track_cap):
                try:
                    gh_dispatch(BUILDER_REPO, "build-windows-v2-caddy.yml", {
                        "version": caddy_ver,
                        "arch": "all",
                        "build_revision": "0",
                        "auto_publish": "true",
                    }, args.dry_run)
                    caddy_dispatched = True
                    dispatched += 1
                    track_used += 1
                except Exception as exc:
                    print(f"[WARN] win caddy {caddy_ver} error: {exc}", flush=True)
                    errors += 1

        # Windows x64 PHP (ServBay/PHP-Windows-Portable -> build-windows-v2-php.yml)
        print("=== Checking Windows x64 v2 PHP ===", flush=True)
        win_x64_php_exts: list[dict] | None = None
        for ser in WIN_PHP_ACTIVE_SERIES:
            ver = desired.get("php", {}).get(ser)
            if not ver or is_live_at_least(win_v2_x64, "php", ser, ver):
                continue
            if not can_dispatch(track_used, per_track_cap):
                print(f"[LIMIT] deferring win-x64 php {ver}", flush=True)
                continue
            try:
                upstream_run = find_php_portable_run(ver, "x64", php_portable_cache)
                if upstream_run:
                    if win_x64_php_exts is None:
                        win_x64_php_exts = fetch_win_php_extensions("x86_64")
                    mod_rev = next_win_php_module_revision("x86_64", ser, win_x64_php_exts)
                    gh_dispatch(BUILDER_REPO, "build-windows-v2-php.yml", {
                        "core_revision": "0",
                        "module_revision": str(mod_rev),
                        "arch": "x64",
                        "version": ver,
                        "source_run_id": str(upstream_run["id"]),
                        "source_attempt": str(upstream_run["run_attempt"]),
                        "producer_ref": upstream_run["head_sha"],
                        "collector_ref": PHP_PORTABLE_COLLECTOR_REF,
                        "toolset": win_php_toolset(ser, "x64"),
                        "auto_publish": "true",
                    }, args.dry_run)
                else:
                    dispatch_php_portable_build(ver, "x64", args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-x64 php {ver} error: {exc}", flush=True)
                errors += 1

        # Windows x64 PostgreSQL (EDB binaries)
        print("=== Checking Windows x64 v2 PostgreSQL ===", flush=True)
        for ser in sorted(WIN_X64_PG_SERIES):
            ver = desired_all.get("postgresql", {}).get(ser)
            if not ver or is_live_at_least(win_v2_x64, "postgresql", ser, ver):
                continue
            if not can_dispatch(track_used, per_track_cap):
                print(f"[LIMIT] deferring win-x64 postgresql {ver}", flush=True)
                continue
            edb_rev = None
            for rev in range(1, 6):
                if head_exists(f"https://get.enterprisedb.com/postgresql/postgresql-{ver}-{rev}-windows-x64-binaries.zip"):
                    edb_rev = rev
                    break
            if edb_rev is None:
                print(f"[SKIP-NO-EDB] win-x64 postgresql {ver}", flush=True)
                continue
            try:
                gh_dispatch(BUILDER_REPO, "build-windows-v2-postgresql.yml", {
                    "packages_json": json.dumps([{"version": ver, "edb_revision": edb_rev}]),
                    "build_revision": "0",
                    "arch": "x64",
                    "auto_publish": "true",
                }, args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-x64 postgresql {ver} error: {exc}", flush=True)
                errors += 1

        # Windows x64 pgvector
        print("=== Checking Windows x64 v2 pgvector ===", flush=True)
        pg_mods = modules_cfg.get("hosts", {}).get("postgresql", {})
        for ser in sorted(WIN_X64_PG_SERIES):
            pg_row = win_v2_x64.get(("postgresql", ser))
            vver = pg_mods.get(ser, {}).get("pgvector")
            if not (pg_row and vver):
                continue
            live_ext = fetch_extension_catalog("windows", "x86_64", "pgsql-ext", ser)
            cur_vec = live_ext.get("vector")
            if cur_vec and version_key(cur_vec["version"]) >= version_key(vver):
                continue
            if not can_dispatch(track_used, per_track_cap):
                continue
            try:
                vurl = f"https://github.com/pgvector/pgvector/archive/refs/tags/v{vver}.tar.gz"
                vsha = "<pgvector-sha>" if args.dry_run else sha256_url(vurl)
                pg_url = pg_row["downloadUrl"]
                pg_sha = pg_row.get("hash") or ("<pg-sha>" if args.dry_run else sha256_url(pg_url))
                gh_dispatch(BUILDER_REPO, "build-windows-pgvector.yml", {
                    "arch": "x64",
                    "pgvector_version": vver,
                    "pgvector_sha256": vsha,
                    "postgresql_version": str(pg_row["latestVersion"]),
                    "postgresql_major": ser,
                    "postgresql_core_url": pg_url,
                    "postgresql_core_sha256": pg_sha,
                    "build_revision": "0",
                    "auto_publish": "true",
                }, args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-x64 pgvector PG{ser} error: {exc}", flush=True)
                errors += 1

    # =========================================================================
    # 3. Windows ARM64 v2 Core Packages (Native + Prebuilt) + Caddy + pgvector
    # =========================================================================
    if args.scope in ("all", "windows-arm64"):
        track_used = 0
        print("=== Checking Windows ARM64 v2 Core Packages ===", flush=True)
        openssl_cache: tuple[str, str] | None = None

        # Caddy (if not already dispatched in windows-x64 with arch=all)
        caddy_ver = desired.get("caddy", {}).get("latest")
        if caddy_ver and not caddy_dispatched and not is_live_at_least(win_v2_arm, "caddy", "latest", caddy_ver):
            if can_dispatch(track_used, per_track_cap):
                try:
                    gh_dispatch(BUILDER_REPO, "build-windows-v2-caddy.yml", {
                        "version": caddy_ver,
                        "arch": "arm64",
                        "build_revision": "0",
                        "auto_publish": "true",
                    }, args.dry_run)
                    dispatched += 1
                    track_used += 1
                except Exception as exc:
                    print(f"[WARN] win-arm64 caddy {caddy_ver} error: {exc}", flush=True)
                    errors += 1

        for pkg in sorted(WIN_ARM64_NATIVE | WIN_ARM64_PREBUILT):
            for ser, ver in sorted(desired.get(pkg, {}).items()):
                if is_live_at_least(win_v2_arm, pkg, ser, ver):
                    continue
                if not can_dispatch(track_used, per_track_cap):
                    print(f"[LIMIT] deferring win-arm64 core {pkg} {ver}", flush=True)
                    continue
                try:
                    if pkg in WIN_ARM64_NATIVE:
                        surl = resolve_upstream_source_url(pkg, ver)
                        if not surl:
                            print(f"[SKIP-NO-SOURCE] win-arm64 native {pkg} {ver}", flush=True)
                            continue
                        ssha = "<source-sha256>" if args.dry_run else sha256_url(surl)
                        fields = {
                            "package": pkg,
                            "version": ver,
                            "source_url": surl,
                            "source_sha256": ssha,
                            "build_revision": "0",
                            "auto_publish": "true",
                        }
                        if pkg in ("nginx", "mariadb", "mysql", "postgresql"):
                            if openssl_cache is None:
                                ourl, _ = resolve_win_arm64_openssl_zip()
                                osha = "<openssl-sha>" if (args.dry_run or not ourl) else sha256_url(ourl)
                                openssl_cache = (ourl, osha)
                            if openssl_cache[0]:
                                fields["openssl_url"] = openssl_cache[0]
                                fields["openssl_sha256"] = openssl_cache[1]
                        gh_dispatch(BUILDER_REPO, "build-windows-arm64-native.yml", fields, args.dry_run)
                    else:
                        surl = resolve_win_arm64_prebuilt_url(pkg, ver)
                        if not surl:
                            print(f"[SKIP-NO-ASSET] win-arm64 prebuilt {pkg} {ver}", flush=True)
                            continue
                        ssha = "<asset-sha256>" if args.dry_run else sha256_url(surl)
                        gh_dispatch(BUILDER_REPO, "build-windows-arm64-v2-package.yml", {
                            "pkg": pkg,
                            "version": ver,
                            "source_url": surl,
                            "source_sha256": ssha,
                            "minimum_os": "11.0",
                            "build_revision": "0",
                            "auto_publish": "true",
                        }, args.dry_run)
                    dispatched += 1
                    track_used += 1
                except Exception as exc:
                    print(f"[WARN] win-arm64 {pkg} {ver} error: {exc}", flush=True)
                    errors += 1

        print("=== Checking Windows ARM64 v2 PHP ===", flush=True)
        win_arm_php_exts: list[dict] | None = None
        for ser in WIN_PHP_ACTIVE_SERIES:
            ver = desired.get("php", {}).get(ser)
            if not ver or is_live_at_least(win_v2_arm, "php", ser, ver):
                continue
            if not can_dispatch(track_used, per_track_cap):
                print(f"[LIMIT] deferring win-arm64 php {ver}", flush=True)
                continue
            try:
                upstream_run = find_php_portable_run(ver, "arm64", php_portable_cache)
                if upstream_run:
                    if win_arm_php_exts is None:
                        win_arm_php_exts = fetch_win_php_extensions("arm64")
                    mod_rev = next_win_php_module_revision("arm64", ser, win_arm_php_exts)
                    gh_dispatch(BUILDER_REPO, "build-windows-v2-php.yml", {
                        "core_revision": "0",
                        "module_revision": str(mod_rev),
                        "arch": "arm64",
                        "version": ver,
                        "source_run_id": str(upstream_run["id"]),
                        "source_attempt": str(upstream_run["run_attempt"]),
                        "producer_ref": upstream_run["head_sha"],
                        "collector_ref": PHP_PORTABLE_COLLECTOR_REF,
                        "toolset": win_php_toolset(ser, "arm64"),
                        "auto_publish": "true",
                    }, args.dry_run)
                else:
                    dispatch_php_portable_build(ver, "arm64", args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-arm64 php {ver} error: {exc}", flush=True)
                errors += 1

        print("=== Checking Windows ARM64 v2 pgvector ===", flush=True)
        pg_mods = modules_cfg.get("hosts", {}).get("postgresql", {})
        for ser in sorted(ACTIVE_SERIES["postgresql"]):
            pg_row = win_v2_arm.get(("postgresql", ser))
            vver = pg_mods.get(ser, {}).get("pgvector")
            if not (pg_row and vver):
                continue
            live_ext = fetch_extension_catalog("windows", "arm64", "pgsql-ext", ser)
            cur_vec = live_ext.get("vector")
            if cur_vec and version_key(cur_vec["version"]) >= version_key(vver):
                continue
            if not can_dispatch(track_used, per_track_cap):
                continue
            try:
                vurl = f"https://github.com/pgvector/pgvector/archive/refs/tags/v{vver}.tar.gz"
                vsha = "<pgvector-sha>" if args.dry_run else sha256_url(vurl)
                pg_url = pg_row["downloadUrl"]
                pg_sha = pg_row.get("hash") or ("<pg-sha>" if args.dry_run else sha256_url(pg_url))
                gh_dispatch(BUILDER_REPO, "build-windows-pgvector.yml", {
                    "arch": "arm64",
                    "pgvector_version": vver,
                    "pgvector_sha256": vsha,
                    "postgresql_version": str(pg_row["latestVersion"]),
                    "postgresql_major": ser,
                    "postgresql_core_url": pg_url,
                    "postgresql_core_sha256": pg_sha,
                    "build_revision": "0",
                    "auto_publish": "true",
                }, args.dry_run)
                dispatched += 1
                track_used += 1
            except Exception as exc:
                print(f"[WARN] win-arm64 pgvector PG{ser} error: {exc}", flush=True)
                errors += 1

    print(f"Done. Total dispatched: {dispatched}, warnings: {errors} (dry_run={args.dry_run})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
