from __future__ import annotations

import hashlib
import unittest

from agent_workforce.organization import TemplateRepository


EXPECTED_ALIASES = {
    "product-manager",
    "delivery-manager",
    "solution-architect",
    "security-engineer",
    "platform-engineer",
    "compliance-auditor",
    "product-designer",
    "frontend-engineer",
    "backend-engineer",
    "data-engineer",
    "qa-automation-engineer",
    "site-reliability-engineer",
    "release-manager",
    "technical-writer",
}
EXPECTED_V1_HASH = "77e2e51de495074d3bb556b4c0e3e39f5eab5015cf44288fdac7bd2abdf9d5e4"
EXPECTED_V1_FILE_HASH = "9072461acb425099695773497bfd55bc2880f0619961c4638d159e634a14de71"
EXPECTED_V1_ALIASES = [
    "product-manager",
    "delivery-manager",
    "solution-architect",
    "security-engineer",
    "platform-engineer",
    "compliance-auditor",
    "product-designer",
    "frontend-engineer",
    "backend-engineer",
    "data-engineer",
    "qa-automation-engineer",
    "site-reliability-engineer",
    "release-manager",
    "technical-writer",
]


class EnterpriseTemplateContractTests(unittest.TestCase):
    def test_template_is_canonical_complete_and_stably_hashed(self):
        repository = TemplateRepository.default()

        first = repository.load("enterprise-web-saas-14", 1)
        second = repository.load("enterprise-web-saas-14", 1)

        self.assertEqual(first.template_hash, second.template_hash)
        self.assertEqual(first.template_hash, EXPECTED_V1_HASH)
        self.assertEqual(
            hashlib.sha256(first.path.read_bytes()).hexdigest(), EXPECTED_V1_FILE_HASH
        )
        self.assertRegex(first.template_hash, r"^[0-9a-f]{64}$")
        self.assertEqual(first.snapshot["template_id"], "enterprise-web-saas-14")
        self.assertEqual(first.snapshot["version"], 1)
        self.assertEqual(
            {role["alias"] for role in first.snapshot["roles"]}, EXPECTED_ALIASES
        )
        self.assertEqual(len(first.snapshot["roles"]), 14)
        self.assertEqual(
            [batch["aliases"] for batch in first.snapshot["batches"]],
            [
                [
                    "product-manager",
                    "delivery-manager",
                    "solution-architect",
                    "security-engineer",
                    "platform-engineer",
                    "compliance-auditor",
                ],
                [
                    "product-designer",
                    "frontend-engineer",
                    "backend-engineer",
                    "data-engineer",
                ],
                [
                    "qa-automation-engineer",
                    "site-reliability-engineer",
                    "release-manager",
                    "technical-writer",
                ],
            ],
        )
        raw = first.path.read_text(encoding="utf-8")
        self.assertIn("多租户", raw)
        self.assertIn("生产发布", raw)
        self.assertEqual(len(first.snapshot["default_ownership"]), 14)
        self.assertEqual(
            set(first.snapshot["quality_gates"]),
            {"qa", "security", "platform", "reliability", "compliance", "docs"},
        )

    def test_v2_appends_the_orchestrator_without_changing_v1_roles(self):
        repository = TemplateRepository.default()

        v1 = repository.load("enterprise-web-saas-14", 1)
        v2 = repository.load("enterprise-web-saas-14", 2)

        self.assertEqual(v2.snapshot["template_id"], "enterprise-web-saas-14")
        self.assertEqual(v2.snapshot["version"], 2)
        self.assertEqual(v2.snapshot["roles"][:14], v1.snapshot["roles"])
        self.assertEqual(
            [role["alias"] for role in v2.snapshot["roles"]],
            EXPECTED_V1_ALIASES + ["engineering-orchestrator"],
        )
        orchestrator = v2.snapshot["roles"][-1]
        self.assertEqual(orchestrator["display_name"], "研发编排师")
        self.assertEqual(orchestrator["batch"], 1)
        self.assertEqual(
            orchestrator["write_scopes"],
            [
                "写入 capabilities/** 下的需求编排草稿、工作流和 Skill 建议。",
                "写入 graphify-out/** 下的本地项目地图及其状态资料。",
            ],
        )
        self.assertEqual(orchestrator["quality_gates"], [])
        self.assertEqual(
            [len(batch["aliases"]) for batch in v2.snapshot["batches"]], [7, 4, 4]
        )
        flattened = [
            alias for batch in v2.snapshot["batches"] for alias in batch["aliases"]
        ]
        self.assertEqual(len(flattened), 15)
        self.assertEqual(
            set(flattened), set(EXPECTED_V1_ALIASES) | {"engineering-orchestrator"}
        )
        self.assertEqual(len(set(flattened)), len(flattened))
        self.assertEqual(
            next(
                entry
                for entry in v2.snapshot["default_ownership"]
                if entry["owner_role"] == "engineering-orchestrator"
            ),
            {
                "owner_role": "engineering-orchestrator",
                "paths": ["capabilities/**", "graphify-out/**"],
            },
        )
        self.assertNotIn(
            "engineering-orchestrator",
            {gate["owner_role"] for gate in v2.snapshot["quality_gates"].values()},
        )

    def test_template_list_and_show_are_read_only_public_contracts(self):
        repository = TemplateRepository.default()

        listed = repository.list_templates()
        shown = repository.show("enterprise-web-saas-14", 1)

        self.assertEqual(
            listed,
            [
                {
                    "template_id": "enterprise-web-saas-14",
                    "versions": [1, 2, 3],
                    "latest_version": 3,
                }
            ],
        )
        self.assertEqual(
            shown["template_hash"],
            repository.load("enterprise-web-saas-14", 1).template_hash,
        )
        self.assertEqual(shown["snapshot"]["roles"][0]["alias"], "product-manager")


if __name__ == "__main__":
    unittest.main()
