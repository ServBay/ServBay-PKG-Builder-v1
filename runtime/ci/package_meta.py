#!/usr/bin/env python3
"""Create the v2 handoff from real package and upstream input bytes."""

import argparse
import hashlib
import importlib.util
import ipaddress
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import struct
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit


_spec = importlib.util.spec_from_file_location("servbay_build_state", Path(__file__).with_name("build_state.py"))
_state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_state)
artifact_name = _state.artifact_name

_php_spec = importlib.util.spec_from_file_location("servbay_php_source", Path(__file__).parents[2] / "runtime-v2/ci/php_source.py")
_php_source = importlib.util.module_from_spec(_php_spec)
_php_spec.loader.exec_module(_php_source)


def package_metadata(name, version):
    """Keep v2 installation series and public labels in one producer-owned mapping."""
    labels = {"php": "PHP", "postgresql": "PostgreSQL", "mariadb": "MariaDB", "mysql": "MySQL",
              "node": "Node.js", "deno": "Deno", "bun": "Bun", "git": "Git", "dnsmasq": "dnsmasq",
              "caddy": "Caddy", "nginx": "NGINX", "apache": "Apache", "redis": "Redis", "openssl": "OpenSSL",
              "memcached": "Memcached", "mailpit": "Mailpit", "mongosh": "Mongo Shell",
              "mongotools": "MongoDB Database Tools", "mongodb": "MongoDB", "ollama": "Ollama",
              "python": "Python", "go": "Go", "openjdk": "OpenJDK", "maven": "Apache Maven",
              "rust": "Rust", "ruby": "Ruby", "dotnetsdk": ".NET SDK", "mono": "Mono",
              "simple-acme": "Simple ACME",
              "adminer": "Adminer", "phpmyadmin": "phpMyAdmin", "subversion": "Subversion",
              "frp": "frp", "cloudflared": "Cloudflared", "ngrok": "ngrok", "pinggy": "Pinggy",
              "meilisearch": "Meilisearch", "typesense": "Typesense", "minio": "MinIO",
              "mcp": "ServBay MCP", "ai-gateway": "ServBay AI Gateway", "disk-cleaner": "ServBay DiskCleaner", "composer": "Composer"}
    if name == "mcp" and not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version):
        raise ValueError("MCP needs its real SemVer version")
    if name not in labels:
        raise ValueError(f"No verified v2 package metadata mapping: {name}")
    match = re.match(r"^(\d+)(?:\.(\d+))?", version)
    if not match:
        raise ValueError("Package metadata needs the real version")
    major = match.group(1)
    series_names = {"php", "mariadb", "mysql", "dnsmasq", "apache", "redis", "mongodb", "python", "go",
                    "ruby", "dotnetsdk", "mono", "phpmyadmin", "subversion"}
    if name in series_names:
        if match.group(2) is None:
            raise ValueError(f"Missing v2 minor installation series for {name}")
        major += "." + match.group(2)
    if name == "postgresql":
        major = match.group(1)
    elif name == "dotnetsdk" and version == "2.1.202":
        major = "2.0"
    elif name == "mongosh":
        major += ".0"
    elif name in {"frp", "cloudflared", "pinggy", "typesense", "minio"}:
        major = "0"
    elif name in {"ai-gateway", "disk-cleaner"}:
        major = "1"
    elif name == "composer":
        major = "2.2" if version.startswith("2.2.") else "2"
    display = labels[name]
    if name in {"php", "postgresql", "mariadb", "mysql", "node", "apache", "mongodb", "python", "go",
                "openjdk", "ruby", "dotnetsdk", "mono", "phpmyadmin", "subversion"}:
        display += " " + major
    elif name == "composer" and major == "2.2":
        display += " 2.2 LTS"
    return {"major": major, "display_name": display}


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


_MACHO_DYLIB_LOAD_CMDS = frozenset({
    "LC_ID_DYLIB",
    "LC_LOAD_DYLIB",
    "LC_LOAD_WEAK_DYLIB",
    "LC_REEXPORT_DYLIB",
    "LC_LAZY_LOAD_DYLIB",
    "LC_LOAD_UPWARD_DYLIB",
})
_MACHO_FORBIDDEN_BUILD_PREFIXES = (
    "/opt/homebrew/",
    "/usr/local/opt/",
    "/usr/local/Cellar/",
    "/Users/runner/",
    "/private/var/folders/",
)
_V2_TEXT_GATE_SUFFIXES = (".pc", ".ini", ".conf", ".cfg", ".cmake", ".la")
_V2_TEXT_GATE_BASENAMES = frozenset({"phpize", "apxs", "config_vars.mk"})
_V2_PLURAL_PATH_RE = re.compile(r"/Applications/ServBay/packages(?:/|[^A-Za-z0-9_-]|$)")
_V2_INI_ABS_EXT_RE = re.compile(r"(?m)^\s*(?:zend_)?extension\s*=\s*['\"]?/")
_ARCH_CHECK_SKIP_PARTS = frozenset({"testdata", "rustlib", "packs"})


