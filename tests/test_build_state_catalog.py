import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime" / "ci"))
import build_state


def _pkg(name, version, arch="arm64", rev=0):
    return {
        "runtime_version": "v2",
        "os": "macos",
        "kind": "package",
        "name": name,
        "version": version,
        "arch": arch,
        "build_revision": rev,
        "build_type": "prebuilt",
    }


class BuildStateCatalogFilterTests(unittest.TestCase):
    def test_active_only_excludes_superseded_historical_packages(self):
        old_rec = _pkg("adminer", "6.2.0")
        new_rec = _pkg("adminer", "6.3.2")
        state = {
            "schema_version": 1,
            "units": {
                build_state.identity(old_rec): {
                    "record": build_state.clean_record(old_rec),
                    "status": "discovered",
                    "consecutive_failures": 0,
                }
            },
        }
        planned = build_state.plan_pending(state, [new_rec], active_only=True)
        self.assertEqual([("adminer", "6.3.2")], [(r["name"], r["version"]) for r in planned["include"]])
        self.assertEqual([build_state.identity(old_rec)], planned["skipped_superseded"])

        # Default behavior (active_only=False) stays backward-compatible
        compat = build_state.plan_pending(state, [new_rec])
        self.assertEqual(2, len(compat["include"]))

    def test_live_packages_skips_r0_but_preserves_explicit_revision_gt_0(self):
        live_r0 = _pkg("adminer", "6.3.2", "arm64", rev=0)
        live_r1 = _pkg("adminer", "6.3.2", "arm64", rev=1)
        fresh_r0 = _pkg("nginx", "1.31.12", "arm64", rev=0)
        already_in_state = _pkg("bun", "1.4.5", "arm64", rev=0)
        state = {
            "schema_version": 1,
            "units": {
                build_state.identity(already_in_state): {
                    "record": build_state.clean_record(already_in_state),
                    "status": "discovered",
                    "consecutive_failures": 0,
                }
            },
        }
        live = {("adminer", "6.3.2", "arm64"), ("bun", "1.4.5", "arm64")}
        planned = build_state.plan_pending(
            state,
            [live_r0, live_r1, fresh_r0, already_in_state],
            active_only=True,
            live_packages=live,
        )
        got = {(r["name"], r["version"], r["build_revision"]) for r in planned["include"]}
        self.assertEqual({("adminer", "6.3.2", 1), ("nginx", "1.31.12", 0)}, got)
        self.assertEqual([build_state.identity(already_in_state)], planned["skipped_live"])
        # Brand-new already-live r0 is not inserted into build-state.json as discovered
        self.assertNotIn(build_state.identity(live_r0), planned["state"]["units"])

    def test_fetch_live_catalog_packages_parses_and_fails_open(self):
        def fake_fetch(url):
            arch = "arm64" if "cpu_arch=arm64" in url else "x86_64"
            return {
                "data": {
                    "packages": [
                        {
                            "name": "adminer",
                            "versions": [
                                {"latestVersion": "6.3.2", "historyVersions": [{"version": "6.2.0"}]}
                            ],
                        }
                    ]
                }
            }

        live = build_state.fetch_live_catalog_packages(
            "https://www.servbay.com/api/v1/package", fetch_json=fake_fetch
        )
        self.assertIn(("adminer", "6.3.2", "arm64"), live)
        self.assertIn(("adminer", "6.2.0", "x86_64"), live)

        def failing_fetch(url):
            raise RuntimeError("network down")

        self.assertIsNone(
            build_state.fetch_live_catalog_packages(
                "https://www.servbay.com/api/v1/package", fetch_json=failing_fetch
            )
        )


if __name__ == "__main__":
    unittest.main()
