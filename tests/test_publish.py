import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import publish_plugin
from publish_plugin import PublishError, publish, verify_mirror


class SimulatedProcessExit(BaseException):
    pass


class SafePublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source = self.root / "source" / "agent-workforce"
        self.allowed = self.root / "personal-plugins"
        self.target = self.allowed / "agent-workforce"
        (self.source / ".codex-plugin").mkdir(parents=True)
        (self.source / "skills" / "manage-agent-workforce").mkdir(parents=True)
        (self.source / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"name": "agent-workforce", "version": "0.1.0"}),
            encoding="utf-8",
        )
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: durable workforce\n---\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_initial_publish_writes_hash_manifest_and_verifies(self):
        result = publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(result["plugin_name"], "agent-workforce")
        self.assertTrue((self.target / ".publish-manifest.json").is_file())
        self.assertTrue(verify_mirror(self.target)["valid"])

    def test_update_refuses_modified_or_unmanaged_mirror_files(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        managed = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        managed.chmod(0o666)
        managed.write_text("locally modified", encoding="utf-8")
        with self.assertRaises(PublishError) as modified:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(modified.exception.code, "MIRROR_MODIFIED")

        managed.write_text(
            "---\nname: manage-agent-workforce\ndescription: durable workforce\n---\n",
            encoding="utf-8",
        )
        unmanaged = self.target / "local-note.txt"
        unmanaged.write_text("do not overwrite", encoding="utf-8")
        with self.assertRaises(PublishError) as extra:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(extra.exception.code, "UNMANAGED_FILES")

    def test_target_must_stay_under_explicit_allowed_parent(self):
        with self.assertRaises(PublishError) as escaped:
            publish(
                self.source,
                self.root / "elsewhere" / "agent-workforce",
                allowed_parent=self.allowed,
            )
        self.assertEqual(escaped.exception.code, "UNSAFE_TARGET")

    def test_ignored_source_names_are_still_unmanaged_when_added_to_the_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        hidden = self.target / "__pycache__" / "user-important.txt"
        hidden.parent.mkdir()
        hidden.write_text("must not be discarded", encoding="utf-8")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")
        self.assertTrue(hidden.is_file())

    def test_nested_publish_manifest_name_is_still_unmanaged(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        nested_manifest = self.target / "notes" / ".publish-manifest.json"
        nested_manifest.parent.mkdir()
        nested_manifest.write_text("user-owned", encoding="utf-8")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")
        self.assertTrue(nested_manifest.is_file())

    def test_final_hash_failure_restores_the_previous_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        skill = self.source / "skills" / "manage-agent-workforce" / "SKILL.md"
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        skill.write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        target_checks = 0
        verify_without_recovery = publish_plugin._verify_mirror_no_recovery

        def fail_second_target_verification(path):
            nonlocal target_checks
            result = verify_without_recovery(path)
            if Path(path).resolve() == self.target.resolve():
                target_checks += 1
                if target_checks == 2:
                    return {"valid": False, "problems": ["injected final hash failure"]}
            return result

        with mock.patch(
            "publish_plugin._verify_mirror_no_recovery",
            side_effect=fail_second_target_verification,
        ):
            with self.assertRaises(PublishError) as raised:
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_VERIFICATION_FAILED")
        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertTrue(verify_mirror(self.target)["valid"])
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_read_only_failure_restores_the_previous_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        skill = self.source / "skills" / "manage-agent-workforce" / "SKILL.md"
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        skill.write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        set_files_read_only = publish_plugin._set_files_read_only

        def fail_after_setting_files_read_only(path):
            set_files_read_only(path)
            raise OSError("injected read-only failure")

        with mock.patch(
            "publish_plugin._set_files_read_only",
            side_effect=fail_after_setting_files_read_only,
        ):
            with self.assertRaises(OSError):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertTrue(verify_mirror(self.target)["valid"])
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_verify_restores_old_mirror_after_backup_swap_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_backup(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path == self.target.resolve(strict=False)
                and destination_path.parent == self.allowed.resolve()
                and destination_path.name.startswith("agent-workforce.backup-")
            ):
                raise SimulatedProcessExit("after target to backup")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_backup):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_publish_recovers_interrupted_swap_before_republishing(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_backup(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path == self.target.resolve(strict=False)
                and destination_path.parent == self.allowed.resolve()
                and destination_path.name.startswith("agent-workforce.backup-")
            ):
                raise SimulatedProcessExit("after target to backup")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_backup):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        plugin_manifest = self.source / ".codex-plugin" / "plugin.json"
        plugin_manifest.write_text("not json", encoding="utf-8")
        with self.assertRaises(PublishError) as invalid_source:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(invalid_source.exception.code, "INVALID_PLUGIN")
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"durable workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

        plugin_manifest.write_text(
            json.dumps({"name": "agent-workforce", "version": "0.1.0"}),
            encoding="utf-8",
        )
        result = publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue(result["verified"])
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_verify_completes_new_mirror_after_install_swap_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_install(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path.name.startswith(".agent-workforce.stage-")
                and destination_path == self.target.resolve(strict=False)
            ):
                raise SimulatedProcessExit("after stage to target")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_install):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

    def test_next_verify_finishes_read_only_phase_after_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )

        with mock.patch(
            "publish_plugin._set_files_read_only",
            side_effect=SimulatedProcessExit("before read-only completion"),
        ):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

    def test_recovery_rejects_untrusted_journal_paths(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        outside = self.root / "must-not-move"
        outside.mkdir()
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": "../must-not-move",
                    "phase": "NEW_INSTALLED",
                    "had_target": True,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_JOURNAL_INVALID")
        self.assertTrue(outside.is_dir())

    def test_forged_initial_publish_journal_does_not_delete_unmanaged_target(self):
        self.target.mkdir(parents=True)
        unmanaged = self.target / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": "a" * 32,
                    "phase": "NEW_INSTALLED",
                    "had_target": False,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(journal.is_file())

    def test_forged_journal_does_not_replace_unmanaged_target_with_backup(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        operation_id = "b" * 32
        backup = self.allowed / f"agent-workforce.backup-{operation_id}"
        self.target.replace(backup)
        self.target.mkdir()
        unmanaged = self.target / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": operation_id,
                    "phase": "NEW_INSTALLED",
                    "had_target": True,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(backup.is_dir())
        self.assertTrue(journal.is_file())

    def test_forged_journal_does_not_clean_unproven_stage(self):
        operation_id = "c" * 32
        stage = self.allowed / f".agent-workforce.stage-{operation_id}"
        stage.mkdir(parents=True)
        unmanaged = stage / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": operation_id,
                    "phase": "PREPARED",
                    "had_target": False,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(journal.is_file())


if __name__ == "__main__":
    unittest.main()
