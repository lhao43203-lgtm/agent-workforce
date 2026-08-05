from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce import db as db_module
from agent_workforce.db import Database, SCHEMA_VERSION
from agent_workforce.service import Workforce


NOW = "2026-08-05T00:00:00+00:00"


class SchemaMigrationAtomicityTests(unittest.TestCase):
    def test_initialize_rolls_back_all_ddl_when_schema_script_fails_midway(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Database(Path(temporary) / "workforce.sqlite3")
            broken_schema = """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            CREATE TABLE must_be_rolled_back (value TEXT);
            INSERT INTO table_that_does_not_exist(value) VALUES ('fail');
            """
            with mock.patch.object(db_module, "SCHEMA", broken_schema):
                with self.assertRaises(sqlite3.OperationalError):
                    database.initialize(NOW)

            tables = {
                row[0]
                for row in database.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertNotIn("must_be_rolled_back", tables)
            self.assertNotIn("schema_migrations", tables)
            self.assertEqual(database.current_schema_version(), 0)
            database.close()

    def test_schema8_marker_migrates_to_schema9_without_data_loss(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "workforce.sqlite3"
            database = Database(path)
            database.initialize(NOW)
            database.connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (8, ?)",
                (NOW,),
            )
            database.connection.execute(
                "DELETE FROM schema_migrations WHERE version = ?", (SCHEMA_VERSION,)
            )
            database.connection.execute(
                "INSERT INTO project_settings(key, value_json, updated_at) VALUES ('sentinel', '1', ?)",
                (NOW,),
            )
            database.close()

            migrated = Database(path)
            self.assertEqual(migrated.migrate(NOW), 8)
            self.assertEqual(migrated.current_schema_version(), 9)
            self.assertEqual(
                migrated.connection.execute(
                    "SELECT value_json FROM project_settings WHERE key = 'sentinel'"
                ).fetchone()[0],
                "1",
            )
            self.assertEqual(migrated.integrity()["foreign_key_violations"], [])
            migrated.close()


class OrganizationRelationshipGuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.project = Path(self.temporary.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-schema-guard",
            session_id="organization-controller",
        )
        self.connection = self.workforce._db().connection
        self.organization_id = self.connection.execute(
            "SELECT organization_id FROM project_organization WHERE singleton_id = 1"
        ).fetchone()[0]

    def tearDown(self):
        self.workforce.close()
        self.temporary.cleanup()

    def role_id(self, alias: str) -> str:
        return self.connection.execute(
            "SELECT role_id FROM roles WHERE alias = ?", (alias,)
        ).fetchone()[0]

    def slot_id(self, alias: str) -> str:
        return self.connection.execute(
            "SELECT slot_id FROM organization_slots WHERE alias = ?", (alias,)
        ).fetchone()[0]

    def insert_employee(self, alias: str, suffix: str) -> str:
        employee_id = f"emp_guard_{suffix}"
        self.connection.execute(
            """
            INSERT INTO employees(
                employee_id, role_id, generation_no, attempt_no, kind, status,
                routing_epoch, compaction_count, created_at, updated_at
            ) VALUES (?, ?, 1, 1, 'ROOT', 'PROVISIONING', 1, 0, ?, ?)
            """,
            (employee_id, self.role_id(alias), NOW, NOW),
        )
        return employee_id

    def insert_session(self, employee_id: str, suffix: str) -> str:
        session_id = f"session_guard_{suffix}"
        self.connection.execute(
            """
            INSERT INTO employee_sessions(
                session_id, employee_id, endpoint_kind, status, created_at, updated_at
            ) VALUES (?, ?, 'ROOT', 'STARTING', ?, ?)
            """,
            (session_id, employee_id, NOW, NOW),
        )
        return session_id

    def test_organization_pointers_cannot_target_unrelated_rows(self):
        invalid_updates = (
            "UPDATE organizations SET current_organization_version = 99",
            "UPDATE organizations SET ownership_revision = 99",
            "UPDATE organizations SET pending_upgrade_id = 'upgrade_missing'",
        )
        for statement in invalid_updates:
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(statement)

        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                DELETE FROM organization_versions
                WHERE organization_id = ? AND organization_version = 1
                """,
                (self.organization_id,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                UPDATE organization_versions SET organization_version = 2
                WHERE organization_id = ? AND organization_version = 1
                """,
                (self.organization_id,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                DELETE FROM organization_ownership_policies
                WHERE organization_id = ? AND revision = 1
                """,
                (self.organization_id,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                UPDATE organization_ownership_policies SET revision = 2
                WHERE organization_id = ? AND revision = 1
                """,
                (self.organization_id,),
            )

    def test_slot_and_onboarding_job_reject_cross_role_relationships(self):
        product_slot = self.slot_id("product-manager")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE organization_slots SET alias = 'wrong-alias' WHERE slot_id = ?",
                (product_slot,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE organization_slots SET status = 'ACTIVE' WHERE slot_id = ?",
                (product_slot,),
            )

        wrong_employee = self.insert_employee("backend-engineer", "wrong_role")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE organization_slots SET current_employee_id = ? WHERE slot_id = ?",
                (wrong_employee, product_slot),
            )

        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE organization_onboarding_jobs SET batch_no = 2 WHERE slot_id = ?",
                (product_slot,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE organization_slots SET batch_no = 2 WHERE slot_id = ?",
                (product_slot,),
            )

        product_employee = self.insert_employee("product-manager", "product")
        wrong_session = self.insert_session(wrong_employee, "wrong_employee")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = 'PROVISIONING', candidate_employee_id = ?,
                    candidate_session_id = ?
                WHERE slot_id = ?
                """,
                (product_employee, wrong_session, product_slot),
            )

        product_session = self.insert_session(product_employee, "product")
        self.connection.execute(
            """
            UPDATE organization_onboarding_jobs
            SET status = 'PROVISIONING', candidate_employee_id = ?, candidate_session_id = ?
            WHERE slot_id = ?
            """,
            (product_employee, product_session, product_slot),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE employee_sessions SET employee_id = ? WHERE session_id = ?",
                (wrong_employee, product_session),
            )

    def test_approval_requires_the_acked_recipient_employee_and_stays_valid(self):
        architect = self.insert_employee("solution-architect", "architect")
        platform = self.insert_employee("platform-engineer", "platform")
        security = self.insert_employee("security-engineer", "security")
        architect_role = self.role_id("solution-architect")
        platform_role = self.role_id("platform-engineer")

        self.connection.execute(
            """
            INSERT INTO messages(
                message_id, sender_role_id, sender_employee_id, recipient_role_id,
                body, payload_hash, idempotency_key, status, created_at, updated_at
            ) VALUES ('msg_guard', ?, ?, ?, '{}', 'hash', 'guard', 'QUEUED', ?, ?)
            """,
            (architect_role, architect, platform_role, NOW, NOW),
        )
        self.connection.execute(
            """
            INSERT INTO message_deliveries(
                message_id, recipient_role_id, status, attempt_count, updated_at
            ) VALUES ('msg_guard', ?, 'QUEUED', 0, ?)
            """,
            (platform_role, NOW),
        )
        approval_sql = """
            INSERT INTO organization_approval_evidence(
                approval_id, organization_id, approval_kind, request_id, target_hash,
                message_id, approver_role_id, approver_employee_id, evidence_json, created_at
            ) VALUES (?, ?, 'OWNERSHIP', 'request', 'target', 'msg_guard', ?, ?, '[]', ?)
        """
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                approval_sql,
                ("approval_not_acked", self.organization_id, platform_role, platform, NOW),
            )

        self.connection.execute(
            "UPDATE messages SET status = 'ACKED' WHERE message_id = 'msg_guard'"
        )
        self.connection.execute(
            """
            UPDATE message_deliveries
            SET status = 'ACKED', leased_employee_id = ?
            WHERE message_id = 'msg_guard' AND recipient_role_id = ?
            """,
            (platform, platform_role),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                approval_sql,
                ("approval_wrong_employee", self.organization_id, platform_role, security, NOW),
            )

        self.connection.execute(
            approval_sql,
            ("approval_valid", self.organization_id, platform_role, platform, NOW),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "UPDATE messages SET status = 'DELIVERED' WHERE message_id = 'msg_guard'"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                DELETE FROM message_deliveries
                WHERE message_id = 'msg_guard' AND recipient_role_id = ?
                """,
                (platform_role,),
            )


if __name__ == "__main__":
    unittest.main()
