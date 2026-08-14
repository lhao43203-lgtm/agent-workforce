from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from scripts.build_portable import (
    PortableBuildError,
    V030_REQUIRED_PATHS,
    V040_REQUIRED_PATHS,
    _required_paths,
    build_portable,
    tracked_portable_files,
)


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
GIT_BROKER_PATH = "scripts/agent_workforce/git_broker.py"


class PortableBuildTests(unittest.TestCase):
    def test_v050_invalid_release_inventory_uses_current_version_label(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            integrity = root / ".codex-plugin" / "release-integrity.json"
            integrity.parent.mkdir(parents=True)
            integrity.write_text('{"files": []}\n', encoding="utf-8")

            with self.assertRaisesRegex(
                PortableBuildError,
                "v0.5 release integrity file inventory is invalid",
            ):
                _required_paths(root, {"version": "0.5.11"})

    def test_v050_portable_inventory_requires_git_broker(self):
        required = _required_paths(PLUGIN_ROOT, {"version": "0.5.11"})

        self.assertIn(GIT_BROKER_PATH, V040_REQUIRED_PATHS)
        self.assertIn(GIT_BROKER_PATH, required)

    def test_direct_entry_does_not_execute_adjacent_json_before_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "agent-workforce"
            shutil.copytree(
                PLUGIN_ROOT,
                root,
                ignore=shutil.ignore_patterns(
                    ".git",
                    ".agent-workforce",
                    "__pycache__",
                    ".pytest_cache",
                    ".coverage",
                ),
            )
            integrity_path = root / ".codex-plugin" / "release-integrity.json"
            integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
            integrity["files"] = {
                relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
                for relative in integrity["files"]
            }
            integrity_path.write_text(
                json.dumps(integrity, sort_keys=True),
                encoding="utf-8",
            )
            marker = Path(directory) / "portable-json-marker.txt"
            (root / "scripts" / "json.py").write_text(
                f"open({str(marker)!r}, 'w').write('executed')\n"
                "raise RuntimeError('portable adjacent json shadow executed')\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["git", "init", "--quiet"],
                cwd=root,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "portable-test@example.invalid"],
                cwd=root,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Portable Test"],
                cwd=root,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "add", "--all"],
                cwd=root,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "commit", "--quiet", "-m", "fixture"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            completed = subprocess.run(
                [
                    sys.executable,
                    str(root / "scripts" / "build_portable.py"),
                    "--allow-dirty",
                    "--output-dir",
                    str(Path(directory) / "output"),
                ],
                cwd=root,
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertFalse(marker.exists(), completed.stdout + completed.stderr)

    def test_tracked_portable_files_exclude_source_only_tests_and_tasks(self):
        files = tracked_portable_files(PLUGIN_ROOT)

        self.assertFalse(
            any(path == "tests" or path.startswith("tests/") for path in files)
        )
        self.assertFalse(
            any(path == "tasks" or path.startswith("tasks/") for path in files)
        )

    def test_build_rejects_extra_executable_namespace_file(self):
        files = tracked_portable_files(PLUGIN_ROOT)
        with tempfile.TemporaryDirectory() as directory:
            copied_root = Path(directory) / "agent-workforce"
            shutil.copytree(
                PLUGIN_ROOT,
                copied_root,
                ignore=shutil.ignore_patterns(
                    ".git",
                    ".agent-workforce",
                    "__pycache__",
                    ".pytest_cache",
                    ".coverage",
                ),
            )
            extra = copied_root / "scripts" / "json.py"
            extra.write_text("raise RuntimeError('must not ship')\n", encoding="utf-8")

            with self.assertRaisesRegex(
                RuntimeError, "Unexpected v0.5 namespace file"
            ):
                build_portable(
                    copied_root,
                    Path(directory) / "output",
                    revision="abcdef0",
                    relative_files=files,
                )

    def test_build_rejects_source_changed_after_validation_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "agent-workforce"
            root.mkdir()
            readme = root / "README.md"
            readme.write_text("validated\n", encoding="utf-8")
            (root / "START_HERE_NEW_DEVICE.txt").write_text(
                "start here\n", encoding="utf-8"
            )

            def mutate_during_validation(_root):
                readme.write_text("changed after snapshot\n", encoding="utf-8")
                return {"version": "0.3.0"}

            with (
                mock.patch(
                    "scripts.build_portable._validate_portable_source",
                    side_effect=mutate_during_validation,
                ),
                mock.patch(
                    "scripts.build_portable._required_paths",
                    return_value=set(),
                ),
                self.assertRaisesRegex(RuntimeError, "changed after validation"),
            ):
                build_portable(
                    root,
                    Path(directory) / "output",
                    revision="abcdef0",
                    relative_files=["README.md", "START_HERE_NEW_DEVICE.txt"],
                )

    def test_archive_manifest_hashes_the_exact_bytes_written_to_each_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "agent-workforce"
            root.mkdir()
            readme = root / "README.md"
            readme.write_text("original\n", encoding="utf-8")
            (root / "START_HERE_NEW_DEVICE.txt").write_text(
                "start here\n", encoding="utf-8"
            )
            from scripts import build_portable as portable_module

            real_sha256 = portable_module._sha256

            def mutate_before_live_source_hash(path):
                path = Path(path)
                if path == readme:
                    readme.write_text("mutated after archive write\n", encoding="utf-8")
                return real_sha256(path)

            with (
                mock.patch(
                    "scripts.build_portable._validate_portable_source",
                    return_value={"version": "0.3.0"},
                ),
                mock.patch(
                    "scripts.build_portable._required_paths",
                    return_value=set(),
                ),
                mock.patch(
                    "scripts.build_portable._sha256",
                    side_effect=mutate_before_live_source_hash,
                ),
            ):
                built = build_portable(
                    root,
                    Path(directory) / "output",
                    revision="abcdef0",
                    relative_files=["README.md", "START_HERE_NEW_DEVICE.txt"],
                )

            with zipfile.ZipFile(built["archive"]) as archive:
                expected = {
                    line.split("  ", 1)[1]: line.split("  ", 1)[0]
                    for line in archive.read(
                        "agent-workforce/PORTABLE-MANIFEST.sha256"
                    ).decode("ascii").splitlines()
                }
                for member, digest in expected.items():
                    self.assertEqual(
                        hashlib.sha256(archive.read(member)).hexdigest(),
                        digest,
                    )

    def test_build_rejects_noncanonical_and_colliding_member_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "agent-workforce"
            root.mkdir()
            (root / "README.md").write_text("portable\n", encoding="utf-8")
            cases = (
                ["README.md", "./README.md"],
                ["README.md", "README.md"],
                ["README.md", "readme.md"],
                [r"scripts/foo\bar.py"],
                ["C:payload.py"],
                ["README.md\x00payload"],
            )
            for relative_files in cases:
                with self.subTest(relative_files=relative_files):
                    with (
                        mock.patch(
                            "scripts.build_portable._validate_portable_source",
                            return_value={"version": "0.3.0"},
                        ),
                        mock.patch(
                            "scripts.build_portable._required_paths",
                            return_value=set(),
                        ),
                        self.assertRaisesRegex(RuntimeError, "[Pp]ortable path|member name"),
                    ):
                        build_portable(
                            root,
                            Path(directory) / "output",
                            revision="abcdef0",
                            relative_files=relative_files,
                        )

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
            self.assertEqual(first["file_count"], len(files) + 1)
            with zipfile.ZipFile(first["archive"]) as archive:
                names = archive.namelist()
                self.assertTrue(names)
                self.assertTrue(all(name.startswith("agent-workforce/") for name in names))
                self.assertIn("agent-workforce/PORTABLE-MANIFEST.sha256", names)
                self.assertEqual(
                    archive.read("agent-workforce/.gitattributes"),
                    b"* text=auto eol=lf\n",
                )
                manifest_lines = archive.read(
                    "agent-workforce/PORTABLE-MANIFEST.sha256"
                ).decode("utf-8").splitlines()
                manifest_paths = {line.split("  ", 1)[1] for line in manifest_lines}
                self.assertEqual(
                    manifest_paths,
                    set(names) - {"agent-workforce/PORTABLE-MANIFEST.sha256"},
                )
                self.assertIn(
                    "agent-workforce/templates/enterprise-web-saas-14/v1.json", names
                )
                self.assertIn(
                    "agent-workforce/templates/enterprise-web-saas-14/v2.json", names
                )
                self.assertIn(
                    "agent-workforce/templates/enterprise-web-saas-14/v3.json", names
                )
                self.assertIn(
                    "agent-workforce/skills/orchestrate-workforce-skills/SKILL.md", names
                )
                self.assertIn(
                    "agent-workforce/.codex-plugin/release-integrity.json", names
                )
                self.assertIn(f"agent-workforce/{GIT_BROKER_PATH}", names)
                for relative in V030_REQUIRED_PATHS:
                    self.assertIn(f"agent-workforce/{relative}", names)
                for relative in V040_REQUIRED_PATHS:
                    self.assertIn(f"agent-workforce/{relative}", names)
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

    def test_build_fails_closed_when_a_v030_integrity_file_is_omitted(self):
        files = tracked_portable_files(PLUGIN_ROOT)
        omitted = "resources/graphify/graphify-lock.json"
        self.assertIn(omitted, files)
        with tempfile.TemporaryDirectory() as output_dir:
            with self.assertRaisesRegex(RuntimeError, "missing required files"):
                build_portable(
                    PLUGIN_ROOT,
                    output_dir,
                    revision="abcdef0",
                    relative_files=[path for path in files if path != omitted],
                )

    def test_build_fails_closed_when_core_runtime_is_omitted(self):
        files = tracked_portable_files(PLUGIN_ROOT)
        omitted = "scripts/agent_workforce/service.py"
        self.assertIn(omitted, files)
        with tempfile.TemporaryDirectory() as output_dir:
            with self.assertRaisesRegex(RuntimeError, "missing required files"):
                build_portable(
                    PLUGIN_ROOT,
                    output_dir,
                    revision="abcdef0",
                    relative_files=[path for path in files if path != omitted],
                )

    def test_build_fails_closed_when_git_broker_is_omitted(self):
        files = sorted(V040_REQUIRED_PATHS)
        self.assertIn(GIT_BROKER_PATH, files)
        with tempfile.TemporaryDirectory() as output_dir:
            with (
                mock.patch(
                    "scripts.build_portable._validate_portable_source",
                    return_value={"version": "0.5.11"},
                ),
                self.assertRaises(PortableBuildError) as raised,
            ):
                build_portable(
                    PLUGIN_ROOT,
                    output_dir,
                    revision="abcdef0",
                    relative_files=[
                        path for path in files if path != GIT_BROKER_PATH
                    ],
                )

        self.assertIn("missing required files", str(raised.exception))
        self.assertIn(GIT_BROKER_PATH, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
