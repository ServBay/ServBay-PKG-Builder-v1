import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _extract_shell_function(script_text, func_name):
    match = re.search(rf"(?m)^{re.escape(func_name)}\(\)\s*\{{", script_text)
    if not match:
        raise AssertionError(f"Function {func_name} not found")
    start = match.end()
    end = re.search(r"(?m)^\}\s*$", script_text[start:])
    if not end:
        raise AssertionError(f"Closing brace for {func_name} not found")
    return script_text[start : start + end.start()]


class MacOSPerPackageRpathPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.meta = _load("test_per_pkg_pm", "runtime/ci/package_meta.py")
        cls.reloc = _load("test_per_pkg_reloc", "runtime-v2/ci/verify_macos_relocation.py")
        cls.v2_script = (ROOT / "runtime-v2/scripts/build_package.sh").read_text()
        cls.v1_script = (ROOT / "runtime/build_package").read_text()

    def _compile_macho(self, src_c, out_path, *, dylib=False, rpaths=()):
        cmd = ["clang", "-mmacosx-version-min=12.0", "-Wl,-headerpad_max_install_names"]
        if dylib:
            cmd.append("-dynamiclib")
        for rp in rpaths:
            cmd.extend(["-Wl,-rpath," + rp])
        cmd.extend([str(src_c), "-o", str(out_path)])
        subprocess.run(cmd, check=True, capture_output=True, text=True)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "Requires macOS clang")
    def test_build_rust_strips_runner_rpath_in_v1_and_v2(self):
        for label, script_text in (("v2", self.v2_script), ("v1", self.v1_script)):
            with self.subTest(runtime=label), tempfile.TemporaryDirectory(prefix="sb-rust-test-") as td:
                tmp = Path(td)
                src_dir = tmp / "src"
                src_dir.mkdir()
                prefix = tmp / "prefix"
                src_c = tmp / "lld.c"
                src_c.write_text("int main(void) { return 0; }\n")
                staged_lld = src_dir / "rust-lld"
                self._compile_macho(
                    src_c,
                    staged_lld,
                    rpaths=(
                        "@loader_path/../../../",
                        "@loader_path/../lib",
                        "/Users/runner/work/rust/rust/build/aarch64-apple-darwin/llvm/lib",
                    ),
                )
                installer = src_dir / "install.sh"
                installer.write_text(
                    "#!/bin/sh\n"
                    "set -e\n"
                    "for arg in \"$@\"; do case \"$arg\" in --prefix=*) p=\"${arg#--prefix=}\" ;; esac; done\n"
                    "mkdir -p \"$p/lib/rustlib/aarch64-apple-darwin/bin\" \"$p/share/doc\"\n"
                    "cp ./rust-lld \"$p/lib/rustlib/aarch64-apple-darwin/bin/rust-lld\"\n"
                    "chmod 0555 \"$p/lib/rustlib/aarch64-apple-darwin/bin/rust-lld\"\n"
                )
                installer.chmod(0o755)
                body = _extract_shell_function(script_text, "build_rust")
                harness = (
                    "log_message() { :; }\n"
                    "trash_path() { rm -rf \"$1\"; }\n"
                    f"unpack_package() {{ cd {str(src_dir)!r}; }}\n"
                    f"SERVBAY_BUILD_DIR={str(tmp)!r}\n"
                    f"build_rust() {{\n{body}\n}}\n"
                    f"build_rust 1.101.0 rust-1.101.0.tar.gz {str(prefix)!r}\n"
                )
                res = subprocess.run(["/bin/zsh", "-c", harness], capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                lld = prefix / "lib/rustlib/aarch64-apple-darwin/bin/rust-lld"
                out = subprocess.check_output(["/usr/bin/otool", "-l", str(lld)], text=True)
                self.meta.inspect_macho_load_commands(out, "rust/lib/rustlib/aarch64-apple-darwin/bin/rust-lld")
                self.assertNotIn("/Users/runner/", out)
                self.assertIn("@loader_path/../lib", out)
                self.assertEqual(lld.stat().st_mode & 0o777, 0o555)
                self.assertEqual(subprocess.run([str(lld)]).returncode, 0)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "Requires macOS clang")
    def test_build_openjdk_strips_redundant_loader_path_dot_in_v1_and_v2(self):
        for label, script_text in (("v2", self.v2_script), ("v1", self.v1_script)):
            with self.subTest(runtime=label), tempfile.TemporaryDirectory(prefix="sb-jdk-test-") as td:
                tmp = Path(td)
                dest = tmp / "jdk21"
                (dest / "Contents/Home/lib").mkdir(parents=True)
                src_c = tmp / "jawt.c"
                src_c.write_text("int sb_jawt_ok(void) { return 1; }\n")
                jawt = dest / "Contents/Home/lib/libjawt.dylib"
                self._compile_macho(src_c, jawt, dylib=True, rpaths=("@loader_path/.", "@loader_path"))
                jawt.chmod(0o444)
                clean = dest / "Contents/Home/lib/libclean.dylib"
                self._compile_macho(src_c, clean, dylib=True, rpaths=("@loader_path",))
                body = _extract_shell_function(script_text, "build_openjdk")
                harness = (
                    "log_message() { :; }\n"
                    "trash_path() { rm -rf \"$1\"; }\n"
                    "unpack_package() { return 0; }\n"
                    f"build_openjdk() {{\n{body}\n}}\n"
                    f"build_openjdk 21.0.13.1 zulu.tar.gz {str(dest)!r}\n"
                )
                res = subprocess.run(["/bin/zsh", "-c", harness], capture_output=True, text=True, timeout=30)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                out = subprocess.check_output(["/usr/bin/otool", "-l", str(dest / "lib/libjawt.dylib")], text=True)
                self.meta.inspect_macho_load_commands(out, "openjdk/21/lib/libjawt.dylib")
                self.assertNotIn("@loader_path/.", out)
                self.assertIn("@loader_path", out)
                self.assertEqual((dest / "lib/libjawt.dylib").stat().st_mode & 0o777, 0o444)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "Requires macOS clang")
    def test_build_ollama_cleanup_strips_build_tree_rpath_in_v1_and_v2(self):
        for label, script_text in (("v2", self.v2_script), ("v1", self.v1_script)):
            with self.subTest(runtime=label), tempfile.TemporaryDirectory(prefix="sb-ollama-test-") as td:
                tmp = Path(td)
                src_dir = tmp / "ollama-0.40.26"
                lib_dir = src_dir / "dist/darwin-amd64/lib/ollama"
                lib_dir.mkdir(parents=True)
                src_c = tmp / "ggml.c"
                src_c.write_text("int sb_ggml_ok(void) { return 1; }\n")
                plugin = lib_dir / "libggml-cpu-icelake.so"
                leaked = f"{src_dir}/build/darwin-amd64/llama-server-local/bin"
                self._compile_macho(src_c, plugin, dylib=True, rpaths=("@loader_path", leaked))
                body = _extract_shell_function(script_text, "build_ollama")
                # Extract the inline python cleaner inside build_ollama so we execute the exact code.
                m = re.search(
                    r"python3 - \"\$\{payload_dir\}/lib/ollama\" \"\$\{PWD\}\" <<'PY'\n(.*?)\nPY",
                    body,
                    re.S,
                )
                self.assertIsNotNone(m, f"Ollama RPATH cleaner missing in {label}")
                res = subprocess.run(
                    [sys.executable, "-", str(lib_dir), str(src_dir)],
                    input=m.group(1),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                out = subprocess.check_output(["/usr/bin/otool", "-l", str(plugin)], text=True)
                self.meta.inspect_macho_load_commands(out, "ollama/lib/ollama/libggml-cpu-icelake.so")
                self.assertNotIn("llama-server-local", out)
                self.assertIn("@loader_path", out)


if __name__ == "__main__":
    unittest.main()
