from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_workforce.service as service_module
from agent_workforce.db import SCHEMA_VERSION
from agent_workforce.service import Workforce, WorkforceError


class OrganizationBootstrapRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.arguments = {
            "template_id": "enterprise-web-saas-14",
            "template_version": 1,
            "command_id": "bootstrap-recovery",
            "session_id": "thread-bootstrap-controller",
        }

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_sql_tail_failure_leaves_no_handbooks_and_preserves_agents(self):
        agents_path = self.project / "AGENTS.md"
        agents_path.write_text("# Existing project rules\n", encoding="utf-8")

        real_store = Workforce._store_organization_command

        def store_then_fail(*args, **kwargs):
            real_store(*args, **kwargs)
            raise RuntimeError("injected command-tail failure")

        with patch.object(
            Workforce, "_store_organization_command", side_effect=store_then_fail
        ):
            with self.assertRaisesRegex(RuntimeError, "command-tail"):
                self.workforce.organization_bootstrap(**self.arguments)

        connection = self.workforce.database.connection
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0], 0)
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM project_organization").fetchone()[0], 0
        )
        self.assertEqual(
            list((self.project / ".agent-workforce" / "handbooks").glob("role_*/v1.json")),
            [],
        )
        self.assertEqual(agents_path.read_text(encoding="utf-8"), "# Existing project rules\n")

    def test_nth_file_write_failure_is_completed_by_command_replay(self):
        real_write = service_module.atomic_write_text
        calls = 0

        def fail_third_write(path, text, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("injected third file write failure")
            return real_write(path, text, **kwargs)

        with patch.object(service_module, "atomic_write_text", side_effect=fail_third_write):
            with self.assertRaisesRegex(OSError, "third file write"):
                self.workforce.organization_bootstrap(**self.arguments)

        connection = self.workforce.database.connection
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0], 14)
        result = self.workforce.organization_bootstrap(**self.arguments)

        self.assertEqual(result["missing_roles"], 14)
        self.assertEqual(
            len(list((self.project / ".agent-workforce" / "handbooks").glob("role_*/v1.json"))),
            14,
        )
        self.assertIn(
            "agent-workforce:enterprise-policy:start",
            (self.project / "AGENTS.md").read_text(encoding="utf-8"),
        )
        self.assertIn(
            result["organization_id"],
            (
                self.project / ".agent-workforce" / "views" / "organization-status.md"
            ).read_text(encoding="utf-8"),
        )

    def test_replay_rebuilds_views_after_post_commit_render_failure(self):
        with patch.object(
            self.workforce,
            "render_views",
            side_effect=OSError("injected render failure"),
        ):
            with self.assertRaisesRegex(OSError, "render failure"):
                self.workforce.organization_bootstrap(**self.arguments)

        organization_id = self.workforce.organization_status()["organization_id"]
        stale_view = (
            self.project / ".agent-workforce" / "views" / "organization-status.md"
        ).read_text(encoding="utf-8")
        self.assertNotIn(organization_id, stale_view)

        replay = self.workforce.organization_bootstrap(**self.arguments)

        self.assertEqual(replay["organization_id"], organization_id)
        repaired_view = (
            self.project / ".agent-workforce" / "views" / "organization-status.md"
        ).read_text(encoding="utf-8")
        self.assertIn(organization_id, repaired_view)

    def test_schema_marker_failure_is_repaired_on_next_open(self):
        marker_path = self.project / ".agent-workforce" / "project.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["schema_version"] = SCHEMA_VERSION - 1
        marker_path.write_text(
            json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.workforce.close()

        real_write = service_module.atomic_write_text

        def fail_marker(path, text, **kwargs):
            if Path(path) == marker_path:
                raise OSError("injected marker replace failure")
            return real_write(path, text, **kwargs)

        with patch.object(service_module, "atomic_write_text", side_effect=fail_marker):
            with self.assertRaisesRegex(OSError, "marker replace"):
                Workforce(self.project)

        self.workforce = Workforce(self.project)
        repaired = json.loads(marker_path.read_text(encoding="utf-8"))
        self.assertEqual(repaired["schema_version"], SCHEMA_VERSION)
        self.assertEqual(self.workforce.database.current_schema_version(), SCHEMA_VERSION)

    def test_concurrent_agents_edit_is_never_overwritten(self):
        agents_path = self.project / "AGENTS.md"
        original = "# Existing project rules\n"
        concurrent = original + "\nUser changed this while bootstrap was committing.\n"
        agents_path.write_text(original, encoding="utf-8")
        real_store = Workforce._store_organization_command

        def store_then_edit(*args, **kwargs):
            real_store(*args, **kwargs)
            agents_path.write_text(concurrent, encoding="utf-8")

        with patch.object(
            Workforce, "_store_organization_command", side_effect=store_then_edit
        ):
            with self.assertRaises(WorkforceError) as failed:
                self.workforce.organization_bootstrap(**self.arguments)

        self.assertEqual(failed.exception.code, "AGENTS_POLICY_CONCURRENT_MODIFICATION")
        self.assertEqual(agents_path.read_text(encoding="utf-8"), concurrent)
        self.assertEqual(
            self.workforce.database.connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0],
            14,
        )

        with self.assertRaises(WorkforceError) as replay_blocked:
            self.workforce.organization_bootstrap(**self.arguments)
        self.assertEqual(
            replay_blocked.exception.code, "AGENTS_POLICY_CONCURRENT_MODIFICATION"
        )
        self.assertEqual(agents_path.read_text(encoding="utf-8"), concurrent)

        agents_path.write_text(original, encoding="utf-8")
        replay = self.workforce.organization_bootstrap(**self.arguments)
        self.assertIn(
            "agent-workforce:enterprise-policy:start",
            agents_path.read_text(encoding="utf-8"),
        )
        self.assertEqual(replay["missing_roles"], 14)

    def test_doctor_detects_and_reconcile_repairs_safe_derived_files(self):
        result = self.workforce.organization_bootstrap(**self.arguments)
        connection = self.workforce.database.connection
        handbook = connection.execute(
            """
            SELECT handbook.file_path
            FROM handbook_versions AS handbook
            JOIN organization_slots AS slot ON slot.role_id = handbook.role_id
            ORDER BY handbook.role_id LIMIT 1
            """
        ).fetchone()["file_path"]
        handbook_path = self.project / ".agent-workforce" / Path(*handbook.split("/"))
        handbook_path.unlink()
        (self.project / "AGENTS.md").unlink()
        organization_view = (
            self.project / ".agent-workforce" / "views" / "organization-status.md"
        )
        organization_view.write_text("# stale\n", encoding="utf-8")

        before = self.workforce.doctor()
        issue_codes = {issue["code"] for issue in before["organization_derived_file_issues"]}
        self.assertIn("ORGANIZATION_HANDBOOK_MISSING_OR_INVALID", issue_codes)
        self.assertIn("ORGANIZATION_AGENTS_POLICY_MISSING_OR_INVALID", issue_codes)
        self.assertIn("ORGANIZATION_VIEW_MISSING_OR_STALE", issue_codes)
        self.assertEqual(before["lifecycle_status"], "DEGRADED")

        reconciled = self.workforce.reconcile()

        self.assertEqual(reconciled["organization_derived_file_issues"], [])
        self.assertIn(handbook, reconciled["repaired_organization_files"])
        self.assertIn("AGENTS.md", reconciled["repaired_organization_files"])
        self.assertIn(
            "views/organization-status.md", reconciled["repaired_organization_files"]
        )
        self.assertTrue(handbook_path.is_file())
        self.assertIn(
            "agent-workforce:enterprise-policy:start",
            (self.project / "AGENTS.md").read_text(encoding="utf-8"),
        )
        self.assertIn(result["organization_id"], organization_view.read_text(encoding="utf-8"))
        self.assertEqual(self.workforce.doctor()["organization_derived_file_issues"], [])


if __name__ == "__main__":
    unittest.main()
