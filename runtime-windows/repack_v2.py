#!/usr/bin/env python3
"""Offline ordinary Windows v1-to-v2 archive mapping; no download or publish."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location("ordinary_windows_" + name,
                                                ROOT / "runtime/ci" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_meta = _load("package_meta")
package_layout = _load("package_layout")
windows_archive = _load("windows_archive")
SUPPORTED = {
    "nginx", "redis", "python", "node", "composer",
    "go", "ruby", "openjdk", "maven", "mysql", "mariadb", "mongodb",
    "apache", "git", "openssl", "phpmyadmin", "mongosh", "mongotools",
    "ai-gateway", "disk-cleaner", "adminer", "dotnetsdk",
    "mailpit", "ollama", "minio", "meilisearch", "memcached", "rust",
    "deno", "bun", "caddy", "cloudflared", "frp",
}
TREE_PRESERVING = {
    "go", "ruby", "openjdk", "maven", "mysql", "mariadb", "mongodb",
    "apache", "git", "openssl", "phpmyadmin", "mongosh", "mongotools",
    "ai-gateway", "disk-cleaner", "memcached", "dotnetsdk",
}
ROOT_BINARY = {
    "mailpit", "ollama", "minio", "meilisearch",
    "deno", "bun", "caddy", "cloudflared", "frp",
}


def _mapping(files, layout, version):
    name, root = layout["name"], layout["package_root"]
    required = {"nginx": {"nginx.exe", "conf/nginx.conf", "conf/mime.types"},
                "redis": {"redis-server.exe", "redis-cli.exe"}, "python": {"python.exe"},
                "node": {"node.exe"},
                "composer": {"composer-2.2" if version.startswith("2.2.") else "composer"},
                "rust": {"rustc/bin/rustc.exe"}}.get(name, set())
    source_required = set(required)
    if name in TREE_PRESERVING:
        source_required = {layout["entrypoint"]["path"].removeprefix(root + "/")}
    elif name in ROOT_BINARY:
        source_required = {Path(layout["entrypoint"]["path"]).name}
    elif name == "adminer":
        source_required = {"adminer.php"}
    if not source_required <= set(files):
        raise ValueError("Missing source entries: " + ", ".join(sorted(source_required - set(files))))
    foreign = {"php.exe", "php-cgi.exe", "php-win.exe", "postgres.exe", "pg_ctl.exe"}
    if any(Path(path).name.casefold() in foreign for path in files):
        raise ValueError("Mixed PHP/PostgreSQL payloads require their dedicated producer")
    mapping, defaults = [], []
    for path in sorted(files):
        default = False
        if name == "nginx":
            default = path.startswith("conf/")
            relative = ("share/defaults/" + path if default else
                        "sbin/" + path if "/" not in path else path)
        elif name == "redis":
            default = "/" not in path and path.casefold().endswith(".conf")
            relative = ("share/defaults/" if default else "bin/") + path
        elif name == "rust":
            if "/" in path:
                component, relative = path.split("/", 1)
                if relative == "manifest.in":
                    relative = "share/doc/rust/components/" + component + "/manifest.in"
            else:
                relative = path
        elif name == "python" or name in TREE_PRESERVING:
            relative = path
        elif name in ROOT_BINARY:
            relative = ("bin/" + path) if "/" not in path else path
        elif name == "adminer":
            relative = "index.php"
        elif name == "composer" and path in required:
            relative = "bin/composer"
        else:
            relative = "bin/" + path
        target = root + "/" + relative
        mapping.append({"source_path": path, "target_path": target})
        if default:
            defaults.append({"archive_path": target,
                             "etc_relative_path": layout["config_root"] + "/" +
                             (path.removeprefix("conf/") if name == "nginx" else path),
                             "kind": "upstream-default", "automatically_enabled": False})
    windows_archive.validate_paths([row["target_path"] for row in mapping])
    if layout["entrypoint"]["path"] not in {row["target_path"] for row in mapping}:
        raise ValueError("Mapped payload does not contain its declared entrypoint")
    return mapping, defaults


SERVBAY_WINDOWS_NPMRC = "prefix=${APPDATA}\\npm\n"
SERVBAY_RUBYGEMS_OS_HOOK_MARKER = "# ServBay default: install gems into user $HOME"
SERVBAY_RUBYGEMS_OS_HOOK = """
# ServBay default: install gems into user $HOME so Ruby package upgrades never wipe user gems.
module Gem
  class << self
    alias_method :servbay_orig_default_dir, :default_dir unless method_defined?(:servbay_orig_default_dir)
    alias_method :servbay_orig_default_path, :default_path unless method_defined?(:servbay_orig_default_path)
    alias_method :servbay_orig_default_bindir, :default_bindir unless method_defined?(:servbay_orig_default_bindir)
    if method_defined?(:default_specifications_dir) && !method_defined?(:servbay_orig_default_specifications_dir)
      alias_method :servbay_orig_default_specifications_dir, :default_specifications_dir
    end

    def default_dir
      u = user_dir
      (u && !u.empty?) ? u : servbay_orig_default_dir
    rescue StandardError
      servbay_orig_default_dir
    end

    def default_bindir
      u = user_dir
      (u && !u.empty?) ? File.join(u, "bin") : servbay_orig_default_bindir
    rescue StandardError
      servbay_orig_default_bindir
    end

    def default_specifications_dir
      File.join(servbay_orig_default_dir, "specifications", "default")
    end

    def default_path
      paths = []
      u = begin
        user_dir
      rescue StandardError
        nil
      end
      paths << u if u && !u.empty?
      paths << servbay_orig_default_dir
      servbay_orig_default_path.each { |p| paths << p if p && !p.empty? }
      paths.uniq
    end
  end
