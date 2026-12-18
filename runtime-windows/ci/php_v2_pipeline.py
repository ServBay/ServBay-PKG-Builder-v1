#!/usr/bin/env python3
"""Run the PHP split-artifact pipeline on native Windows x64 or ARM64."""

import argparse
import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "ServBay/PHP-Windows-Portable"
DEFAULT_RUN_ID = 40272362001
DEFAULT_ATTEMPT = 1
DEFAULT_VERSION = "8.6.0RC4"
DEFAULT_PRODUCER_COMMIT = "5f5af83f797ae89a7187ddca87492cf8064d68d7"
DEFAULT_COLLECTOR_COMMIT = "b614c80d50c417f22a92a78be2540c750c7559f8"
DEFAULT_TOOLSET = "vs18"
PHP_RUNTIME_ENV = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT"}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(command, *, env=None, strict_stderr=False):
    result = subprocess.run([str(item) for item in command], capture_output=True,
                            text=True, encoding="utf-8", errors="strict", timeout=300, env=env)
    # PHP info can contain environment values. Never echo raw subprocess output.
    if result.returncode or (strict_stderr and result.stderr.strip()):
        raise RuntimeError(f"{Path(str(command[0])).name} failed ({result.returncode}; stderr_present={bool(result.stderr.strip())})")
    return result.stdout


def php_run(php, arguments):
    env = {key.upper(): value for key, value in os.environ.items() if key.upper() in PHP_RUNTIME_ENV}
    env.update(PHPRC="", PHP_INI_SCAN_DIR="", PATH=str(php.parent) + os.pathsep + env.get("PATH", ""))
    return run([php, *arguments], env=env, strict_stderr=True)


