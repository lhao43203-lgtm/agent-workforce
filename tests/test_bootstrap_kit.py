from __future__ import annotations

import json
import unittest
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SKILL = "$agent-workforce:manage-agent-workforce"
LEGACY_SKILL = "$manage-agent-workforce"


class BootstrapKitTests(unittest.TestCase):
    def test_portable_guide_installs_and_verifies_the_personal_plugin(self):
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(encoding="utf-8-sig")

        self.assertIn("codex plugin add agent-workforce@personal --json", guide)
        self.assertIn("codex plugin list", guide)
        self.assertIn(CANONICAL_SKILL, guide)

    def test_user_facing_prompts_use_the_namespaced_skill_name(self):
        paths = [
            PLUGIN_ROOT / ".codex-plugin" / "plugin.json",
            PLUGIN_ROOT / "README.md",
            PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt",
            PLUGIN_ROOT / "portable" / "NEW_PROJECT_AGENTS.md",
            PLUGIN_ROOT
            / "skills"
            / "manage-agent-workforce"
            / "agents"
            / "openai.yaml",
            PLUGIN_ROOT / "scripts" / "agent_workforce" / "coordinator.py",
            PLUGIN_ROOT / "scripts" / "agent_workforce" / "hooks.py",
        ]

        for path in paths:
            with self.subTest(path=path):
                text = path.read_text(encoding="utf-8-sig")
                self.assertIn(CANONICAL_SKILL, text)
                self.assertNotIn(LEGACY_SKILL, text)

    def test_release_and_portable_chinese_are_valid_utf8(self):
        manifest = json.loads(
            (PLUGIN_ROOT / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        agents = (PLUGIN_ROOT / "portable" / "NEW_PROJECT_AGENTS.md").read_text(
            encoding="utf-8"
        )

        self.assertEqual(manifest["version"], "0.1.1")
        self.assertIn("本项目使用", agents)
        self.assertIn(CANONICAL_SKILL, agents)


if __name__ == "__main__":
    unittest.main()
