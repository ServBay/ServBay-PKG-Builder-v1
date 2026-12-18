#!/usr/bin/env python3
"""Pack a native Windows ARM64 PHP 5.x install tree into a schema-2 v2 core bundle."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]
REQUIRED_BINARIES = ("php.exe", "php-cgi.exe", "php5.dll")


def _load(name, relative):
    spec = importlib.util.spec_from_file_location("php5_arm64_" + name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_meta = _load("package_meta", "runtime/ci/package_meta.py")
package_layout = _load("package_layout", "runtime/ci/package_layout.py")
windows_archive = _load("windows_archive", "runtime/ci/windows_archive.py")
core_manifest = _load("core_manifest", "runtime-v2/ci/core_manifest.py")
php_source = _load("php_source", "runtime-v2/ci/php_source.py")


def _sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_php5_abi(php_exe):
    env = dict(os.environ)
    env["PATH"] = str(php_exe.parent) + os.pathsep + env.get("PATH", "")
    res = subprocess.run([str(php_exe), "-n", "-i"], capture_output=True, text=True, check=True, env=env)
    info = res.stdout

    def one(label):
        vals = [line.split("=>", 1)[1].strip() for line in info.splitlines() if line.startswith(label + " =>")]
        if not vals:
            raise ValueError(f"Missing phpinfo field: {label}")
        return vals[0]

    ext_build = one("PHP Extension Build")
    zend_build = one("Zend Extension Build")
    m_ext = re.match(r"^API(\d+),", ext_build)
    m_zend = re.match(r"^API(\d+),", zend_build)
    if not m_ext or not m_zend:
        raise ValueError(f"Unexpected PHP 5.x build strings: {ext_build!r} / {zend_build!r}")
    return {
        "module_api": int(m_ext.group(1)),
        "zend_extension_api": int(m_zend.group(1)),
        "extension_build": ext_build,
        "zend_extension_build": zend_build,
        "zts": one("Thread Safety").lower() != "disabled",
        "debug": one("Debug Build").lower() != "no",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-dir", type=Path, required=True)
    parser.add_argument("--source-archive", type=Path, required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--producer", type=Path, required=True)
    parser.add_argument("--minimum-os", default="11.0")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seven-zip", required=True)
    args = parser.parse_args()

    install_dir = args.install_dir.resolve()
    source_archive = args.source_archive.resolve()
    output_dir = args.output_dir.resolve()
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    identity = json.loads(args.identity.read_text(encoding="utf-8-sig"))
    producer = json.loads(args.producer.read_text(encoding="utf-8-sig"))
    row = package_meta._state.clean_record(identity)
    if row["os"] != "windows" or row["kind"] != "package" or row["name"] != "php":
        raise ValueError("Expected windows php package identity")

    layout = package_layout.package_layout("php", row["version"], os="windows", arch=row["arch"])
    package_root = layout["package_root"]  # e.g. php/5.6
    series = ".".join(row["version"].split(".")[:2])

    for binary in REQUIRED_BINARIES:
        if not (install_dir / "bin" / binary).is_file():
            raise ValueError(f"Missing required PHP 5.x binary: bin/{binary}")

    abi = _parse_php5_abi(install_dir / "bin" / "php.exe")
    filename = f"php-{row['version']}-windows-{row['arch']}.7z"
    tool = windows_archive._tool(args.seven_zip)

    with tempfile.TemporaryDirectory(prefix="servbay-php5-arm64-", dir=output_dir.parent) as tmp:
        tmp_path = Path(tmp)
        stage = tmp_path / "stage"
        target_root = stage / package_root
        shutil.copytree(install_dir, target_root)

        expected = {}
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                rel = p.relative_to(stage).as_posix()
                expected[rel] = _sha256_file(p)
        windows_archive.validate_paths(list(expected.keys()))
        if layout["entrypoint"]["path"] not in expected:
            raise ValueError(f"Declared entrypoint missing from staged tree: {layout['entrypoint']['path']}")

        canonical = tmp_path / filename
        windows_archive.create_archive(stage, canonical, expected, tool)
        archive_sha = package_meta.sha256(canonical)

        source = {
            "path": str(source_archive),
            "version": php_source.source_version(row["version"]),
            "sha256": package_meta.sha256(source_archive),
            "bytes": source_archive.stat().st_size,
            "url": args.source_url,
        }
        host = {
            "type": "php",
            "series": series,
            "version": row["version"],
            "package_sha256": archive_sha,
            "abi": abi,
        }
        windows_compatibility = {
            "distribution": f"windows-{row['arch']}",
            "toolchain": "msvc-vs17",
            "crt": "vc14-runtime",
        }
        candidate = core_manifest.create_candidate(
            canonical,
            row,
            producer,
            None,
            args.minimum_os,
            source,
            host,
            windows_compatibility=windows_compatibility,
        )
        profile = tmp_path / "modules.json"
        profile.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "os": "windows",
                    "hosts": {"php": {series: {}}},
                    "recipes": {},
                }
            ),
            encoding="utf-8",
        )
        staged_out = tmp_path / "out"
        core_manifest.finalize_core(
            candidate,
            canonical,
            [],
            [],
            producer,
            staged_out,
            config=profile,
            seven_zip=tool,
        )
        os.replace(staged_out, output_dir)

    print(
        json.dumps(
            {
                "archive": str(output_dir / filename),
                "meta": str(output_dir / "meta.json"),
                "sha256": archive_sha,
                "abi": abi,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
