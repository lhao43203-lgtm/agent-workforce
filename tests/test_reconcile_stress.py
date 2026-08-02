import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce


class WorkforceReconcileTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.role = self.workforce.register_role(
            alias="operator",
            display_name="Operator",
            handbook={"duties": ["Operate safely"]},
            session_id="thread-old",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_reconcile_reseals_handoff_from_database_snapshot(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-old",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )
        self.workforce.request_rotation_continuation(
            session_id="thread-old", rotation_id=trigger["rotation_id"]
        )
        handoff = self.workforce.prepare_handoff(
            session_id="thread-old",
            rotation_id=trigger["rotation_id"],
        )
        Path(handoff["json_path"]).unlink()
        Path(handoff["markdown_path"]).unlink()
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE handoffs SET status = 'STAGING', content_hash = NULL, sealed_at = NULL WHERE rotation_id = ?",
                (trigger["rotation_id"],),
            )
            connection.execute(
                "UPDATE rotations SET status = 'PREPARING', handoff_hash = NULL WHERE rotation_id = ?",
                (trigger["rotation_id"],),
            )

        result = self.workforce.reconcile()

        self.assertIn(trigger["rotation_id"], result["sealed_handoffs"])
        self.assertTrue(Path(handoff["json_path"]).is_file())
        self.assertTrue(Path(handoff["markdown_path"]).is_file())
        self.assertEqual(self.workforce.doctor()["database_status"], "PASS")


class WorkforceGenerationStressTests(unittest.TestCase):
    def test_one_thousand_replacements_keep_role_stable_and_one_holder_active(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce = Workforce(Path(directory))
            try:
                workforce.initialize(mode="fallback")
                role = workforce.register_role(
                    alias="long-running",
                    display_name="Long Running",
                    handbook={"duties": ["Continue indefinitely"]},
                    session_id="thread-0",
                )
                employee_ids = {role["employee_id"]}

                for generation in range(1, 1001):
                    replacement = workforce.force_replace_for_test(
                        role["role_id"],
                        successor_session_id=f"thread-{generation}",
                        render_views=False,
                    )
                    employee_ids.add(replacement["active_employee_id"])
                workforce.render_views()

                status = workforce.role_status(role["role_id"])
                stats = workforce.generation_stats(role["role_id"])
                doctor = workforce.doctor()

                self.assertEqual(status["role_id"], role["role_id"])
                self.assertEqual(status["generation_no"], 1001)
                self.assertEqual(status["routing_epoch"], 1001)
                self.assertEqual(len(employee_ids), 1001)
                self.assertEqual(stats["total"], 1001)
                self.assertEqual(stats["active"], 1)
                self.assertEqual(stats["retired"], 1000)
                self.assertEqual(doctor["database_status"], "PASS")
                self.assertEqual(doctor["invariant_violations"], [])
            finally:
                workforce.close()


if __name__ == "__main__":
    unittest.main()