def windows_machines():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.IsWow64Process2.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ushort),
                                     ctypes.POINTER(ctypes.c_ushort)]
    kernel.IsWow64Process2.restype = ctypes.c_int
    process, native = ctypes.c_ushort(), ctypes.c_ushort()
    if not kernel.IsWow64Process2(kernel.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
        raise OSError(ctypes.get_last_error(), "IsWow64Process2 failed")
    return process.value, native.value


def require_native_machine(arch):
    if platform.system() != "Windows" or struct.calcsize("P") != 8:
        raise ValueError(f"Native Windows {arch} Python is required")
    process, native = windows_machines()
    expected_machine = 0xAA64 if arch == "arm64" else 0x8664
    machine_label = "ARM64" if arch == "arm64" else "AMD64"
    if process != 0 or native != expected_machine:
        raise ValueError(f"Native {machine_label} is required; emulation is not accepted")
    return {"system": "Windows", "native_machine": machine_label, "process_machine": process,
            "platform": platform.platform()}


def parse_abi(info, *, version, arch, toolset):
    def one(label):
        values = [line.split("=>", 1)[1].strip() for line in info.splitlines()
                  if line.startswith(label + " =>")]
        # phpinfo prints PHP Version in both the general and Core sections.
        if not values or len(set(values)) != 1:
            raise ValueError("Missing or conflicting actual PHP field: " + label)
        return values[0]
    expected_arch = "arm64" if arch == "arm64" else "x64"
    actual_version = one("PHP Version")
    base_version = ".".join(version.split(".")[:3])
    ver_parts = tuple(int(x) for x in base_version.split(".")[:2]) if re.match(r"^\d+\.\d+", base_version) else (99, 0)
    legacy_arm64 = arch == "arm64" and ver_parts < (8, 2)
    allowed_versions = {version, base_version} if version.count(".") >= 3 else {version}
    allowed_arches = {"arm64", "x64"} if legacy_arm64 else {expected_arch}
    if (actual_version not in allowed_versions or one("Architecture").lower() not in allowed_arches
            or one("Thread Safety") != "disabled" or one("Debug Build") != "no"):
        raise ValueError(f"Actual PHP version/arch/thread/debug differs from {version} {expected_arch} NTS release")
    module_api, zend_api = int(one("PHP API")), int(one("Zend Extension"))
    extension, zend = one("PHP Extension Build"), one("Zend Extension Build")
    ts_tag = toolset.upper()
    def _matches_abi(val, api_num):
        if val == f"API{api_num},NTS,{ts_tag}":
            return True
        if legacy_arm64 and val.startswith(f"API{api_num},NTS,"):
            # Older PHP (<8.2) confutils.js predates VS 2022/2026 and stamps raw compiler version (e.g. 19.44.35230) or VS16.
            suffix = val.split(",", 2)[2]
            if suffix in ("VS16", "VS17", "VS18") or re.fullmatch(r"19\.\d+(?:\.\d+)?", suffix):
                return True
        return False
    if not _matches_abi(extension, module_api) or not _matches_abi(zend, zend_api):
        raise ValueError(f"Actual PHP ABI is not the requested NTS {ts_tag} build (got {extension} / {zend})")
    return {"module_api": module_api, "zend_extension_api": zend_api,
            "extension_build": extension, "zend_extension_build": zend, "zts": False, "debug": False}


def _clean_ext_version(name, ref):
    if ref.startswith("v"):
        return ref[1:]
    if ref.startswith(name + "-"):
        return ref[len(name) + 1:]
    return ref


def _php_series(version):
    match = re.match(r"^([0-9]+\.[0-9]+)", version)
    if not match:
        raise ValueError("Invalid PHP version: " + version)
    return match.group(1)


def identities(selected, abi, module_revision, *, core_revision, version, arch):
    if type(core_revision) is not int or not 0 <= core_revision <= 2147483647:
        raise ValueError("An explicit core_revision between 0 and 2147483647 is required")
    min_mod_rev = 0 if arch == "arm64" else 1
    if type(module_revision) is not int or not min_mod_rev <= module_revision <= 2147483647:
        raise ValueError(f"An explicit module_revision between {min_mod_rev} and 2147483647 is required")
    series = _php_series(version)
    core = {"runtime_version": "v2", "os": "windows", "kind": "package", "name": "php",
            "version": version, "arch": arch, "build_revision": core_revision}
    modules = [{**core, "kind": "php-extension", "name": row["name"],
                "version": _clean_ext_version(row["name"], row["ref"]),
                "build_revision": module_revision, "host": {"type": "php", "series": series, "abi": dict(abi)}}
               for row in selected]
    return core, modules


def artifact_names(selected, *, version, arch):
    return [f"php-build-artifacts-{arch}-nts"] + [f"extension-{row['name']}-{version}-{arch}-nts" for row in selected]


def validate_upstream(upstream, artifacts, selected, *, run_id, attempt, producer_commit, version, arch):
    expected = {"id": run_id, "run_attempt": attempt, "head_sha": producer_commit,
                "status": "completed", "conclusion": "success", "path": ".github/workflows/build.yml",
                "event": "workflow_dispatch"}
    if (any(upstream.get(key) != value for key, value in expected.items())
            or upstream.get("repository", {}).get("full_name") != REPOSITORY):
        raise ValueError("Upstream run/attempt/producer/status differs from the exact approved build")
    names = artifact_names(selected, version=version, arch=arch)
    for name in names:
        matches = [row for row in artifacts if row.get("name") == name]
        if len(matches) != 1:
            raise ValueError("Missing or duplicate original artifact: " + name)
        row = matches[0]
        if (row.get("expired") is not False or row.get("size_in_bytes", 0) <= 0
                or row.get("workflow_run", {}).get("id") != run_id
                or row.get("workflow_run", {}).get("head_sha") != producer_commit):
            raise ValueError("Original artifact has expired or differs from its producer: " + name)
    return names


def fetch_upstream_metadata(*, run_id, attempt):
    def api(suffix, paginate=False):
        command = ["gh", "api"] + (["--paginate", "--slurp"] if paginate else [])
        return json.loads(run(command + [f"repos/{REPOSITORY}/actions/runs/{run_id}" + suffix]))
    latest = api("")
    attempt_obj = api(f"/attempts/{attempt}")
    artifacts = [row for page in api("/artifacts?per_page=100", True) for row in page["artifacts"]]
    return latest, attempt_obj, artifacts


def upstream_inputs(selected, destination, *, run_id, attempt, producer_commit, version, arch,
                    latest, attempt_obj, artifacts):
    names = validate_upstream(latest, artifacts, selected, run_id=run_id, attempt=attempt,
                              producer_commit=producer_commit, version=version, arch=arch)
    validate_upstream(attempt_obj, artifacts, selected, run_id=run_id, attempt=attempt,
                      producer_commit=producer_commit, version=version, arch=arch)
    for name in names:
        target = destination / ("core" if name == names[0] else "extensions/" + name)
        run(["gh", "run", "download", str(run_id), "--repo", REPOSITORY,
             "--name", name, "--dir", target])
    # A rerun during download invalidates the artifact binding as well.
    latest_after = json.loads(run(["gh", "api", f"repos/{REPOSITORY}/actions/runs/{run_id}"]))
    validate_upstream(latest_after, artifacts, selected, run_id=run_id, attempt=attempt,
                      producer_commit=producer_commit, version=version, arch=arch)
    return {"run": attempt_obj, "artifacts": [row for row in artifacts if row["name"] in names]}


def native_test(core_root, audit, *, version, arch, toolset):
    php = core_root / "bin/php.exe"
    abi = parse_abi(php_run(php, ["-n", "-i"]), version=version, arch=arch, toolset=toolset)
    if "host" in audit and abi != audit["host"]["abi"]:
        raise ValueError("Native PHP ABI differs from the frozen original core")
    extension = audit["extension_dir"]
    results = []
    for name, module in sorted(audit["modules"].items()):
        dlls = [Path(row["target_path"]).name for row in module["files"]
                if row["target_path"].startswith(extension + "/") and row["target_path"].lower().endswith(".dll")]
        if len(dlls) != 1:
            raise ValueError("Exactly one PHP module DLL is required: " + name)
        directive = "zend_extension" if name == "xdebug" else "extension"
        code = ('echo json_encode(["name"=>' + json.dumps(name) + ',"loaded"=>extension_loaded('
                + json.dumps(name) + '),"version"=>phpversion(' + json.dumps(name) + ')]);')
        args = ["-n", "-d", "extension_dir=" + str(core_root / extension), "-d", directive + "=" + dlls[0]]
        try:
            result = json.loads(php_run(php, args + ["-r", code]))
        except json.JSONDecodeError as error:
            raise ValueError("Native module returned invalid JSON: " + name) from error
        if (result.get("name") != name or result.get("loaded") is not True
                or not isinstance(result.get("version"), str) or not result["version"]):
            raise ValueError("Native module load failed: " + name)
        results.append({"name": name, "dll": dlls[0], "exit_code": 0, "loaded": True,
                        "actual_version": result["version"]})
    coders = any(Path(row["target_path"]).name.upper().startswith("IM_MOD_RL_")
                 for row in audit["modules"].get("imagick", {}).get("files", []))
    if coders:
        imagick = next(row for row in results if row["name"] == "imagick")
        value = php_run(php, ["-n", "-d", "extension_dir=" + str(core_root / extension),
                             "-d", "extension=" + imagick["dll"], "-r",
                             '$i=new Imagick(); echo json_encode(count($i->queryFormats("PNG"))>0);'])
        if value.strip() != "true":
            raise ValueError("Imagick native PNG query failed")
    return {"php": version, "extension_dir": extension, "loaded": len(results),
            "modules": results, "imagick_png": coders}


def extract_host(repacker, audit, archives, destination, seven_zip, *, series):
    """Extract each archive independently and merge only identical shared files."""
    destination.mkdir()
    core_root = destination / f"host/php/{series}"
    for name, archive in archives.items():
        owner = audit["core"] if name == "core" else audit["modules"][name]
        actual = repacker.windows_archive.extract_verified_archive(archive, destination / name, seven_zip)
        expected = {row["target_path"]: row["sha256"] for row in owner["files"]}
        if actual != expected:
            raise ValueError("Archive file inventory differs from prepared payload: " + name)
        for relative, digest in actual.items():
            target = destination / "host" / relative if name == "core" else core_root / relative
            if target.exists():
                if sha(target) != digest:
                    raise ValueError("Conflicting extracted host file: " + relative)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(destination / name / relative, target)
    return core_root


def export_units(repacker, formal, exported, core, modules, producer):
    """Export the exact native-tested units using their schema-2 identities."""
    expected = {"core": core, **{row["name"]: row for row in modules}}
    if len(expected) != len(modules) + 1:
        raise ValueError("Formal handoff requires distinct module names")
    owners = {path.name for path in formal.iterdir() if path.is_dir()}
    if owners != set(expected):
        raise ValueError("Formal handoff unit set differs from the selected modules")
    outputs, names = [], set()
    for slot, owner in enumerate(["core"] + sorted(set(expected) - {"core"})):
        directory = formal / owner
        meta_path = directory / "meta.json"
        if directory.is_symlink() or meta_path.is_symlink() or not meta_path.is_file():
            raise ValueError("Missing or linked formal metadata: " + owner)
        meta = json.loads(meta_path.read_text(encoding="utf-8"), object_pairs_hook=repacker._unique_object)
        state = repacker.package_meta._state
        identity = state.clean_record(meta)
        if (meta.get("schema_version") != 2 or identity != state.clean_record(expected[owner])
                or state.validate_producer(meta.get("producer")) != producer):
            raise ValueError("Formal metadata identity/producer differs: " + owner)
        name = repacker.package_meta.artifact_name(identity)
        if name in names:
            raise ValueError("Duplicate formal handoff identity")
        names.add(name)
        files = {"meta.json", meta["filename"]}
        attachments = [(meta["filename"], meta["sha256"])]
        if identity["kind"] != "package":
            attachments.append((meta.get("manifest_filename"), meta.get("manifest_sha256")))
        for filename, digest in attachments:
            repacker.windows_archive.validate_path(filename)
            if "/" in filename:
                raise ValueError("Formal attachments must be root files")
            path = directory / filename
            if path.is_symlink() or not path.is_file() or sha(path) != repacker._sha(digest):
                raise ValueError("Missing or changed formal attachment: " + owner)
            files.add(filename)
        if {path.name for path in directory.iterdir()} != files:
            raise ValueError("Unexpected formal unit files: " + owner)
        shutil.copytree(directory, exported / name)
        key = "core" if slot == 0 else f"module_{slot:02d}"
        outputs.append(key + "=" + name)
    (exported / "handoff-outputs.txt").write_text("\n".join(outputs) + "\n", encoding="utf-8")


def export_verified(output, build, *, expected_units):
    output = Path(output).absolute()
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        raise ValueError("Output must be a new directory with an existing parent")
    with tempfile.TemporaryDirectory(prefix="servbay-php-v2-", dir=output.parent) as temporary:
        work = Path(temporary)
        build(work)
        # build() writes this only after both native runs pass. Failure exposes no metadata.
        exported = work / "export"
        if not (exported / "formal.zip").is_file() or not (exported / "native-evidence.json").is_file():
            raise ValueError("Verified formal export is incomplete")
        outputs = exported / "handoff-outputs.txt"
        units = [path for path in exported.glob("pkg2-windows-*") if path.is_dir()]
        if not outputs.is_file() or len(units) != expected_units or len(outputs.read_text(encoding="utf-8").splitlines()) != expected_units:
            raise ValueError(f"Verified formal handoff requires all {expected_units} standard units")
        if output.exists() or output.is_symlink():
            raise ValueError("Output appeared during the pipeline")
        os.rename(exported, output)


def pipeline(portable, producer, output, module_revision, seven_zip, *, handoff_producer_file,
             core_revision, arch, version, run_id, attempt, producer_commit, collector_commit,
             toolset, minimum_os, extensions_json_file=None):
    repacker = load("php_v2_repacker", ROOT / "runtime-windows/repack_php_v2.py")
    handoff_producer = repacker.package_meta._state.validate_producer(json.loads(
        Path(handoff_producer_file).read_text(encoding="utf-8-sig"), object_pairs_hook=repacker._unique_object))
    identities([], {}, module_revision, core_revision=core_revision, version=version, arch=arch)
    machine = require_native_machine(arch)

    latest, attempt_obj, artifacts = fetch_upstream_metadata(run_id=run_id, attempt=attempt)
    artifact_name_set = {row.get("name") for row in artifacts}

    # Read the producer configuration from its immutable Git object (or explicit custom extensions override).
    if extensions_json_file and Path(extensions_json_file).is_file():
        all_selected = json.loads(Path(extensions_json_file).read_text(encoding="utf-8-sig"))
    else:
        ext_file = "extensions.php8.6.json" if version.startswith("8.6") else "extensions.default.json"
        all_selected = json.loads(run(["git", "-C", producer, "show", producer_commit + ":" + ext_file]))
    selected = [row for row in all_selected if f"extension-{row['name']}-{version}-{arch}-nts" in artifact_name_set]
    if not selected or len({row["name"] for row in selected}) != len(selected):
        raise ValueError("Producer configuration matched zero or duplicate extension artifacts")

    source = Path(portable) / "scripts/collect_split_assets.py"
    expected = run(["git", "-C", portable, "show", collector_commit + ":scripts/collect_split_assets.py"])
    if source.read_text(encoding="utf-8") != expected:
        raise ValueError("Collector working file differs from its pinned reviewed commit")
    collector = load("php_v2_collector", source)
    context = {"producer": {"repository": REPOSITORY, "commit": producer_commit,
                            "run_id": run_id, "run_attempt": attempt},
               "display_version": version, "source_ref": version, "build_version": version,
               "build_branch": "", "arch": arch, "thread_safe": "nts",
               "core_runtime_filename": f"php-{version}-nts-Win32-{toolset}-{arch}.zip",
               "core_devel_filename": f"php-devel-pack-{version}-nts-Win32-{toolset}-{arch}.zip"}
    collector._validate_inputs(context, selected)

    def build(work):
        upstream = upstream_inputs(selected, work / "inputs", run_id=run_id, attempt=attempt,
                                   producer_commit=producer_commit, version=version, arch=arch,
                                   latest=latest, attempt_obj=attempt_obj, artifacts=artifacts)
        split = work / "split"
        index = collector.collect_split_assets(work / "inputs/core", work / "inputs/extensions", selected, context, split)
        build_payloads(repacker, split, index, selected, work, module_revision, seven_zip, machine, upstream,
                       handoff_producer=handoff_producer, core_revision=core_revision,
                       arch=arch, version=version, toolset=toolset, minimum_os=minimum_os,
                       collector_commit=collector_commit)
    export_verified(output, build, expected_units=len(selected) + 1)
    return len(selected)


def build_payloads(repacker, split, index, selected, work, module_revision, seven_zip, machine, upstream,
                   *, handoff_producer, core_revision, arch, version, toolset, minimum_os, collector_commit):
    handoff_producer = repacker.package_meta._state.validate_producer(handoff_producer)
    identities([], {}, module_revision, core_revision=core_revision, version=version, arch=arch)
    series = _php_series(version)
    split_source = {"path": str(split / "split-assets.json"), "sha256": sha(split / "split-assets.json")}
    core_asset = next(row for row in index["assets"] if row["role"] == "core-runtime")
    raw = work / "raw-core"
    raw.mkdir()
    repacker._zip_inventory(split / core_asset["filename"], core_asset, raw)
    abi = parse_abi(php_run(raw / "php.exe", ["-n", "-i"]), version=version, arch=arch, toolset=toolset)
    core, modules = identities(selected, abi, module_revision, core_revision=core_revision, version=version, arch=arch)
    evidence = {"source_sha256": core_asset["sha256"], "version": version, "abi": abi}
    prepared = repacker.prepare_php_payloads(split_source, core, modules, evidence,
                                             work / "prepared", seven_zip=seven_zip)
    audit = prepared["audit"]
    archives = {"core": prepared["core_archive"], **prepared["module_archives"]}
    host = extract_host(repacker, audit, archives, work / "prepared-native", seven_zip, series=series)
    native = native_test(host, audit, version=version, arch=arch, toolset=toolset)
    native_path = work / "native.json"
    native_path.write_text(json.dumps(native), encoding="utf-8")
    formal = work / "formal"
    repacker.finalize_php_payloads(work / "prepared", split_source, native_path,
                                   [row["name"] for row in selected], minimum_os,
                                   {"distribution": f"windows-{arch}", "toolchain": f"msvc-{toolset}", "crt": "vc14-runtime"},
                                   formal, core_source_url="https://windows.php.net/downloads/releases/",
                                   module_source_url="https://github.com/ServBay/PHP-Windows-Portable",
                                   handoff_producer=handoff_producer, seven_zip=seven_zip)
    formal_archives = {}
    for name in ["core"] + [row["name"] for row in selected]:
        meta = json.loads((formal / name / "meta.json").read_text(encoding="utf-8"))
        archive = formal / name / meta["filename"]
        if sha(archive) != meta["sha256"]:
            raise ValueError("Formal archive SHA differs from metadata: " + name)
        formal_archives[name] = archive
    host = extract_host(repacker, audit, formal_archives, work / "formal-native", seven_zip, series=series)
    formal_native = native_test(host, audit, version=version, arch=arch, toolset=toolset)
    exported = work / "export"
    exported.mkdir()
    export_units(repacker, formal, exported, core, modules, handoff_producer)
    receipt = {"schema": "servbay.php-rc4-native-pipeline.v1", "producer": index["build_context"]["producer"],
               "collector_commit": collector_commit, "machine": machine, "core_identity": core,
               "module_identities": modules, "split_index_sha256": split_source["sha256"],
               "core_evidence": evidence, "abi": abi, "prepared_native": native,
               "formal_native": formal_native, "upstream_artifacts": upstream["artifacts"],
               "formal_archive_sha256": {name: sha(path) for name, path in formal_archives.items()}}
    (exported / "native-evidence.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(split / "split-assets.json", exported / "split-assets.json")
    with zipfile.ZipFile(exported / "formal.zip", "x", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(formal.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(formal).as_posix())
    # Verify every exported file and CRC before exposing the formal ZIP.
    with zipfile.ZipFile(exported / "formal.zip") as archive:
        if archive.testzip() is not None:
            raise ValueError("Formal ZIP CRC verification failed")
    receipt["formal_zip_sha256"] = sha(exported / "formal.zip")
    (exported / "native-evidence.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portable-source", type=Path, required=True)
    parser.add_argument("--producer-source", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--core-revision", type=int, required=True)
    parser.add_argument("--module-revision", type=int, required=True)
    parser.add_argument("--seven-zip", required=True)
    parser.add_argument("--handoff-producer", type=Path, required=True)
    parser.add_argument("--arch", choices=("x64", "arm64"), default="x64")
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--source-run-id", type=int, default=DEFAULT_RUN_ID)
    parser.add_argument("--source-attempt", type=int, default=DEFAULT_ATTEMPT)
    parser.add_argument("--producer-commit", default=DEFAULT_PRODUCER_COMMIT)
    parser.add_argument("--collector-commit", default=DEFAULT_COLLECTOR_COMMIT)
    parser.add_argument("--toolset", default=DEFAULT_TOOLSET)
    parser.add_argument("--minimum-os", default="")
    parser.add_argument("--extensions-json-file", type=Path, default=None)
    args = parser.parse_args()
    minimum_os = args.minimum_os or ("11.0" if args.arch == "arm64" else "10.0")
    mod_count = pipeline(
        args.portable_source.absolute(), args.producer_source.absolute(), args.output_dir,
        args.module_revision, args.seven_zip, handoff_producer_file=args.handoff_producer,
        core_revision=args.core_revision, arch=args.arch, version=args.version,
        run_id=args.source_run_id, attempt=args.source_attempt,
        producer_commit=args.producer_commit, collector_commit=args.collector_commit,
        toolset=args.toolset, minimum_os=minimum_os,
        extensions_json_file=args.extensions_json_file,
    )
    print(f"Verified {args.version} native {args.arch} core and all {mod_count} modules: {args.output_dir}")


if __name__ == "__main__":
    main()
