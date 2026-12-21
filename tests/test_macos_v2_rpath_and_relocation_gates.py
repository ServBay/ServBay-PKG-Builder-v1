import hashlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MacOSV2RpathAndRelocationGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.meta = _load("test_macos_pm", "runtime/ci/package_meta.py")
        cls.bb = _load("test_macos_bb", "runtime-v2/ci/bootstrap_base.py")
        cls.reloc = _load("test_macos_reloc", "runtime-v2/ci/verify_macos_relocation.py")

    def test_inspect_macho_accepts_clean_singular_and_fat_slices(self):
        fat_otool = """
Mach header
      magic  cputype cpusubtype  caps    filetype ncmds sizeofcmds      flags
 0xfeedfacf 16777228          0  0x00           2    20       2000 0x00200085
Load command 0
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform 1
    minos 12.0
      sdk 15.0
Load command 1
          cmd LC_LOAD_DYLIB
      cmdsize 80
         name /Applications/ServBay/package/common/lib/libxml2.2.dylib (offset 24)
Load command 2
          cmd LC_RPATH
      cmdsize 56
         path /Applications/ServBay/package/common/lib (offset 12)
Load command 3
          cmd LC_RPATH
      cmdsize 64
         path /Applications/ServBay/package/common/openssl/3.5/lib (offset 12)
Mach header
      magic  cputype cpusubtype  caps    filetype ncmds sizeofcmds      flags
 0xfeedfacf 16777223          3  0x00           2    20       2000 0x00200085
Load command 0
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform 1
    minos 13.0
      sdk 15.0
Load command 1
          cmd LC_RPATH
      cmdsize 56
         path /Applications/ServBay/package/common/lib (offset 12)
"""
        versions = self.meta.inspect_macho_load_commands(fat_otool, "php/8.4/bin/php")
        self.assertEqual(versions, ["12.0", "13.0"])

    def test_inspect_macho_rejects_plural_and_duplicate_rpath_and_homebrew(self):
        plural_rpath = """
Mach header
Load command 0
      cmd LC_BUILD_VERSION
    minos 12.0
Load command 1
          cmd LC_RPATH
         path /Applications/ServBay/packages/common/lib (offset 12)
"""
        with self.assertRaisesRegex(ValueError, "Forbidden plural ServBay prefix"):
            self.meta.inspect_macho_load_commands(plural_rpath, "php/5.5/bin/php")

        plural_dylib = """
Mach header
Load command 0
      cmd LC_BUILD_VERSION
    minos 12.0
Load command 1
          cmd LC_LOAD_DYLIB
         name /Applications/ServBay/packages/common/lib/liblzma.5.dylib (offset 24)
"""
        with self.assertRaisesRegex(ValueError, "Forbidden plural ServBay prefix"):
            self.meta.inspect_macho_load_commands(plural_dylib, "mysql/9.7/bin/mysql")

        dup_rpath = """
Mach header
Load command 0
      cmd LC_BUILD_VERSION
    minos 12.0
Load command 1
          cmd LC_RPATH
         path /Applications/ServBay/package/common/lib (offset 12)
Load command 2
          cmd LC_RPATH
         path /Applications/ServBay/package/common/lib/ (offset 12)
"""
        with self.assertRaisesRegex(ValueError, "Duplicate Mach-O LC_RPATH"):
            self.meta.inspect_macho_load_commands(dup_rpath, "php/8.4/bin/php")

        brew_leak = """
Mach header
Load command 0
      cmd LC_BUILD_VERSION
    minos 12.0
Load command 1
          cmd LC_LOAD_DYLIB
         name /opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib (offset 24)
"""
        with self.assertRaisesRegex(ValueError, "Forbidden host/build path"):
            self.meta.inspect_macho_load_commands(brew_leak, "nginx/sbin/nginx")

    def test_contract_sync_singular_macos_package_paths(self):
        build_sh = (ROOT / "runtime-v2/scripts/build_package.sh").read_text()
        self.assertIn('SERVBAY_PACKAGE_DIR_NAME="package"', build_sh)
        self.assertNotIn('SERVBAY_PACKAGE_DIR_NAME="packages"', build_sh)

        wf = (ROOT / ".github/workflows/build-macos.yml").read_text()
        self.assertNotIn("/Applications/ServBay/packages/common", wf)
        self.assertIn("/Applications/ServBay/package/common", wf)
        self.assertIn("servbay-base-v2-pkg-", wf)
        self.assertIn("Verify macOS v1 baseline gate", wf)
        self.assertIn("runtime_version='v1'", wf)
        self.assertIn("runtime-v2/ci/verify_macos_relocation.py package", wf)
        self.assertIn("runtime-v2/ci/verify_macos_relocation.py module", wf)

        pipeline = (ROOT / "runtime-v2/ci/module_pipeline.py").read_text()
        self.assertNotIn("base_root / 'packages'", pipeline)
        build_mod = (ROOT / "runtime-v2/ci/build_module.py").read_text()
        self.assertNotIn('base_root / "packages"', build_mod)

    def test_differentiated_v1_vs_v2_policy_gates(self):
        # 1) Mach-O without LC_BUILD_VERSION: allowed on legacy v1 baseline, rejected on v2 strict.
        no_minos_macho = """
Mach header
Load command 0
          cmd LC_RPATH
         path /Applications/ServBay/package/common/lib (offset 12)
"""
        self.assertEqual(
            self.meta.inspect_macho_load_commands(no_minos_macho, "legacy/bin/tool", runtime_version="v1"),
            [],
        )
        with self.assertRaisesRegex(ValueError, "Mach-O minimum OS is missing"):
            self.meta.inspect_macho_load_commands(no_minos_macho, "legacy/bin/tool", runtime_version="v2")

        # 2) Both v1 and v2 reject Homebrew leaks, duplicate LC_RPATH, and plural /packages/.
        for rv in ("v1", "v2"):
            with self.assertRaisesRegex(ValueError, "Forbidden host/build path"):
                self.meta.inspect_macho_load_commands(
                    "Mach header\nLoad command 0\n cmd LC_BUILD_VERSION\n minos 12.0\n"
                    "Load command 1\n cmd LC_LOAD_DYLIB\n name /opt/homebrew/lib/libfoo.dylib (offset 24)\n",
                    "bin/tool",
                    runtime_version=rv,
                )
            with self.assertRaisesRegex(ValueError, "Forbidden plural ServBay prefix"):
                self.meta.inspect_macho_load_commands(
                    "Mach header\nLoad command 0\n cmd LC_BUILD_VERSION\n minos 12.0\n"
                    "Load command 1\n cmd LC_RPATH\n path /Applications/ServBay/packages/common/lib (offset 12)\n",
                    "bin/tool",
                    runtime_version=rv,
                )

        # 3) v2 text/config gate catches plural /Applications/ServBay/packages and active abs .ini extensions,
        # while allowing commented .ini examples and clean singular paths; v1 skips v2-only text restrictions.
        with tempfile.TemporaryDirectory(prefix="sb-diff-gate-") as tmp:
            tmp = Path(tmp)
            # Clean v2 config/script archive passes
            ok_root = tmp / "ok/php/8.4"
            (ok_root / "bin").mkdir(parents=True)
            (ok_root / "etc").mkdir(parents=True)
            (ok_root / "bin/php-config").write_text("#!/bin/sh\nprefix=/Applications/ServBay/package/php/8.4\n")
            (ok_root / "etc/php.ini").write_text("; extension=/path/to/example.so\nextension=redis.so\n")
            ok_tar = tmp / "ok.tar.gz"
            with tarfile.open(ok_tar, "w:gz") as tf:
                tf.add(tmp / "ok/php", arcname="php")
            self.assertEqual(self.meta.verify_macos_archive(ok_tar, runtime_version="v2"), "12.0")

            # Plural path in php-config: rejected on v2
            bad_cfg_root = tmp / "bad_cfg/php/8.4/bin"
            bad_cfg_root.mkdir(parents=True)
            (bad_cfg_root / "php-config").write_text("#!/bin/sh\nprefix=/Applications/ServBay/packages/php/8.4\n")
            bad_cfg_tar = tmp / "bad_cfg.tar.gz"
            with tarfile.open(bad_cfg_tar, "w:gz") as tf:
                tf.add(tmp / "bad_cfg/php", arcname="php")
            with self.assertRaisesRegex(ValueError, "Forbidden plural /Applications/ServBay/packages"):
                self.meta.verify_macos_archive(bad_cfg_tar, runtime_version="v2")

            # Active absolute extension=/... in .ini: allowed on v1 fixed-path, rejected on v2 relocatable
            abs_ini_root = tmp / "abs_ini/php/8.4/etc"
            abs_ini_root.mkdir(parents=True)
            (abs_ini_root / "php.ini").write_text("extension=/Applications/ServBay/package/php/8.4/lib/redis.so\n")
            abs_ini_tar = tmp / "abs_ini.tar.gz"
            with tarfile.open(abs_ini_tar, "w:gz") as tf:
                tf.add(tmp / "abs_ini/php", arcname="php")
            self.assertEqual(self.meta.verify_macos_archive(abs_ini_tar, runtime_version="v1"), "12.0")
            with self.assertRaisesRegex(ValueError, "Forbidden absolute extension path"):
                self.meta.verify_macos_archive(abs_ini_tar, runtime_version="v2")

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "Requires macOS clang toolchain")
    def test_bootstrap_and_real_macho_relocation_gate(self):
        arch = subprocess.run(["/usr/bin/uname", "-m"], check=True, capture_output=True, text=True).stdout.strip()
        with tempfile.TemporaryDirectory(prefix="sb-macos-gate-test-") as tmp:
            tmp = Path(tmp)
            # 1) Compile a real dylib + real executable referencing /Applications/ServBay/package/common/lib
            src_dir = tmp / "src"
            src_dir.mkdir()
            (src_dir / "foo.c").write_text("int sb_magic(void) { return 42; }\n")
            (src_dir / "main.c").write_text(
                "#include <stdio.h>\nextern int sb_magic(void);\n"
                "int main(void) { printf(\"SB_OK=%d\\n\", sb_magic()); return 0; }\n"
            )
            common_lib = tmp / "common_stage/packages/common/lib"
            common_inc = tmp / "common_stage/packages/common/include"
            common_lib.mkdir(parents=True)
            common_inc.mkdir(parents=True)
            dylib = common_lib / "libfoo.1.dylib"
            subprocess.run([
                "clang", "-dynamiclib", "-arch", arch, "-mmacosx-version-min=12.0",
                "-Wl,-headerpad_max_install_names",
                "-install_name", "/Applications/ServBay/package/common/lib/libfoo.1.dylib",
                "-Wl,-rpath,/Applications/ServBay/package/common/lib",
                str(src_dir / "foo.c"), "-o", str(dylib),
            ], check=True)
            (common_inc / "foo.h").write_text("int sb_magic(void);\n")

            # Pack fake Runtime + Devlib tarballs with top-level packages/common/
            rt_tar = tmp / f"ServBay-Runtime-v2.1.5-{arch}.tar.gz"
            dev_tar = tmp / f"ServBay-Devlib-v2.1.5-{arch}.tar.gz"
            with tarfile.open(rt_tar, "w:gz") as tf:
                tf.add(tmp / "common_stage/packages", arcname="packages")
            with tarfile.open(dev_tar, "w:gz") as tf:
                tf.add(tmp / "common_stage/packages/common/include", arcname="packages/common/include")

            rt_sha = hashlib.sha256(rt_tar.read_bytes()).hexdigest()
            dev_sha = hashlib.sha256(dev_tar.read_bytes()).hexdigest()
            base_root = tmp / "ServBayRoot"
            env = {
                "BASE_DOWNLOAD_URL": tmp.as_uri(),
                "BASE_REMOTE_SUBPATH": "",
                "BASE_VERSION": "2.1.5",
                "BASE_SHA256_RUNTIME": rt_sha,
                "BASE_SHA256_DEVLIB": dev_sha,
                "SERVBAY_BASE_FULL_PATH": str(base_root),
            }
            self.bb.bootstrap(arch, env, os_name="macos")
            self.assertTrue((base_root / "package/common/lib/libfoo.1.dylib").is_file())
            self.assertFalse((base_root / "package").is_symlink())
            self.assertFalse((base_root / "packages").exists())

            # 2) Build a CLEAN executable (singular RPATH only) and verify both static + relocated gates pass
            clean_stage = tmp / "clean_pkg/dnsmasq/sbin"
            clean_stage.mkdir(parents=True)
            clean_bin = clean_stage / "dnsmasq"
            subprocess.run([
                "clang", "-arch", arch, "-mmacosx-version-min=12.0",
                "-Wl,-headerpad_max_install_names",
                "-Wl,-rpath,/Applications/ServBay/package/common/lib",
                str(src_dir / "main.c"), str(dylib), "-o", str(clean_bin),
            ], check=True)
            clean_tar = tmp / "dnsmasq-2.92.tar.gz"
            with tarfile.open(clean_tar, "w:gz") as tf:
                tf.add(tmp / "clean_pkg/dnsmasq", arcname="dnsmasq")

            minos = self.meta.minimum_os_from_archive(clean_tar)
            self.assertEqual(minos, "12.0")
            self.reloc.verify_package(clean_tar, "dnsmasq", "2.92", base_root / "package/common")

            # 3) Build a BROKEN executable with dual plural+singular LC_RPATH and prove BOTH gates reject it!
            broken_stage = tmp / "broken_pkg/php/5.5/bin"
            broken_stage.mkdir(parents=True)
            broken_bin = broken_stage / "php"
            subprocess.run([
                "clang", "-arch", arch, "-mmacosx-version-min=12.0",
                "-Wl,-headerpad_max_install_names",
                "-Wl,-rpath,/Applications/ServBay/packages/common/lib",
                "-Wl,-rpath,/Applications/ServBay/package/common/lib",
                str(src_dir / "main.c"), str(dylib), "-o", str(broken_bin),
            ], check=True)
            broken_tar = tmp / "php-5.5.38.2.tar.gz"
            with tarfile.open(broken_tar, "w:gz") as tf:
                tf.add(tmp / "broken_pkg/php", arcname="php")

            with self.assertRaisesRegex(ValueError, "Forbidden plural ServBay prefix"):
                self.meta.minimum_os_from_archive(broken_tar)
            with self.assertRaisesRegex(ValueError, "Forbidden plural ServBay prefix"):
                self.reloc.verify_package(broken_tar, "php", "5.5.38.2", base_root / "package/common")


if __name__ == "__main__":
    unittest.main()
