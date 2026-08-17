from __future__ import annotations

import json
import unittest
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_SKILL = "$agent-workforce:manage-agent-workforce"
ORCHESTRATOR_SKILL = "$agent-workforce:orchestrate-workforce-skills"
LEGACY_SKILL = "$manage-agent-workforce"


class BootstrapKitTests(unittest.TestCase):
    def test_portable_guide_installs_and_verifies_the_personal_plugin(self):
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(encoding="utf-8-sig")

        self.assertIn("python scripts\\install_personal_marketplace.py", guide)
        self.assertIn("codex plugin add agent-workforce@personal --json", guide)
        self.assertIn("codex plugin list", guide)
        self.assertIn(CANONICAL_SKILL, guide)
        self.assertIn(ORCHESTRATOR_SKILL, guide)
        self.assertIn("enterprise-web-saas-14", guide)
        self.assertIn("version 2", guide)
        self.assertIn("organization bootstrap", guide)
        self.assertIn("15 个永久岗位", guide)
        self.assertIn("不要自动安装任何可选依赖", guide)

    def test_new_device_prompt_defaults_to_v3_and_requires_optional_approval(self):
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(encoding="utf-8-sig")

        expected = """请完整读取 START_HERE_NEW_DEVICE.txt。
安装并校验 Agent Workforce 0.5.14。
在当前项目执行 init、doctor，并 bootstrap
enterprise-web-saas-14 version 3。
不要自动安装任何可选依赖，先报告需要我批准的项目。"""
        self.assertIn(expected, guide)
        self.assertIn("$agent-workforce:orchestrate-workforce-skills", guide)
        self.assertIn("Graphify", guide)
        self.assertIn("version 1 和 version 2 模板保持不可变兼容", guide)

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

        self.assertEqual(manifest["version"], "0.5.14")
        self.assertIn("本项目使用", agents)
        self.assertIn("企业工程规范", agents)
        self.assertIn(CANONICAL_SKILL, agents)

    def test_enterprise_onboarding_and_schema8_upgrade_are_documented(self):
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(encoding="utf-8-sig")
        readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")

        for text in (guide, readme):
            self.assertIn("enterprise-web-saas-14", text)
            self.assertIn("schema 8", text)
            self.assertIn("0.1.1", text)
            self.assertIn("0.3.0", text)
            self.assertIn("role claim-template", text)
            self.assertIn("AGENT_WORKFORCE_SESSION_CAPABILITY", text)
        self.assertIn("controller session capability", guide)
        self.assertIn("controller `session_capability`", readme)

    def test_bilingual_readmes_explain_the_user_value_and_limits(self):
        english = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
        chinese = (PLUGIN_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

        self.assertIn("[简体中文](README.zh-CN.md)", english)
        self.assertIn("What is it for?", english)
        self.assertIn("[English](README.md)", chinese)
        for text in (english, chinese):
            self.assertIn("role_id", text)
            self.assertIn("employee_id", text)
            self.assertIn("enterprise-web-saas-14", text)
            self.assertIn("$agent-workforce:manage-agent-workforce", text)
            self.assertIn("$agent-workforce:orchestrate-workforce-skills", text)
            self.assertIn("version 3", text)
            self.assertIn("1000", text)
        self.assertIn("有什么用", chinese)
        self.assertIn("不是什么", chinese)

    def test_v040_grill_provenance_and_execution_checkpoint_are_documented(self):
        english = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
        chinese = (PLUGIN_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(
            encoding="utf-8-sig"
        )
        pinned_commit = "84fdeffd12f2ee307994d1eb6feb48173b6e0502"

        for text in (english, chinese):
            self.assertIn("grill-me", text)
            self.assertIn("grilling", text)
            self.assertIn(pinned_commit, text)
            self.assertIn("MIT", text)
            self.assertIn("implementation-contract SHA-256", text)
            self.assertIn("clientThreadId", text)
            self.assertIn("PENDING", text)
        self.assertIn("provenance-only", english)
        self.assertIn("非活动", chinese)
        self.assertIn("grill-me/provenance.json", guide)
        self.assertIn("grill-me/LICENSE.txt", guide)

    def test_v040_portable_project_policy_defaults_to_exact_v3_runtime(self):
        policy = (PLUGIN_ROOT / "portable" / "NEW_PROJECT_AGENTS.md").read_text(
            encoding="utf-8"
        )

        self.assertIn("version 3", policy)
        self.assertIn("--version 3", policy)
        self.assertNotIn("--version 2", policy)
        self.assertIn("gpt-5.6-sol", policy)
        self.assertIn("ultra", policy)
        self.assertIn("execute-sol-luna-work", policy)
        self.assertIn("frontend-engineer", policy)
        self.assertIn("site-reliability-engineer", policy)
        self.assertIn("fixed-snapshot", policy)
        self.assertIn("每轮只问一个", policy)
        self.assertIn("PENDING", policy)
        self.assertIn("不得回退", policy)
        self.assertIn("version 1 和 version 2", policy)

    def test_v050_portable_policy_requires_git_baseline_and_real_review_evidence(self):
        policy = (PLUGIN_ROOT / "portable" / "NEW_PROJECT_AGENTS.md").read_text(
            encoding="utf-8"
        )

        for required in (
            "manage-agent-workforce` 与 `$agent-workforce:execute-sol-luna-work",
            "干净、已提交、命名分支 Git 基线",
            "BLOCKED",
            "共享项目根同一时刻最多一个 active code-writer task",
            "rollback receipt",
            "dependency manifest",
            "referenced symbols and APIs",
            "git diff --check",
            "skipped tests",
            "Agent 或 Luna 的文字声明不算证据",
            "git clean",
            "git reset --hard",
        ):
            self.assertIn(required, policy)
        self.assertNotIn("非 Git、跨所有权", policy)

    def test_v040_protocol_examples_and_ownership_scope_are_current(self):
        protocol = (
            PLUGIN_ROOT
            / "skills"
            / "manage-agent-workforce"
            / "references"
            / "organization-protocol.md"
        ).read_text(encoding="utf-8")
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(
            encoding="utf-8-sig"
        )

        self.assertNotIn('"template_version":2', protocol)
        self.assertIn('"template_version":3', protocol)
        self.assertNotIn("version 2 的 ownership 未 FINAL", guide)
        self.assertIn("version 2 或 version 3 的 ownership 未 FINAL", guide)
        self.assertNotIn("exact-path restore", protocol)
        for forbidden in (
            "git clean",
            "git reset --hard",
            "whole-tree checkout/restore",
            "reflog expiration",
            "prune",
        ):
            self.assertIn(forbidden, protocol)
        self.assertIn("task branch", protocol)
        self.assertIn("git revert", protocol)

    def test_v050_user_guides_describe_current_release_and_skill_injection(self):
        english = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
        architecture = (
            PLUGIN_ROOT
            / "skills"
            / "manage-agent-workforce"
            / "references"
            / "architecture.md"
        ).read_text(encoding="utf-8")
        guide = (PLUGIN_ROOT / "START_HERE_NEW_DEVICE.txt").read_text(
            encoding="utf-8-sig"
        )

        self.assertIn("Version 0.5 remains", english)
        self.assertNotIn("Version 0.4 remains", english)
        self.assertIn("v0.5 limits", architecture)
        self.assertNotIn("v0.4 limits", architecture)
        self.assertIn(
            "$agent-workforce:manage-agent-workforce + "
            "$agent-workforce:execute-sol-luna-work",
            guide,
        )
        self.assertIn(
            "$agent-workforce:manage-agent-workforce + "
            "$agent-workforce:orchestrate-workforce-skills",
            guide,
        )

    def test_manage_skill_routes_capability_orchestration_to_its_sibling(self):
        manage = (
            PLUGIN_ROOT / "skills" / "manage-agent-workforce" / "SKILL.md"
        ).read_text(encoding="utf-8")

        self.assertIn("engineering-orchestrator", manage)
        self.assertIn(ORCHESTRATOR_SKILL, manage)
        self.assertIn("Graphify", manage)
        self.assertIn("durable task", manage)
        self.assertIn("role_id", manage)

    def test_repository_has_mit_license(self):
        license_text = (PLUGIN_ROOT / "LICENSE").read_text(encoding="utf-8")
        english = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
        chinese = (PLUGIN_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

        self.assertTrue(license_text.startswith("MIT License\n"))
        self.assertIn("Copyright (c) 2026 lhao43203-lgtm", license_text)
        self.assertIn("[MIT License](LICENSE)", english)
        self.assertIn("[MIT License](LICENSE)", chinese)

    def test_integrity_critical_text_is_normalized_across_devices(self):
        attributes = (PLUGIN_ROOT / ".gitattributes").read_bytes()

        self.assertEqual(attributes, b"* text=auto eol=lf\n")


if __name__ == "__main__":
    unittest.main()
