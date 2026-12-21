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

    def test_series_of_tracks_multi_series_mongodb_redis_ruby(self):
        self.assertEqual(self.updater.series_of("mongodb", "8.0.40"), "8.0")
        self.assertEqual(self.updater.series_of("redis", "8.10.5"), "8.10")
        self.assertEqual(self.updater.series_of("ruby", "3.3.14"), "3.3")
        self.assertIn("8.0", self.updater.ACTIVE_SERIES["mongodb"])
        self.assertIn("8.10", self.updater.ACTIVE_SERIES["redis"])
        self.assertIn("3.3", self.updater.ACTIVE_SERIES["ruby"])
        self.assertNotIn("5.6", self.updater.ACTIVE_SERIES["php"])
        self.assertNotIn("13", self.updater.ACTIVE_SERIES["postgresql"])
        self.assertIn("meilisearch", self.updater.LINUX_SOURCE_PACKAGES)
        self.assertIn("minio", self.updater.LINUX_SOURCE_PACKAGES)
        self.assertNotIn("meilisearch", self.updater.LINUX_PREBUILT_PACKAGES)
        self.assertNotIn("minio", self.updater.LINUX_PREBUILT_PACKAGES)

    def test_select_v2_update_allows_openjdk_3_to_4_part_patch(self):
        import sys, types
        sys.modules.setdefault("requests", types.ModuleType("requests"))
        # Minimal Version shim if packaging isn't installed locally
        try:
            import packaging.version  # noqa: F401
        except ImportError:
            pkg_mod = types.ModuleType("packaging")
            ver_mod = types.ModuleType("packaging.version")

            class _Version:
                def __init__(self, text):
                    self.text = text
                    self.release = tuple(int(p) for p in text.split("."))

                def __gt__(self, other):
                    a = self.release + (0,) * max(0, len(other.release) - len(self.release))
                    b = other.release + (0,) * max(0, len(self.release) - len(other.release))
                    return a > b

                def __le__(self, other):
                    return not (self > other)

                def __str__(self):
                    return self.text

            ver_mod.Version = _Version
            pkg_mod.version = ver_mod
            sys.modules["packaging"] = pkg_mod
            sys.modules["packaging.version"] = ver_mod

        sel = _load("select_v2_update", "runtime-windows/ci/select_v2_update.py")
        sha = "a" * 64
        v1 = [{
            "name": "openjdk",
            "versions": [{
                "os": "Windows", "runtimeVersion": "v1", "arch": "x64",
                "majorVersion": "11", "latestVersion": "11.0.33.1",
                "hash": sha, "downloadUrl": "https://dl.servbay.com/windows-packages/x64/openjdk/openjdk-11.0.33.1-windows-x64.7z",
            }],
        }]
        v2 = [{
            "name": "openjdk",
            "versions": [{
                "os": "Windows", "runtimeVersion": "v2", "arch": "x86_64",
                "majorVersion": "11", "latestVersion": "11.0.33",
                "hash": sha, "downloadUrl": "https://dl-v2.servbay.com/Windows/packages/x86_64/openjdk/openjdk-11.0.33-windows-x86_64.7z",
            }],
        }]
        pending = sel.select_update(v1, v2, package_name="openjdk", major="11")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["version"], "11.0.33.1")

        # 5-part Zulu tuple must still be rejected
        v1_five = [{
            "name": "openjdk",
            "versions": [{
                "os": "Windows", "runtimeVersion": "v1", "arch": "x64",
                "majorVersion": "17", "latestVersion": "17.0.21.0.3",
                "hash": sha, "downloadUrl": "https://dl.servbay.com/windows-packages/x64/openjdk/openjdk-17.0.21.0.3-windows-x64.7z",
            }],
        }]
        v2_three = [{
            "name": "openjdk",
            "versions": [{
                "os": "Windows", "runtimeVersion": "v2", "arch": "x86_64",
                "majorVersion": "17", "latestVersion": "17.0.21",
                "hash": sha, "downloadUrl": "https://dl-v2.servbay.com/Windows/packages/x86_64/openjdk/openjdk-17.0.21-windows-x86_64.7z",
            }],
        }]
        with self.assertRaisesRegex(ValueError, "OpenJDK version representations"):
            sel.select_update(v1_five, v2_three, package_name="openjdk", major="17")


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

    def test_resolve_auto_module_revisions_bumps_past_stale_base_and_reuses_fresh(self):
        sha = "1" * 64
        base_214 = {"version": "2.1.4", "runtime_sha256": sha, "devlib_sha256": sha}
        base_215 = {"version": "2.1.5", "runtime_sha256": "2" * 64, "devlib_sha256": "3" * 64}
        host_ctx = {
            "type": "php",
            "series": "8.2",
            "abi": {
                "module_api": 20220829,
                "zend_extension_api": 420220829,
                "extension_build": "API20220829,NTS",
                "zend_extension_build": "API420220829,NTS",
                "zts": False,
                "debug": False,
            },
        }
        rows = [{
            "runtime_version": "v2", "os": "macos", "kind": "php-extension",
            "name": "memcache", "recipe_name": "memcache", "version": "8.2",
            "build_revision": 0, "arch": "arm64", "host": host_ctx, "default": True,
        }]
        def _cat_entry(rev, base):
            return {
                "name": "php-ext", "extName": "memcache", "version": "8.2",
                "hostVersion": "8.2", "arch": "arm64", "os": "macOS",
                "runtimeVersion": "v2", "buildRevision": rev, "hash": sha,
                "downloadUrl": "https://dl-v2.servbay.com/macOS/extensions/arm64/php/8.2/memcache-8.2.tar.gz",
                "config": {
                    "module_manifest": {
                        "schema_version": 2,
                        "arch": "arm64",
                        "minimum_os": "14.0",
                        "base": base,
                        "source_name": "memcache",
                        "host": {**host_ctx, "version": "8.2.35", "package_sha256": sha},
                        "provides": ["memcache"],
                        "dependencies": [],
                        "config_files": [],
                        "files": [{
                            "scope": "host",
                            "archive_path": "memcache.so",
                            "install_path": "lib/php/extensions/no-debug-non-zts-20220829/memcache.so",
                            "sha256": sha,
                            "type": "file",
                            "mode": "0755",
                        }],
                    }
                },
            }
        # Stale 2.1.4 in catalog (r0..r2) + build-state (r4 build-ready) -> must bump to r5
        state = {
            "units": {
                "u1": {
                    "status": "build-ready",
                    "record": {
                        "runtime_version": "v2", "os": "macos", "kind": "php-extension",
                        "name": "memcache", "version": "8.2", "build_revision": 4,
                        "arch": "arm64", "host": host_ctx,
                    },
                }
            }
        }
        stale_catalog = [_cat_entry(0, base_214), _cat_entry(2, base_214)]
        self.mp._resolve_auto_module_revisions(rows, stale_catalog, base_215, "14.0", state=state)
        self.assertEqual(rows[0]["build_revision"], 5)

        # Once r5 is published on base 2.1.5, auto-resolve reuses r5 instead of bumping to r6
        rows[0]["build_revision"] = 0
        fresh_catalog = stale_catalog + [_cat_entry(5, base_215)]
        self.mp._resolve_auto_module_revisions(rows, fresh_catalog, base_215, "14.0", state=state)
        self.assertEqual(rows[0]["build_revision"], 5)

    def test_plan_reserved_modules_unpacks_github_state_store_sha_state_tuple(self):
        import json, tempfile
        sha = "1" * 64
        base_215 = {"version": "2.1.5", "runtime_sha256": "2" * 64, "devlib_sha256": "3" * 64}
        host_ctx = {
            "type": "php",
            "series": "8.2",
            "abi": {
                "module_api": 20220829,
                "zend_extension_api": 420220829,
                "extension_build": "API20220829,NTS",
                "zend_extension_build": "API420220829,NTS",
                "zts": False,
                "debug": False,
            },
        }
        host_req = {
            "origin": "catalog-host",
            "host": {**host_ctx, "version": "8.2.37", "package_sha256": sha},
            "arch": "arm64",
            "base": base_215,
            "minimum_os": "14.0",
            "filename": "php-8.2.37.tar.gz",
            "download_url": "https://dl-v2.servbay.com/macOS/packages/arm64/php/php-8.2.37.tar.gz",
        }
        state_dict = {
            "units": {
                "u1": {
                    "status": "build-ready",
                    "record": {
                        "runtime_version": "v2", "os": "macos", "kind": "php-extension",
                        "name": "memcache", "version": "8.2", "build_revision": 4,
                        "arch": "arm64", "host": host_ctx,
                    },
                }
            }
        }
        producer = {"commit": "a" * 40, "run_id": "12345", "run_attempt": 1}
        with tempfile.TemporaryDirectory() as tmp:
            cand_dir = Path(tmp) / "candidates"
            cand_dir.mkdir()
            with mock.patch.object(self.mp, "read_catalog", return_value={"status_code": 200, "data": {"extensions": []}}), \
                 mock.patch.object(self.mp._state, "github_state_store", return_value=(lambda: ("deadbeef" * 5, state_dict), None)), \
                 mock.patch.object(self.mp._state, "reserve_github", side_effect=lambda recs, *a, **kw: {"include": recs, "diagnostics": []}):
                plan, matrix, _, _ = self.mp.plan_reserved_modules(
                    str(cand_dir), json.dumps(host_req), "https://www.servbay.com/api/v1/extension",
                    producer, "ServBay/ServBay-PKG-Builder-v1", tmp, module_revision=0,
                )
        memcache = next(r for r in plan["include"] if r["name"] == "memcache")
        self.assertEqual(memcache["build_revision"], 5)
        self.assertTrue(any(r["name"] == "memcache" and r["build_revision"] == 5 for r in matrix["include"]))