def _is_v2_text_gate_member(member_name):
    posix = PurePosixPath(member_name)
    base = posix.name
    if any(part == "testdata" for part in posix.parts):
        return False
    if base in _V2_TEXT_GATE_BASENAMES or base.endswith("-config"):
        return True
    if any(base.endswith(suffix) for suffix in _V2_TEXT_GATE_SUFFIXES):
        return True
    if "pkgconfig" in posix.parts:
        return True
    return False


def inspect_v2_text_member(member_name, data):
    """Reject v1-legacy plural paths and absolute .ini extension paths inside v2 archives."""
    if not data or b"\x00" in data[:8192]:
        return
    text = data.decode("utf-8", errors="replace")
    if _V2_PLURAL_PATH_RE.search(text):
        raise ValueError(
            f"Forbidden plural /Applications/ServBay/packages path in v2 config/script: {member_name}"
        )
    if member_name.endswith(".ini") and _V2_INI_ABS_EXT_RE.search(text):
        raise ValueError(
            f"Forbidden absolute extension path in v2 .ini config: {member_name}"
        )


def _normalize_macho_rpath(path):
    """Canonicalize an LC_RPATH value to catch exact and post-relocation duplicates."""
    value = path.strip()
    if not value:
        return value
    for anchor in ("@loader_path", "@executable_path", "@rpath"):
        if value == anchor:
            return anchor
        if value.startswith(anchor + "/"):
            tail = posixpath.normpath(value[len(anchor) + 1:])
            return anchor if tail == "." else f"{anchor}/{tail}"
    norm = posixpath.normpath(value)
    if norm == "/Applications/ServBay/packages":
        return "/Applications/ServBay/package"
    if norm.startswith("/Applications/ServBay/packages/"):
        return "/Applications/ServBay/package/" + norm[len("/Applications/ServBay/packages/"):]
    return norm


def inspect_macho_load_commands(commands_text, member_name, *, runtime_version="v2"):
    """Validate Mach-O load commands using differentiated v1 (baseline) vs v2 (strict) policy."""
    if runtime_version not in ("v1", "v2"):
        raise ValueError(f"Unsupported runtime_version for Mach-O inspection: {runtime_version!r}")
    # Split universal/fat `otool -l` output into per-architecture slices so identical
    # LC_RPATHs across distinct slices are valid while duplicates within one slice fail.
    slices = re.split(r"(?m)^(?=Mach header\b)", commands_text)
    slices = [chunk for chunk in slices if "Load command " in chunk]
    if not slices:
        slices = [commands_text]

    found_minos = []
    for slice_text in slices:
        slice_minos = re.findall(r"\bminos\s+([0-9.]+)", slice_text)
        if not slice_minos:
            slice_minos = re.findall(
                r"cmd LC_VERSION_MIN_MACOSX\s+cmdsize\s+\d+\s+version\s+([0-9.]+)",
                slice_text,
            )
        if runtime_version == "v2" and not slice_minos:
            raise ValueError(f"Mach-O minimum OS is missing: {member_name}")
        found_minos.extend(slice_minos)

        seen_rpaths = {}
        current_cmd = None
        for raw_line in slice_text.splitlines():
            line = raw_line.strip()
            if line.startswith("cmd "):
                parts = line.split()
                current_cmd = parts[1] if len(parts) > 1 else None
                continue
            if current_cmd == "LC_RPATH" and line.startswith("path "):
                path = line[5:].split(" (offset", 1)[0].strip()
                if path == "/Applications/ServBay/packages" or path.startswith("/Applications/ServBay/packages/"):
                    raise ValueError(
                        f"Forbidden plural ServBay prefix in Mach-O LC_RPATH ({member_name}): {path}"
                    )
                for bad in _MACHO_FORBIDDEN_BUILD_PREFIXES:
                    if path.startswith(bad):
                        raise ValueError(
                            f"Forbidden host/build path in Mach-O LC_RPATH ({member_name}): {path}"
                        )
                canon = _normalize_macho_rpath(path)
                if canon in seen_rpaths:
                    raise ValueError(
                        f"Duplicate Mach-O LC_RPATH in {member_name}: {path!r} conflicts with {seen_rpaths[canon]!r}"
                    )
                seen_rpaths[canon] = path
            elif current_cmd in _MACHO_DYLIB_LOAD_CMDS and line.startswith("name "):
                path = line[5:].split(" (offset", 1)[0].strip()
                if path == "/Applications/ServBay/packages" or path.startswith("/Applications/ServBay/packages/"):
                    raise ValueError(
                        f"Forbidden plural ServBay prefix in Mach-O {current_cmd} ({member_name}): {path}"
                    )
                for bad in _MACHO_FORBIDDEN_BUILD_PREFIXES:
                    if path.startswith(bad):
                        raise ValueError(
                            f"Forbidden host/build path in Mach-O {current_cmd} ({member_name}): {path}"
                        )
    return found_minos


