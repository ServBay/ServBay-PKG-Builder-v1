import importlib.util
from pathlib import Path
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WindowsPhpV2UpdaterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.updater = _load("check_linux_win_arm64_updates", "runtime-v2/ci/check_linux_win_arm64_updates.py")

    def test_win_php_toolset_matrix(self):
        self.assertEqual(self.updater.win_php_toolset("8.2", "x64"), "vs16")
        self.assertEqual(self.updater.win_php_toolset("8.3", "x64"), "vs16")
        self.assertEqual(self.updater.win_php_toolset("8.4", "x64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.5", "x64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.6", "x64"), "vs18")
        self.assertEqual(self.updater.win_php_toolset("8.2", "arm64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.3", "arm64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.4", "arm64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.5", "arm64"), "vs17")
        self.assertEqual(self.updater.win_php_toolset("8.6", "arm64"), "vs18")

    def test_next_win_php_module_revision(self):
        rows = [
            {"hostVersion": "8.2", "buildRevision": 0},
            {"hostVersion": "8.6", "buildRevision": 0},
            {"hostVersion": "8.6", "buildRevision": 3},
        ]
        self.assertEqual(self.updater.next_win_php_module_revision("x86_64", "8.2", rows), 1)
        self.assertEqual(self.updater.next_win_php_module_revision("x86_64", "8.6", rows), 4)
        self.assertEqual(self.updater.next_win_php_module_revision("x86_64", "8.7", rows), 1)
        self.assertEqual(self.updater.next_win_php_module_revision("arm64", "8.2", rows), 1)
        self.assertEqual(self.updater.next_win_php_module_revision("arm64", "8.7", rows), 0)

    def test_find_php_portable_run_matches_fresh_run(self):
        runs = [
            {"id": 100, "run_attempt": 1, "head_sha": "a" * 40, "status": "completed", "conclusion": "success", "event": "workflow_dispatch"},
            {"id": 101, "run_attempt": 1, "head_sha": "b" * 40, "status": "completed", "conclusion": "success", "event": "workflow_dispatch"},
        ]
        artifacts = {
            100: [
                {"name": "php-build-artifacts-x64-nts", "expired": True, "size_in_bytes": 100, "workflow_run": {"id": 100, "head_sha": "a" * 40}},
                {"name": "extension-redis-8.4.29-x64-nts", "expired": False, "size_in_bytes": 100, "workflow_run": {"id": 100, "head_sha": "a" * 40}},
            ],
            101: [
                {"name": "php-build-artifacts-x64-nts", "expired": False, "size_in_bytes": 100, "workflow_run": {"id": 101, "head_sha": "b" * 40}},
                {"name": "extension-redis-8.4.29-x64-nts", "expired": False, "size_in_bytes": 100, "workflow_run": {"id": 101, "head_sha": "b" * 40}},
            ],
        }
        cache = {"runs": runs, "artifacts": artifacts}
        hit = self.updater.find_php_portable_run("8.4.29", "x64", cache)
        self.assertEqual(hit, {"id": 101, "run_attempt": 1, "head_sha": "b" * 40})
        self.assertIsNone(self.updater.find_php_portable_run("8.4.29", "arm64", cache))

    def test_dispatch_php_portable_build_stable_and_testing(self):
        calls = []
        with mock.patch.object(self.updater, "gh_dispatch", side_effect=lambda *a, **kw: calls.append(a)):
            self.updater.dispatch_php_portable_build("8.4.29", "arm64", True)
            self.updater.dispatch_php_portable_build("8.6.1RC1", "x64", True)
        self.assertEqual(calls[0][2]["version_type"], "stable")
        self.assertEqual(calls[0][2]["stable_version"], "8.4.29")
        self.assertEqual(calls[0][2]["arch"], "arm64")
        self.assertEqual(calls[1][2]["version_type"], "testing")
        self.assertEqual(calls[1][2]["testing_tag"], "php-8.6.1RC1")
        self.assertEqual(calls[1][2]["arch"], "x64")

    def test_workflows_export_module_17_and_pass_upstream_token(self):
        php_wf = (ROOT / ".github/workflows/build-windows-v2-php.yml").read_text(encoding="utf-8")
        self.assertIn("steps.php.outputs.module_17", php_wf)
        upd_wf = (ROOT / ".github/workflows/check-updates-v2-linux-win-arm64.yml").read_text(encoding="utf-8")
        self.assertIn("UPSTREAM_GH_TOKEN", upd_wf)


class ModulePipelineStaleBaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mp = _load("module_pipeline", "runtime-v2/ci/module_pipeline.py")

    def _sample_payload(self, base_version: str):
        sha = "0" * 64
        return {
            "status_code": 200,
            "data": {
                "packages": [
                    {
                        "name": "php",
                        "versions": [
                            {
                                "arch": "arm64",
                                "os": "macOS",
                                "runtimeVersion": "v2",
                                "majorVersion": "8.4",
                                "latestVersion": "8.4.27",
                                "hash": sha,
                                "fileName": "php-8.4.27.tar.gz",
                                "downloadUrl": "https://dl-v2.servbay.com/macOS/packages/arm64/php/php-8.4.27.tar.gz",
                                "packageManifest": {
                                    "schema_version": 2,
                                    "arch": "arm64",
                                    "minimum_os": "14.0",
                                    "base": {"version": base_version, "runtime_sha256": sha, "devlib_sha256": sha},
                                    "host": {
                                        "type": "php",
                                        "series": "8.4",
                                        "version": "8.4.27",
                                        "abi": {
                                            "module_api": 20240924,
                                            "zend_extension_api": 420240924,
                                            "extension_build": "API20240924,NTS",
                                            "zend_extension_build": "API420240924,NTS",
                                            "zts": False,
                                            "debug": False,
                                        },
                                    },
                                },
                            }
                        ],
                    }
                ]
            },
        }

    def test_catalog_host_requests_strict_vs_skip_stale(self):
        sha = "0" * 64
        base_215 = {"version": "2.1.5", "runtime_sha256": sha, "devlib_sha256": sha}
        payload = self._sample_payload("2.1.4")
        with self.assertRaisesRegex(ValueError, "identity/arch/base differs"):
            self.mp.catalog_host_requests(payload, "arm64", base_215)
        skipped = set()
        reqs = self.mp.catalog_host_requests(payload, "arm64", base_215, skipped_stale=skipped)
        self.assertEqual(reqs, [])
        self.assertEqual(skipped, {("php", "8.4", "arm64")})

        fresh_payload = self._sample_payload("2.1.5")
        skipped2 = set()
        reqs2 = self.mp.catalog_host_requests(fresh_payload, "arm64", base_215, skipped_stale=skipped2)
        self.assertEqual(len(reqs2), 1)
        self.assertEqual(skipped2, set())


if __name__ == "__main__":
    unittest.main()