class ModuleUpdaterGuardsTests(unittest.TestCase):
    def test_php71_swoole_is_pinned_to_4_5_11_even_when_pecl_claims_4_6_0_supports_7_1(self):
        import io, json, sys, tarfile, types
        if "requests" not in sys.modules:
            req_mod = types.ModuleType("requests")
            req_mod.RequestException = Exception
            sys.modules["requests"] = req_mod
        upd = _load("update_modules", "runtime-v2/ci/update_modules.py")
        profile = json.loads((ROOT / "runtime-v2/config/modules.json").read_text(encoding="utf-8"))
        self.assertEqual(profile["hosts"]["php"]["7.1"]["swoole"], "4.5.11")

        mini_profile = {
            "schema_version": 1,
            "recipes": {
                "swoole": {
                    "name": "swoole",
                    "kind": "php-extension",
                    "discovery": {"type": "pecl", "package": "swoole"},
                }
            },
            "hosts": {"php": {"7.1": {"swoole": "4.5.11"}}},
        }
        allreleases_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<a xmlns="http://pear.php.net/dtd/rest.allreleases">'
            b'<r><v>4.6.0</v><s>stable</s></r>'
            b'<r><v>4.5.11</v><s>stable</s></r>'
            b'</a>'
        )
        buf = io.BytesIO()
        pkg_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<package version="2.0">'
            b'<version><release>4.6.0</release></version>'
            b'<dependencies><required><php><min>7.1.0</min></php></required></dependencies>'
            b'</package>'
        )
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo("package.xml")
            info.size = len(pkg_xml)
            tf.addfile(info, io.BytesIO(pkg_xml))
        fake_tgz = buf.getvalue()

        def fake_fetch(url):
            if url.endswith("allreleases.xml"):
                return allreleases_xml
            if url.endswith("swoole-4.6.0.tgz"):
                return fake_tgz
            raise AssertionError(f"Unexpected URL: {url}")

        updated, changes, _, _ = upd.refresh_modules(mini_profile, {"7.1": "7.1.33.2"}, fake_fetch)
        self.assertEqual(updated["hosts"]["php"]["7.1"]["swoole"], "4.5.11")
        self.assertEqual(changes, [])

    def test_php80_scws_patch_exists_and_is_wired(self):
        patch_path = ROOT / "runtime-v2/patch/php8.0/scws.patch"
        self.assertTrue(patch_path.is_file())
        self.assertIn("arginfo_scws_any", patch_path.read_text(encoding="utf-8"))
        build_sh = (ROOT / "runtime-v2/scripts/build_package.sh").read_text(encoding="utf-8")
        self.assertIn("${PATCH_DIR}/php8.0/scws.patch", build_sh)
        linux_wf = (ROOT / ".github/workflows/build-linux-v2-modules.yml").read_text(encoding="utf-8")
        self.assertIn("/work/runtime-v2/patch/php8.0/scws.patch", linux_wf)

    def test_php86_apcu_legacy_patch_is_gated_to_5_1_line(self):
        build_sh = (ROOT / "runtime-v2/scripts/build_package.sh").read_text(encoding="utf-8")
        self.assertIn('elif [[ "$mod_version" == 5.1.* ]]; then\n                _apply_single_patch "${PATCH_DIR}/php8.6/apcu.patch"', build_sh)
        linux_wf = (ROOT / ".github/workflows/build-linux-v2-modules.yml").read_text(encoding="utf-8")
        self.assertIn('elif [[ "${MOD_VERSION}" == 5.1.* ]]; then\n                      patch -p0 < /work/runtime-v2/patch/php8.6/apcu.patch', linux_wf)

    def test_macos_pg_module_toolchain_omits_brew_boost_and_pgrouting_stages_headers(self):
        macos_wf = (ROOT / ".github/workflows/build-macos.yml").read_text(encoding="utf-8")
        self.assertNotIn("mod_pkgs+=(bison boost)", macos_wf)
        self.assertIn("mod_pkgs+=(bison)", macos_wf)
        self.assertIn('[ "$PKG" = "mono" ]', macos_wf)
        build_sh = (ROOT / "runtime-v2/scripts/build_package.sh").read_text(encoding="utf-8")
        self.assertIn("boost-${boost_ver}-b2-nodocs.tar.xz", build_sh)
        self.assertIn("BoostConfig.cmake", build_sh)


if __name__ == "__main__":
    unittest.main()
