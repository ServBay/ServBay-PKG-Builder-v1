import importlib.util
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WafWebBuildersTests(unittest.TestCase):
    def test_caddy_builders_embed_coraza_v2_and_verify_waf_handler(self):
        for rel in ("runtime-v2/ci/build_caddy.sh", "runtime-v2/scripts/build_package.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("github.com/corazawaf/coraza-caddy/v2@v2.7.0", text, rel)
            self.assertIn("github.com/corazawaf/coraza-caddy/v2", text, rel)
            self.assertIn("http.handlers.waf", text, rel)

    def test_linux_and_macos_waf_pins_match_and_pass_syntax(self):
        linux_src = (ROOT / "runtime-v2/linux/source_recipes.sh").read_text(encoding="utf-8")
        macos_src = (ROOT / "runtime-v2/scripts/build_package.sh").read_text(encoding="utf-8")
        expected_tokens = (
            'WAF_YAJL_VERSION="2.1.0"',
            'WAF_YAJL_SHA256="3fb73364a5a30efe615046d07e6db9d09fd2b41c763c5f7d3bfb121cd5c5ac5a"',
            'WAF_MODSEC_V3_VERSION="3.0.18"',
            'WAF_MODSEC_V3_SHA256="971e764a456c5b8da431026cfc7bd879d972e25d446e199920722433bdf3f920"',
            'WAF_MODSEC_NGINX_VERSION="1.0.5"',
            'WAF_MODSEC_NGINX_SHA256="eb603f1e30c54121ce8eeb26c2d398e4d94f020a0a19cfbe77434fa95e22dd23"',
            'WAF_MODSEC_V2_VERSION="2.9.16"',
            'WAF_MODSEC_V2_SHA256="e0b798bbbeaf301dc1731e584cafb74305995eb5e161214a8837681c3a7ea698"',
            "ngx_http_modsecurity_module.so",
            "mod_security2.so",
        )
        for token in expected_tokens:
            self.assertIn(token, linux_src)
            self.assertIn(token, macos_src)
        self.assertIn("codesign --force --sign -", macos_src)

        for cmd in (
            ["bash", "-n", str(ROOT / "runtime-v2/ci/build_caddy.sh")],
            ["bash", "-n", str(ROOT / "runtime-v2/linux/source_recipes.sh")],
            ["/bin/zsh", "-n", str(ROOT / "runtime-v2/scripts/build_package.sh")],
        ):
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_windows_nginx_waf_repack_places_libmodsecurity_alongside_nginx_exe(self):
        bs = _load("waf_bs", "runtime/ci/build_state.py")
        pl = _load("waf_pl", "runtime/ci/package_layout.py")
        rv = _load("waf_rv", "runtime-windows/repack_v2.py")
        for arch in ("x64", "arm64"):
            rec = bs.clean_record({
                "runtime_version": "v2",
                "os": "windows",
                "kind": "package",
                "name": "nginx",
                "version": "1.31.11",
                "arch": arch,
                "build_revision": 0,
            })
            layout = pl.package_layout("nginx", "1.31.11", os="windows", arch=rec["arch"])
            mapping, defaults = rv._mapping(
                ["nginx.exe", "libModSecurity.dll", "conf/nginx.conf", "conf/mime.types"],
                layout,
                "1.31.11",
            )
            by_src = {row["source_path"]: row["target_path"] for row in mapping}
            self.assertEqual(by_src["nginx.exe"], "nginx/sbin/nginx.exe")
            self.assertEqual(by_src["libModSecurity.dll"], "nginx/sbin/libModSecurity.dll")
            self.assertEqual(by_src["conf/nginx.conf"], "nginx/share/defaults/conf/nginx.conf")
            self.assertEqual(len(defaults), 2)

    def test_windows_nginx_waf_workflows_use_shared_ps1_script(self):
        ps1 = (ROOT / "runtime-windows/build_nginx_waf.ps1").read_text(encoding="utf-8")
        self.assertIn("--add-module=$modsecNginxPosix", ps1)
        self.assertIn("libModSecurity.dll", ps1)
        for wf in (
            ".github/workflows/build-windows-v2-nginx.yml",
            ".github/workflows/build-windows-arm64-native.yml",
        ):
            text = (ROOT / wf).read_text(encoding="utf-8")
            self.assertIn("runtime-windows/build_nginx_waf.ps1", text, wf)


if __name__ == "__main__":
    unittest.main()
