from __future__ import annotations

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


class EnterpriseTemplateContractTests(unittest.TestCase):
    def test_template_is_canonical_complete_and_stably_hashed(self):
        repository = TemplateRepository.default()

        first = repository.load("enterprise-web-saas-14", 1)
        second = repository.load("enterprise-web-saas-14", 1)

        self.assertEqual(first.template_hash, second.template_hash)
        self.assertEqual(first.template_hash, EXPECTED_V1_HASH)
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

    def test_template_list_and_show_are_read_only_public_contracts(self):
        repository = TemplateRepository.default()

        listed = repository.list_templates()
        shown = repository.show("enterprise-web-saas-14", 1)

        self.assertEqual(
            listed,
            [
                {
                    "template_id": "enterprise-web-saas-14",
                    "versions": [1],
                    "latest_version": 1,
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