def verify_macos_archive(package_path, *, runtime_version="v2", expected_arch=None, baseline="12.0"):
    """Inspect a macOS package/module archive under differentiated v1 vs v2 gate policies."""
    if runtime_version not in ("v1", "v2"):
        raise ValueError(f"Unsupported runtime_version: {runtime_version!r}")
    if expected_arch is not None and expected_arch not in ("arm64", "x86_64"):
        raise ValueError(f"Unsupported macOS architecture: {expected_arch!r}")
    versions = [baseline]
    magics = (b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
              b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca")
    with tempfile.TemporaryDirectory(prefix="servbay-minos-") as directory, tarfile.open(package_path, "r:gz") as archive:
        target = Path(directory) / "payload"
        for member in archive:
            if not member.isfile():
                continue
            parts = PurePosixPath(member.name).parts
            # go/node 等发行树在 src/**/testdata/ 里带 Mach-O 测试夹具（无
            # LC_BUILD_VERSION）：夹具不是运行时二进制，门禁不适用
            # （go 1.27.3 双架构首跑实测误报，run 39997404749）。
            if any(part == "testdata" for part in parts):
                continue
            with archive.extractfile(member) as handle:
                magic = handle.read(4)
                if magic not in magics:
                    if runtime_version == "v2" and member.size <= 2 * 1024 * 1024 and _is_v2_text_gate_member(member.name):
                        inspect_v2_text_member(member.name, magic + handle.read())
                    continue
                with target.open("wb") as output:
                    output.write(magic)
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        output.write(block)
            kind = subprocess.run(["/usr/bin/file", "-b", str(target)], check=True,
                                  capture_output=True, text=True).stdout
            if "Mach-O" not in kind:
                continue
            if expected_arch and not any(part in _ARCH_CHECK_SKIP_PARTS for part in parts):
                archs = subprocess.run(["/usr/bin/lipo", "-archs", str(target)], check=True,
                                       capture_output=True, text=True).stdout.split()
                if expected_arch not in archs:
                    raise ValueError(
                        f"Mach-O architecture mismatch in {member.name}: expected {expected_arch}, got {archs}"
                    )
            commands = subprocess.run(["/usr/bin/otool", "-l", str(target)], check=True,
                                      capture_output=True, text=True).stdout
            versions.extend(
                inspect_macho_load_commands(commands, member.name, runtime_version=runtime_version)
            )
    return max(versions, key=lambda value: tuple(int(part) for part in value.split(".")))


def minimum_os_from_archive(package_path, baseline="12.0"):
    """Inspect v2 Mach-O load commands and text configs without unpacking arbitrary archive paths."""
    return verify_macos_archive(package_path, runtime_version="v2", baseline=baseline)


def _parse_elf_glibc_and_arch(data):
    """Parse ELF64 little-endian header, e_machine, and GLIBC_* version requirements in pure Python."""
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    ei_class, ei_data = data[4], data[5]
    endian = ">" if ei_data == 2 else "<"
    if struct.unpack_from(endian + "H", data, 16)[0] == 1:  # ET_REL (e.g. Go *.syso/*.o)
        return None
    if ei_class != 2 or ei_data != 1:
        raise ValueError("Only 64-bit little-endian ELF binaries are supported for Linux v2")
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
    glibc_versions = []
    runpaths = []
    if e_shoff and e_shnum and e_shentsize >= 64 and e_shoff + e_shnum * e_shentsize <= len(data):
        sections = []
        for idx in range(e_shnum):
            off = e_shoff + idx * e_shentsize
            sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, sh_info = struct.unpack_from(
                "<IIQQQQII", data, off
            )
            sections.append((sh_type, sh_offset, sh_size, sh_link, sh_info))

        def read_cstr(blob, pos):
            if pos >= len(blob):
                return ""
            end = blob.find(b"\x00", pos)
            raw = blob[pos:] if end == -1 else blob[pos:end]
            return raw.decode("utf-8", errors="replace")

        for sh_type, sh_offset, sh_size, sh_link, sh_info in sections:
            if sh_offset + sh_size > len(data):
                continue
            # SHT_GNU_verneed = 0x6ffffffe
            if sh_type == 0x6FFFFFFE and sh_link < len(sections):
                str_off, str_size = sections[sh_link][1], sections[sh_link][2]
                strtab = data[str_off:str_off + str_size]
                pos = sh_offset
                end = sh_offset + sh_size
                for _ in range(sh_info or 1024):
                    if pos + 16 > end:
                        break
                    vn_version, vn_cnt, vn_file, vn_aux, vn_next = struct.unpack_from("<HHIII", data, pos)
                    aux_pos = pos + vn_aux
                    for _ in range(vn_cnt):
                        if aux_pos + 16 > end:
                            break
                        vna_hash, vna_flags, vna_other, vna_name, vna_next = struct.unpack_from("<IHHII", data, aux_pos)
                        tag = read_cstr(strtab, vna_name)
                        if tag.startswith("GLIBC_"):
                            ver = tag[len("GLIBC_"):]
                            if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", ver):
                                glibc_versions.append(ver)
                        if not vna_next:
                            break
                        aux_pos += vna_next
                    if not vn_next:
                        break
                    pos += vn_next
            # SHT_DYNAMIC = 6
            elif sh_type == 6 and sh_link < len(sections):
                str_off, str_size = sections[sh_link][1], sections[sh_link][2]
                strtab = data[str_off:str_off + str_size]
                for dpos in range(sh_offset, sh_offset + sh_size - 15, 16):
                    d_tag, d_val = struct.unpack_from("<qQ", data, dpos)
                    if d_tag == 0:
                        break
                    if d_tag in (15, 29):  # DT_RPATH (15) or DT_RUNPATH (29)
                        runpaths.append(read_cstr(strtab, d_val))
    return {"e_type": e_type, "e_machine": e_machine, "glibc_versions": glibc_versions, "runpaths": runpaths}


def minimum_os_from_elf_archive(package_path, expected_arch, baseline="2.28", max_glibc="2.28"):
    """Verify ELF64 arch, $ORIGIN-only RUNPATH, and glibc ceiling without unpacking arbitrary paths."""
    expected_machine = {"x86_64": 0x3E, "arm64": 0xB7}.get(expected_arch)
    if expected_machine is None:
        raise ValueError(f"Unsupported Linux ELF architecture: {expected_arch!r}")

    def ver_tuple(value):
        parts = tuple(int(part) for part in value.split("."))
        return parts + (0,) * (3 - len(parts))

    versions = [baseline]
    ceiling = ver_tuple(max_glibc)
    with tarfile.open(package_path, "r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            if any(part == "testdata" for part in PurePosixPath(member.name).parts):
                continue
            with archive.extractfile(member) as handle:
                magic = handle.read(4)
                if magic != b"\x7fELF":
                    continue
                payload = magic + handle.read()
            info = _parse_elf_glibc_and_arch(payload)
            if info is None or info["e_type"] not in (2, 3):
                # Skip ET_REL (e.g. Go cross-compile *.syso/*.o) — gate only ET_EXEC/ET_DYN runtime binaries.
                continue
            if info["e_machine"] != expected_machine:
                raise ValueError(f"ELF architecture mismatch in {member.name}: e_machine={info['e_machine']:#x}")
            for rp in info["runpaths"]:
                for entry in rp.split(":"):
                    if entry and not entry.startswith("$ORIGIN"):
                        raise ValueError(f"Non-$ORIGIN ELF RUNPATH/RPATH in {member.name}: {entry}")
            for ver in info["glibc_versions"]:
                if ver_tuple(ver) > ceiling:
                    raise ValueError(f"ELF binary {member.name} requires GLIBC_{ver} > {max_glibc}")
                versions.append(ver)
    return max(versions, key=ver_tuple)


def metadata_fields(identity, producer, base, minimum_os, source):
    """Share pinned source/base/provenance validation across ordinary and module producers."""
    row = _state.clean_record(identity)
    if row["runtime_version"] != "v2":
        raise ValueError("Schema2 requires an explicit runtime v2 identity")
    producer = _state.validate_producer(producer)
    if row["os"] == "windows":
        if base is not None:
            raise ValueError("Windows v2 metadata must not have a base")
    elif row["kind"] == "package" and row["name"] == "mcp":
        if base is not None:
            raise ValueError("MCP must not have a Runtime/Devlib base")
    else:
        if not isinstance(base, dict) or set(base) != {"version", "runtime_sha256", "devlib_sha256"}:
            raise ValueError("The fixed Runtime/Devlib base identity is incomplete")
        _state._text(base["version"], "base version")
        for field in ("runtime_sha256", "devlib_sha256"):
            if not isinstance(base[field], str) or not _state.SHA256.fullmatch(base[field]):
                raise ValueError(f"Invalid base {field}")
    if not isinstance(minimum_os, str) or not re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", minimum_os):
        raise ValueError("An actual minimum_os is required")
    if not isinstance(source, dict) or not source.get("path"):
        raise ValueError("The actual primary upstream input is required")
    source_version = _state._text(source.get("version"), "source version")
    expected_source = (_php_source.source_version(row["version"])
                       if row["kind"] == "package" and row["name"] == "php" else row["version"])
    if source_version != expected_source:
        raise ValueError("Source version does not match the package identity")
    origin = {"version": source_version, "sha256": sha256(source["path"])}
    if source.get("url"):
        url = urlsplit(source["url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("Source URLs must be public HTTPS URLs without credentials")
        try:
            if not ipaddress.ip_address(url.hostname).is_global:
                raise ValueError("Source URL is not public")
        except ValueError as error:
            if "not public" in str(error):
                raise
        if "." not in url.hostname or url.hostname.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Source URL is not public")
        origin["url"] = source["url"]
    meta = {key: row[key] for key in ("runtime_version", "os", "kind", "name", "version", "arch", "build_revision")}
    meta.update(schema_version=2, producer=producer, minimum_os=minimum_os, source=origin)
    if row["os"] in ("macos", "linux") and base is not None:
        meta["base"] = dict(base)
    if "host" in row:
        meta["host"] = row["host"]
    return meta


def create_meta(package_path, identity, producer, base, minimum_os, source=None):
    row = _state.clean_record(identity)
    if row["runtime_version"] != "v2":
        raise ValueError("Schema2 requires an explicit runtime v2 identity")
    package_path = Path(package_path)
    expected = f"{row['name']}-{row['version']}.tar.gz"
    if row["os"] == "windows":
        expected = f"{row['name']}-{row['version']}-windows-{row['arch']}.7z"
    if row["kind"] != "package":
        raise ValueError("Module metadata requires its manifest-aware producer")
    if package_path.name != expected:
        raise ValueError("Package filename does not match the build identity")
    if not package_path.is_file() or package_path.stat().st_size == 0:
        raise ValueError("The successful package archive is missing or empty")
    meta = metadata_fields(row, producer, base, minimum_os, source)
    meta.update(filename=package_path.name, sha256=sha256(package_path))
    meta.update(package_metadata(row["name"], row["version"]))
    if row["os"] == "windows":
        # Layout consumes package_metadata; load it only after this module is initialized.
        spec = importlib.util.spec_from_file_location("servbay_package_layout", Path(__file__).with_name("package_layout.py"))
        layout_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(layout_module)
        layout = layout_module.package_layout(row["name"], row["version"], os=row["os"], arch=row["arch"])
        meta.update(layout="servbay-v2", layout_version=1)
        meta.update({key: layout[key] for key in ("package_root", "config_root", "entrypoint")})
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--producer", required=True)
    parser.add_argument("--base")
    parser.add_argument("--minimum-os", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    identity = json.loads(Path(args.identity).read_text())
    if identity.get("os") == "windows" and args.base is not None:
        parser.error("Windows v2 metadata must omit --base")
    meta = create_meta(args.package, identity,
                       json.loads(Path(args.producer).read_text()),
                       json.loads(Path(args.base).read_text()) if args.base else None,
                       args.minimum_os, json.loads(Path(args.source).read_text()))
    Path(args.output).write_text(json.dumps(meta, indent=2) + "\n")
    print(artifact_name(meta))


if __name__ == "__main__":
    main()