end
"""


def _apply_user_home_package_defaults(pkg_name, package_root, stage, expected, mapping):
    """Inject non-invasive user-home default configs into staged Node.js / Ruby payloads."""
    root_dir = stage / package_root
    if pkg_name == "node":
        # npm builtin config (lowest priority; user ~/.npmrc and NPM_CONFIG_PREFIX win)
        candidates = [
            package_root + "/bin/node_modules/npm/npmrc",
            package_root + "/node_modules/npm/npmrc",
        ]
        target_rel = None
        for rel in candidates:
            npm_dir = (stage / rel).parent
            if npm_dir.is_dir():
                target_rel = rel
                break
        if target_rel is None:
            target_rel = package_root + "/etc/npmrc"
        target_path = stage / target_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        existing = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
        if "prefix=" not in existing:
            content = existing
            if content and not content.endswith("\n"):
                content += "\n"
            content += SERVBAY_WINDOWS_NPMRC
            target_path.write_text(content, encoding="utf-8")
            digest = package_meta.sha256(target_path)
            size = target_path.stat().st_size
            expected[target_rel] = digest
            updated_existing = False
            for rec in mapping:
                if rec.get("target_path") == target_rel:
                    rec["bytes"] = size
                    rec["sha256"] = digest
                    rec["patched"] = "servbay-user-home-default"
                    updated_existing = True
                    break
            if not updated_existing:
                mapping.append({
                    "source_path": None,
                    "target_path": target_rel,
                    "bytes": size,
                    "sha256": digest,
                    "generated": "servbay-user-home-default",
                })
    elif pkg_name == "ruby":
        ruby_lib = root_dir / "lib" / "ruby"
        if not ruby_lib.is_dir():
            return
        for abi_dir in sorted(ruby_lib.iterdir()):
            rubygems_dir = abi_dir / "rubygems"
            if not rubygems_dir.is_dir():
                continue
            hook_path = rubygems_dir / "defaults" / "operating_system.rb"
            hook_path.parent.mkdir(parents=True, exist_ok=True)
            rel = hook_path.relative_to(stage).as_posix()
            existing = hook_path.read_text(encoding="utf-8") if hook_path.is_file() else ""
            if SERVBAY_RUBYGEMS_OS_HOOK_MARKER in existing:
                continue
            # Append to preserve RubyInstaller's own MSYS2/DevKit hooks when present.
            content = existing
            if content and not content.endswith("\n"):
                content += "\n"
            content += SERVBAY_RUBYGEMS_OS_HOOK.lstrip("\n")
            hook_path.write_text(content, encoding="utf-8")
            digest = package_meta.sha256(hook_path)
            size = hook_path.stat().st_size
            expected[rel] = digest
            updated_existing = False
            for rec in mapping:
                if rec.get("target_path") == rel:
                    rec["bytes"] = size
                    rec["sha256"] = digest
                    rec["patched"] = "servbay-user-home-default"
                    updated_existing = True
                    break
            if not updated_existing:
                mapping.append({
                    "source_path": None,
                    "target_path": rel,
                    "bytes": size,
                    "sha256": digest,
                    "generated": "servbay-user-home-default",
                })


def repack(source, identity, producer, minimum_os, output_dir, *, seven_zip=None, compression_level=7):
    """Produce a new verified bundle from an explicitly pinned local v1 archive.

    producer identifies the actual caller's build/run and is validated unchanged
    by package_meta. The sidecar is a build audit, not an installation API.
    All archive operations use a frozen temporary copy; user etc is never used.
    """
    identity_fields = {"runtime_version", "os", "kind", "name", "version", "arch", "build_revision"}
    if not isinstance(identity, dict) or set(identity) != identity_fields:
        raise ValueError("An explicit ordinary package identity is required without extra fields")
    row = package_meta._state.clean_record(identity)
    if row["runtime_version"] != "v2" or row["os"] != "windows" or row["kind"] != "package":
        raise ValueError("Expected an ordinary v2/windows package identity")
    if row["name"] not in SUPPORTED:
        raise ValueError("No ordinary Windows v2 mapping for this package")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", row["version"]):
        raise ValueError(f"Unsafe package version (only [A-Za-z0-9._-] allowed, no '+'): {row['version']!r}")
    layout = package_layout.package_layout(row["name"], row["version"], os=row["os"], arch=row["arch"])
    required_source = {"path", "version", "sha256", "bytes"}
    if (not isinstance(source, dict) or not required_source <= set(source)
            or set(source) - required_source - {"url"}):
        raise ValueError("Source requires exact path/version/sha256/bytes and optional public url")
    if (not isinstance(source["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", source["sha256"])
            or type(source["bytes"]) is not int or source["bytes"] <= 0):
        raise ValueError("Invalid source SHA256/bytes")
    if not isinstance(source["path"], (str, Path)) or not source["path"]:
        raise ValueError("Source path must identify a real local archive")
    original = Path(source["path"]).absolute()
    if not stat.S_ISREG(original.lstat().st_mode):
        raise ValueError("Source must be a regular archive, not a link or directory")
    windows_archive.validate_path(original.name)
    output = Path(output_dir).absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("Output must be a new directory")
    if not output.parent.is_dir():
        raise ValueError("Output parent directory must already exist")
    if original.stat().st_size != source["bytes"] or package_meta.sha256(original) != source["sha256"]:
        raise ValueError("Source SHA256/bytes mismatch")
    tool = windows_archive._tool(seven_zip)
    with tempfile.TemporaryDirectory(prefix="servbay-windows-repack-") as temporary:
        temporary = Path(temporary)
        frozen = temporary / "source.7z"
        shutil.copyfile(original, frozen)
        if frozen.stat().st_size != source["bytes"] or package_meta.sha256(frozen) != source["sha256"]:
            raise ValueError("Source changed while freezing its input bytes")
        frozen_source = {**source, "path": frozen}
        # Validate provenance/minimum OS/version before unpacking any payload.
        package_meta.metadata_fields(row, producer, None, minimum_os, frozen_source)
        extracted = temporary / "extracted"
        inventory = windows_archive.extract_verified_archive(frozen, extracted, tool)
        mapping, defaults = _mapping(inventory, layout, row["version"])
        stage = temporary / "stage"
        stage.mkdir()
        expected = {}
        move_verified = row["name"] in TREE_PRESERVING or row["name"] in {"python", "rust"}
        for record in mapping:
            path = extracted / record["source_path"]
            target = stage / record["target_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            source_bytes = path.stat().st_size
            record.update(bytes=source_bytes, sha256=inventory[record["source_path"]])
            if move_verified:
                os.replace(path, target)
            else:
                shutil.copyfile(path, target)
            if target.stat().st_size != record["bytes"]:
                raise ValueError("Mapped Windows file bytes changed")
            if not move_verified and package_meta.sha256(target) != record["sha256"]:
                raise ValueError("Mapped Windows file SHA256 changed")
            expected[record["target_path"]] = record["sha256"]
        if move_verified and set(windows_archive.staging_files(stage)) != set(expected):
            raise ValueError("Moved staged Windows files differ from the verified inventory")
        _apply_user_home_package_defaults(row["name"], layout["package_root"], stage, expected, mapping)
        for default in defaults:
            default["sha256"] = expected[default["archive_path"]]
        bundle = temporary / "bundle"
        bundle.mkdir()
        filename = f"{row['name']}-{row['version']}-windows-{row['arch']}.7z"
        archive = bundle / filename
        windows_archive.create_archive(stage, archive, expected, tool, compression_level=compression_level)
        if len(expected) >= 20000:
            windows_archive._run([tool, "t", "-t7z", "--", str(archive)])
            records = windows_archive.parse_listing(windows_archive._run([
                tool, "l", "-t7z", "-slt", "-ba", "-sccUTF-8", "--", str(archive)
            ]))
            files = [record["path"] for record in records if not record["directory"]]
            directories = [record["path"] for record in records if record["directory"]]
            windows_archive.validate_paths(files, directories)
            if set(files) != set(expected):
                raise ValueError("Repacked archive file set differs")
        else:
            verified = windows_archive.extract_verified_archive(
                archive, temporary / "verification", tool
            )
            if verified != expected:
                raise ValueError("Repacked archive file set or SHA256 differs")
        meta = package_meta.create_meta(archive, row, producer, None, minimum_os, frozen_source)
        audit = {"source": {"filename": original.name, "bytes": source["bytes"], "sha256": source["sha256"]},
                 "files": mapping, "configuration_defaults": defaults, "native_validation": "pending"}
        if row["name"] == "nginx":
            audit["startup_handoff"] = {"prefix": "package/nginx", "config": "etc/nginx/nginx.conf"}
        for name, data in (("repack-manifest.json", audit), ("meta.json", meta)):
            (bundle / name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        # mkdir is exclusive even if another process creates the output meanwhile.
        # Publish metadata last; failures never leave a successful handoff behind.
        output.mkdir(exist_ok=False)
        for name in (filename, "repack-manifest.json", "meta.json"):
            shutil.copyfile(bundle / name, output / name)
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "identity", "producer"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--minimum-os", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--seven-zip")
    args = parser.parse_args()
    try:
        inputs = {name: json.loads(getattr(args, name).read_text(encoding="utf-8"))
                  for name in ("source", "identity", "producer")}
        result = repack(**inputs, minimum_os=args.minimum_os, output_dir=args.output_dir, seven_zip=args.seven_zip)
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Repack failed: {error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
