"""Portability guards for the CVE-2026-109618/109619 backports.

The patches are applied to PHP's C sources on every platform. MSVC compiles
them as C, where `true` and `false` are not keywords, so a mitigation written
as `|| true` builds on macOS and fails on Windows with

    ext\\session\\session.c(2966): error C2065: 'true': undeclared identifier
"""

import hashlib
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH_ROOT = ROOT / "runtime/patch"
V2_PATCH_ROOT = ROOT / "runtime-v2/patch"
BACKPORTS_JSON = ROOT / "runtime-v2/config/php-backports.json"

# Boolean literals used as expressions, not as part of an identifier.
LITERAL_EXPRESSION = re.compile(r"(\|\||&&)\s*(true|false)\b|\b(true|false)\s*(\|\||&&)")


class CvePatchPortabilityTests(unittest.TestCase):
    def test_patches_exist(self):
        patches_v1 = sorted(PATCH_ROOT.glob("php*/cve-2026-109618-109619.patch"))
        self.assertGreaterEqual(len(patches_v1), 9, patches_v1)
        patches_v2_dot2 = sorted(V2_PATCH_ROOT.glob("php*/cve-2026-security-backport-2.patch"))
        patches_v1_dot2 = sorted(PATCH_ROOT.glob("php*/cve-2026-security-backport-2.patch"))
        self.assertEqual(len(patches_v2_dot2), 11, patches_v2_dot2)
        self.assertEqual(len(patches_v1_dot2), 11, patches_v1_dot2)

    def test_added_code_avoids_cpp_only_boolean_literals(self):
        offenders = []
        candidates = (
            sorted(PATCH_ROOT.glob("php*/cve-2026-109618-109619.patch"))
            + sorted(PATCH_ROOT.glob("php*/cve-2026-security-backport-2.patch"))
            + sorted(V2_PATCH_ROOT.glob("php*/cve-2026-security-backport-2.patch"))
        )
        for patch in candidates:
            for number, line in enumerate(patch.read_text().splitlines(), 1):
                if not line.startswith("+") or line.startswith("+++"):
                    continue
                if LITERAL_EXPRESSION.search(line):
                    offenders.append(f"{patch.relative_to(ROOT)}:{number}: {line}")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_php_backports_manifest_matches_patch_hashes(self):
        data = json.loads(BACKPORTS_JSON.read_text(encoding="utf-8"))
        releases = data["releases"]
        self.assertEqual(len(releases), 22)
        for version, entry in releases.items():
            patch_path = V2_PATCH_ROOT / entry["patch"]
            self.assertTrue(patch_path.is_file(), f"missing patch for {version}: {patch_path}")
            actual = hashlib.sha256(patch_path.read_bytes()).hexdigest()
            self.assertEqual(actual, entry["patch_sha256"], f"sha256 mismatch for {version}")
            if version.endswith(".2"):
                v1_copy = PATCH_ROOT / entry["patch"]
                self.assertTrue(v1_copy.is_file(), f"missing runtime/patch copy for {version}")
                self.assertEqual(v1_copy.read_bytes(), patch_path.read_bytes(), f"v1/v2 drift for {version}")

    def test_dot2_patches_preserve_c_brace_balance(self):
        unbalanced = []
        for patch in sorted(V2_PATCH_ROOT.glob("php*/cve-2026-security-backport-2.patch")):
            cur = None
            deltas = {}
            for line in patch.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("+++ b/"):
                    cur = line[6:]
                    deltas.setdefault(cur, 0)
                elif cur and cur.endswith((".c", ".h")):
                    if line.startswith("+") and not line.startswith("+++"):
                        deltas[cur] += line[1:].count("{") - line[1:].count("}")
                    elif line.startswith("-") and not line.startswith("---"):
                        deltas[cur] -= line[1:].count("{") - line[1:].count("}")
            for rel, delta in deltas.items():
                if delta != 0:
                    unbalanced.append(f"{patch.relative_to(ROOT)} -> {rel}: brace delta {delta:+d}")
        self.assertEqual(unbalanced, [], "\n".join(unbalanced))


if __name__ == "__main__":
    unittest.main()
