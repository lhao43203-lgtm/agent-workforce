import json
import tempfile
import unittest
from pathlib import Path

from publish_plugin import PublishError, publish, verify_mirror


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


if __name__ == "__main__":
    unittest.main()
