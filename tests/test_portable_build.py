from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.build_portable import build_portable, tracked_portable_files


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class PortableBuildTests(unittest.TestCase):
    def test_build_is_deterministic_single_rooted_and_contains_enterprise_template(self):
        files = tracked_portable_files(PLUGIN_ROOT)
        with tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir:
            first = build_portable(
                PLUGIN_ROOT, first_dir, revision="abcdef0", relative_files=files
            )
            second = build_portable(
                PLUGIN_ROOT, second_dir, revision="abcdef0", relative_files=files
            )

            self.assertEqual(first["sha256"], second["sha256"])
            self.assertEqual(first["file_count"], len(files))
            with zipfile.ZipFile(first["archive"]) as archive:
                names = archive.namelist()
                self.assertTrue(names)
                self.assertTrue(all(name.startswith("agent-workforce/") for name in names))
                self.assertIn(
                    "agent-workforce/templates/enterprise-web-saas-14/v1.json", names
                )
                self.assertIn(
                    "agent-workforce/scripts/install_personal_marketplace.py", names
                )
                self.assertIn("agent-workforce/LICENSE", names)
                self.assertIn("agent-workforce/README.zh-CN.md", names)
                self.assertIn(
                    "MIT License",
                    archive.read("agent-workforce/LICENSE").decode("utf-8"),
                )
                self.assertNotIn("agent-workforce/.git/config", names)
                self.assertTrue(
                    archive.read("agent-workforce/START_HERE_NEW_DEVICE.txt").decode("utf-8")
                )


if __name__ == "__main__":
    unittest.main()
