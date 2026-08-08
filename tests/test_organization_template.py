from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.db import SCHEMA_VERSION
from agent_workforce.service import Workforce, WorkforceError

class OrganizationBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_schema_9_and_bootstrap_create_vacant_slots_without_fake_employees(self):
        result = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-enterprise-v1",
            session_id="thread-organization-controller",
        )
        replay = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-enterprise-v1",
            session_id="thread-organization-controller",
        )

        self.assertEqual(SCHEMA_VERSION, 9)
        self.assertEqual(
            {key: value for key, value in result.items() if key != "session_capability"},
            {key: value for key, value in replay.items() if key != "session_capability"},
        )
        self.assertIn("session_capability", result)
        self.assertNotIn("session_capability", replay)
        self.assertRegex(result["organization_id"], r"^org_[0-9a-f]{32}$")
        self.assertEqual(result["template_hash"], self.workforce.organization_status()["template_hash"])
        self.assertEqual(result["missing_roles"], 14)
        connection = self.workforce.database.connection
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0], 14)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM organization_slots").fetchone()[0], 14)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM employees").fetchone()[0], 0)
        self.assertEqual(
            {row[0] for row in connection.execute("SELECT status FROM roles")}, {"PAUSED"}
        )
        self.assertEqual(
            {row[0] for row in connection.execute("SELECT role_id FROM roles")},
            {row[0] for row in connection.execute("SELECT role_id FROM organization_slots")},
        )
        self.assertEqual(
            len(list((self.project / ".agent-workforce" / "handbooks").glob("role_*/v1.json"))),
            14,
        )
        agents = (self.project / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("agent-workforce:enterprise-policy:start", agents)
        self.assertIn("共享工作树最多并行三个", agents)
        view = (
            self.project / ".agent-workforce" / "views" / "organization-status.md"
        ).read_text(encoding="utf-8")
        self.assertIn("# Organization Status", view)
        self.assertIn("frontend-engineer", view)
        self.assertIn("MISSING", view)

        delivery_handbook = json.loads(
            connection.execute(
                """
                SELECT handbook.body_json
                FROM handbook_versions AS handbook
                JOIN roles AS role ON role.role_id = handbook.role_id
                WHERE role.alias = 'delivery-manager' AND handbook.version = 1
                """
            ).fetchone()[0]
        )
        self.assertNotIn(
            "organization_role_count",
            delivery_handbook["template_provenance"],
        )
        self.assertIn("十四个岗位", delivery_handbook["mission"])

    def test_v2_bootstrap_renders_the_effective_fifteen_role_delivery_handbook(self):
        self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=2,
            command_id="bootstrap-enterprise-v2-handbook",
            session_id="thread-organization-controller",
        )

        delivery_handbook = json.loads(
            self.workforce.database.connection.execute(
                """
                SELECT handbook.body_json
                FROM handbook_versions AS handbook
                JOIN roles AS role ON role.role_id = handbook.role_id
                WHERE role.alias = 'delivery-manager' AND handbook.version = 1
                """
            ).fetchone()[0]
        )
        self.assertEqual(
            delivery_handbook["template_provenance"]["organization_role_count"],
            15,
        )
        self.assertIn("十五个岗位", delivery_handbook["mission"])
        self.assertNotIn("十四个岗位", delivery_handbook["mission"])

    def test_template_project_blocks_ordinary_registration_and_changed_replay(self):
        self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-enterprise-v1",
            session_id="thread-controller",
        )

        with self.assertRaises(WorkforceError) as ordinary:
            self.workforce.register_role(
                alias="extra-role",
                display_name="Extra Role",
                handbook={"duties": ["Bypass the template"]},
                session_id="thread-extra",
            )
        with self.assertRaises(WorkforceError) as changed:
            self.workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id="bootstrap-enterprise-v1",
                session_id="thread-different-controller",
            )

        self.assertEqual(ordinary.exception.code, "ORGANIZATION_TEMPLATE_ENFORCED")
        self.assertEqual(changed.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_bootstrap_requires_an_unbound_empty_project(self):
        self.workforce.register_role(
            alias="legacy-builder",
            display_name="Legacy Builder",
            handbook={"duties": ["Keep legacy behavior"]},
            session_id="thread-bound",
        )

        with self.assertRaises(WorkforceError) as nonempty:
            self.workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id="bootstrap-nonempty",
                session_id="thread-controller",
            )
        with self.assertRaises(WorkforceError) as bound:
            self.workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id="bootstrap-bound",
                session_id="thread-bound",
            )

        self.assertEqual(nonempty.exception.code, "ORGANIZATION_NOT_EMPTY")
        self.assertEqual(bound.exception.code, "SESSION_ALREADY_BOUND")


if __name__ == "__main__":
    unittest.main()
