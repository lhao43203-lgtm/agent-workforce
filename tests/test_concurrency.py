from __future__ import annotations

import json
import multiprocessing
import queue
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from typing import Any, Callable


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = str(PLUGIN_ROOT / "scripts")
if SCRIPTS_ROOT not in sys.path:
    sys.path.insert(0, SCRIPTS_ROOT)

from agent_workforce.service import Workforce, WorkforceError  # noqa: E402


PROCESS_COUNT = 32
WORKER_TIMEOUT_SECONDS = 60.0


def _record_same_thirty_first_compaction(
    project_root: str,
    session_id: str,
    start_event: Any,
    output_queue: Any,
) -> None:
    """Module-level worker so the target remains picklable under Windows spawn."""

    workforce: Workforce | None = None
    try:
        if not start_event.wait(WORKER_TIMEOUT_SECONDS):
            raise TimeoutError("start gate was not released")
        workforce = Workforce(Path(project_root))
        result = workforce.record_compaction(
            session_id=session_id,
            source_item_id="compact-31-shared",
            trigger="auto",
        )
        output_queue.put({"ok": True, "result": result})
    except Exception as exc:  # pragma: no cover - failure payload is asserted by parent
        output_queue.put(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        if workforce is not None:
            workforce.close()


def _receive_same_message(
    project_root: str,
    session_id: str,
    start_event: Any,
    output_queue: Any,
) -> None:
    """Compete for one queued delivery from independently opened connections."""

    workforce: Workforce | None = None
    try:
        if not start_event.wait(WORKER_TIMEOUT_SECONDS):
            raise TimeoutError("start gate was not released")
        workforce = Workforce(Path(project_root))
        messages = workforce.receive_messages(session_id=session_id, limit=1)
        output_queue.put(
            {
                "ok": True,
                "message_ids": [message["message_id"] for message in messages],
                "attempt_tokens": [message["attempt_token"] for message in messages],
            }
        )
    except Exception as exc:  # pragma: no cover - failure payload is asserted by parent
        output_queue.put(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        if workforce is not None:
            workforce.close()


def _prepare_same_handoff(
    project_root: str,
    session_id: str,
    start_event: Any,
    output_queue: Any,
    rotation_id: str,
) -> None:
    """Prepare and seal one rotation from many independent connections."""

    workforce: Workforce | None = None
    try:
        if not start_event.wait(WORKER_TIMEOUT_SECONDS):
            raise TimeoutError("start gate was not released")
        workforce = Workforce(Path(project_root))
        result = workforce.prepare_handoff(
            session_id=session_id,
            rotation_id=rotation_id,
        )
        output_queue.put({"ok": True, "result": result})
    except Exception as exc:  # pragma: no cover - failure payload is asserted by parent
        output_queue.put(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "error_code": getattr(exc, "code", None),
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        if workforce is not None:
            workforce.close()


def _claim_same_handoff(
    project_root: str,
    session_id: str,
    start_event: Any,
    output_queue: Any,
    rotation_id: str,
    claim_token: str,
    acceptance: dict[str, Any],
    session_capabilities: dict[str, str],
) -> None:
    """Race distinct provisioned candidates for the same durable claim."""

    workforce: Workforce | None = None
    try:
        if not start_event.wait(WORKER_TIMEOUT_SECONDS):
            raise TimeoutError("start gate was not released")
        workforce = Workforce(Path(project_root))
        try:
            result = workforce.claim_handoff(
                session_id=session_id,
                rotation_id=rotation_id,
                claim_token=claim_token,
                session_capability=session_capabilities[session_id],
                acceptance=acceptance,
            )
        except WorkforceError as exc:
            if exc.code != "HANDOFF_ALREADY_CLAIMED":
                raise
            output_queue.put(
                {
                    "ok": True,
                    "claimed": False,
                    "conflict_code": exc.code,
                    "session_id": session_id,
                }
            )
        else:
            output_queue.put(
                {
                    "ok": True,
                    "claimed": True,
                    "result": result,
                    "session_id": session_id,
                }
            )
    except Exception as exc:  # pragma: no cover - failure payload is asserted by parent
        output_queue.put(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "error_code": getattr(exc, "code", None),
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        if workforce is not None:
            workforce.close()


def _ticket_and_claim_same_organization_slot(
    project_root: str,
    session_id: str,
    start_event: Any,
    output_queue: Any,
    slot_id: str,
    controller_capability: str,
) -> None:
    """Race fresh root tasks for one vacant permanent organization slot."""

    workforce: Workforce | None = None
    try:
        if not start_event.wait(WORKER_TIMEOUT_SECONDS):
            raise TimeoutError("start gate was not released")
        workforce = Workforce(Path(project_root))
        try:
            ticket = workforce.organization_onboarding_ticket(
                slot_id=slot_id,
                command_id=f"ticket-{session_id}",
                issuer_session_id="thread-controller",
                issuer_session_capability=controller_capability,
                target_session_id=session_id,
            )
            claimed = workforce.claim_template_role(
                slot_id=slot_id,
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"claim-{session_id}",
            )
        except WorkforceError as exc:
            if exc.code not in {
                "ORGANIZATION_ONBOARDING_IN_PROGRESS",
                "ORGANIZATION_SLOT_ALREADY_ACTIVE",
                "ORGANIZATION_SLOT_NOT_AVAILABLE",
            }:
                raise
            output_queue.put(
                {
                    "ok": True,
                    "claimed": False,
                    "conflict_code": exc.code,
                    "session_id": session_id,
                }
            )
        else:
            output_queue.put(
                {
                    "ok": True,
                    "claimed": True,
                    "employee_id": claimed["employee_id"],
                    "role_id": claimed["role_id"],
                    "session_id": session_id,
                }
            )
    except Exception as exc:  # pragma: no cover - failure payload is asserted by parent
        output_queue.put(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "error_code": getattr(exc, "code", None),
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        if workforce is not None:
            workforce.close()


class WorkforceMultiprocessConcurrencyTests(unittest.TestCase):
    def _run_competitors(
        self,
        target: Callable[..., None],
        *,
        project_root: Path,
        session_id: str | None = None,
        session_ids: list[str] | None = None,
        worker_args: tuple[Any, ...] = (),
        process_count: int = PROCESS_COUNT,
    ) -> list[dict[str, Any]]:
        if process_count < 1:
            raise ValueError("process_count must be positive")
        if session_ids is None:
            if session_id is None:
                raise ValueError("session_id or session_ids is required")
            resolved_session_ids = [session_id] * process_count
        else:
            if len(session_ids) != process_count:
                raise ValueError(f"expected {process_count} session IDs")
            resolved_session_ids = session_ids

        context = multiprocessing.get_context("spawn")
        start_event = context.Event()
        output_queue = context.Queue()
        processes = [
            context.Process(
                target=target,
                args=(
                    str(project_root),
                    resolved_session_ids[index],
                    start_event,
                    output_queue,
                    *worker_args,
                ),
                name=f"workforce-racer-{index:02d}",
            )
            for index in range(process_count)
        ]

        try:
            for process in processes:
                process.start()
            start_event.set()

            results: list[dict[str, Any]] = []
            deadline = time.monotonic() + WORKER_TIMEOUT_SECONDS
            while len(results) < process_count and time.monotonic() < deadline:
                try:
                    results.append(output_queue.get(timeout=0.25))
                except queue.Empty:
                    if all(not process.is_alive() for process in processes):
                        break

            for process in processes:
                remaining = max(0.0, deadline - time.monotonic())
                process.join(remaining)

            stuck = [process.name for process in processes if process.is_alive()]
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(5.0)

            exit_failures = {
                process.name: process.exitcode
                for process in processes
                if process.exitcode not in (0, None)
            }
            self.assertFalse(stuck, f"workers did not exit before timeout: {stuck}")
            self.assertFalse(exit_failures, f"workers exited abnormally: {exit_failures}")
            self.assertEqual(
                len(results),
                process_count,
                f"expected {process_count} worker reports, got {len(results)}",
            )
            failures = [result for result in results if not result.get("ok")]
            self.assertFalse(failures, f"worker failures: {failures}")
            return results
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(5.0)
            output_queue.close()
            output_queue.join_thread()

    def test_32_processes_register_same_thirty_first_compaction_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project_root = Path(temporary_directory)
            workforce = Workforce(project_root)
            workforce.initialize(mode="fallback")
            role = workforce.register_role(
                alias="builder",
                display_name="Builder",
                handbook={"duties": ["Build"]},
                session_id="thread-builder",
            )
            for number in range(1, 31):
                workforce.record_compaction(
                    session_id="thread-builder",
                    source_item_id=f"compact-{number}",
                    trigger="auto",
                )
            workforce.close()

            reports = self._run_competitors(
                _record_same_thirty_first_compaction,
                project_root=project_root,
                session_id="thread-builder",
            )

            results = [report["result"] for report in reports]
            self.assertEqual(sum(result["counted"] is True for result in results), 1)
            self.assertEqual(sum(result.get("duplicate") is True for result in results), 31)
            rotation_ids = {result["rotation_id"] for result in results}
            self.assertEqual(len(rotation_ids), 1)
            self.assertNotIn(None, rotation_ids)
            self.assertTrue(all(result["compaction_count"] == 31 for result in results))

            verifier = Workforce(project_root)
            try:
                status = verifier.role_status(role["role_id"])
                connection = verifier.database.connection
                self.assertEqual(status["compaction_count"], 31)
                self.assertEqual(status["status"], "ROTATING")
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM compaction_events WHERE employee_id = ?",
                        (role["employee_id"],),
                    ).fetchone()[0],
                    31,
                )
                self.assertEqual(verifier.count_rotations(role["role_id"]), 1)
                self.assertEqual(verifier.count_outbox("PREPARE_HANDOFF"), 1)
                self.assertEqual(
                    verifier.database.integrity(),
                    {"foreign_key_violations": [], "integrity": "ok"},
                )
            finally:
                verifier.close()

    def test_32_processes_prepare_one_sealed_handoff_and_spawn_action(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project_root = Path(temporary_directory)
            workforce = Workforce(project_root)
            workforce.initialize(mode="fallback")
            role = workforce.register_role(
                alias="builder",
                display_name="Builder",
                handbook={"duties": ["Build"], "quality_bar": ["Verify"]},
                session_id="thread-builder",
            )
            task = workforce.create_task(
                session_id="thread-builder",
                objective="Survive concurrent handoff preparation",
                acceptance_criteria=["One sealed handoff"],
                status="IN_PROGRESS",
            )
            trigger = None
            for number in range(1, 32):
                trigger = workforce.record_compaction(
                    session_id="thread-builder",
                    source_item_id=f"compact-{number}",
                    trigger="auto",
                )
            workforce.update_task(
                session_id="thread-builder",
                task_id=task["task_id"],
                expected_version=task["version"],
                checkpoint="Concurrent preparation checkpoint is complete.",
            )
            workforce.request_rotation_continuation(
                session_id="thread-builder", rotation_id=trigger["rotation_id"]
            )
            workforce.close()
            rotation_id = trigger["rotation_id"]

            reports = self._run_competitors(
                _prepare_same_handoff,
                project_root=project_root,
                session_id="thread-builder",
                worker_args=(rotation_id,),
            )

            results = [report["result"] for report in reports]
            self.assertTrue(all(result["status"] == "SEALED" for result in results))
            self.assertEqual({result["rotation_id"] for result in results}, {rotation_id})
            self.assertEqual(len({result["handoff_hash"] for result in results}), 1)
            self.assertEqual(len({result["json_path"] for result in results}), 1)
            self.assertEqual(len({result["markdown_path"] for result in results}), 1)

            verifier = Workforce(project_root)
            try:
                connection = verifier.database.connection
                handoffs = connection.execute(
                    "SELECT status, content_hash FROM handoffs WHERE rotation_id = ?",
                    (rotation_id,),
                ).fetchall()
                self.assertEqual(len(handoffs), 1)
                self.assertEqual(handoffs[0]["status"], "SEALED")
                self.assertEqual(handoffs[0]["content_hash"], results[0]["handoff_hash"])
                rotation = connection.execute(
                    "SELECT status FROM rotations WHERE rotation_id = ?",
                    (rotation_id,),
                ).fetchone()
                self.assertEqual(rotation["status"], "HANDOFF_READY")
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM outbox_actions
                        WHERE action_type = 'PREPARE_HANDOFF'
                          AND aggregate_id = ? AND status = 'DONE'
                        """,
                        (rotation_id,),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM outbox_actions
                        WHERE action_type = 'SPAWN_SUCCESSOR'
                          AND aggregate_id = ? AND status = 'PENDING'
                        """,
                        (rotation_id,),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    verifier.employee_status(role["employee_id"])["status"],
                    "QUIESCED",
                )
                self.assertEqual(
                    verifier.verify_handoff(rotation_id),
                    {"rotation_id": rotation_id, "valid": True, "problems": []},
                )
                self.assertEqual(
                    verifier.database.integrity(),
                    {"foreign_key_violations": [], "integrity": "ok"},
                )
            finally:
                verifier.close()

    def test_32_candidates_claim_once_then_commit_advances_epoch_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project_root = Path(temporary_directory)
            workforce = Workforce(project_root)
            workforce.initialize(mode="fallback")
            role = workforce.register_role(
                alias="builder",
                display_name="Builder",
                handbook={"duties": ["Build"]},
                session_id="thread-old",
            )
            trigger = None
            for number in range(1, 32):
                trigger = workforce.record_compaction(
                    session_id="thread-old",
                    source_item_id=f"compact-{number}",
                    trigger="auto",
                )
            workforce.request_rotation_continuation(
                session_id="thread-old", rotation_id=trigger["rotation_id"]
            )
            handoff = workforce.prepare_handoff(
                session_id="thread-old",
                rotation_id=trigger["rotation_id"],
            )
            acceptance = {
                key: handoff[key]
                for key in (
                    "handoff_version",
                    "handoff_hash",
                    "handbook_version",
                    "handbook_hash",
                    "work_revision",
                    "task_set_hash",
                )
            }
            session_ids = [f"thread-candidate-{index:02d}" for index in range(PROCESS_COUNT)]
            candidates = [
                workforce.create_successor_candidate(
                    rotation_id=trigger["rotation_id"],
                    session_id=session_id,
                )
                for session_id in session_ids
            ]
            session_capabilities = {
                session_id: candidate["session_capability"]
                for session_id, candidate in zip(session_ids, candidates)
            }
            action = workforce.database.connection.execute(
                """
                SELECT payload_json FROM outbox_actions
                WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
                """,
                (trigger["rotation_id"],),
            ).fetchone()
            claim_token = json.loads(action["payload_json"])["claim_token"]
            workforce.close()

            reports = self._run_competitors(
                _claim_same_handoff,
                project_root=project_root,
                session_ids=session_ids,
                worker_args=(
                    trigger["rotation_id"],
                    claim_token,
                    acceptance,
                    session_capabilities,
                ),
            )

            winners = [report for report in reports if report["claimed"]]
            conflicts = [report for report in reports if not report["claimed"]]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(conflicts), 31)
            self.assertTrue(
                all(
                    report["conflict_code"] == "HANDOFF_ALREADY_CLAIMED"
                    for report in conflicts
                )
            )
            winner_employee_id = winners[0]["result"]["employee_id"]
            self.assertIn(winner_employee_id, {candidate["employee_id"] for candidate in candidates})
            winner_session_id = next(
                session_id
                for session_id, candidate in zip(session_ids, candidates)
                if candidate["employee_id"] == winner_employee_id
            )
            self.assertEqual(winners[0]["result"]["status"], "ACKED")

            verifier = Workforce(project_root)
            try:
                connection = verifier.database.connection
                before_commit = connection.execute(
                    """
                    SELECT status, successor_employee_id, expected_routing_epoch
                    FROM rotations WHERE rotation_id = ?
                    """,
                    (trigger["rotation_id"],),
                ).fetchone()
                self.assertEqual(before_commit["status"], "ACKED")
                self.assertEqual(before_commit["successor_employee_id"], winner_employee_id)
                self.assertEqual(before_commit["expected_routing_epoch"], 1)

                committed = verifier.commit_handoff(
                    trigger["rotation_id"],
                    session_id=winner_session_id,
                    session_capability=session_capabilities[winner_session_id],
                )
                self.assertEqual(committed["routing_epoch"], 2)
                self.assertEqual(committed["active_employee_id"], winner_employee_id)
                self.assertEqual(committed["status"], "ACTIVE")
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM employees
                        WHERE role_id = ? AND kind = 'ROOT' AND status = 'ACTIVE'
                        """,
                        (role["role_id"],),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    verifier.employee_status(role["employee_id"])["status"],
                    "RETIRED",
                )
                after_commit = connection.execute(
                    """
                    SELECT status, successor_employee_id, expected_routing_epoch
                    FROM rotations WHERE rotation_id = ?
                    """,
                    (trigger["rotation_id"],),
                ).fetchone()
                self.assertEqual(after_commit["status"], "ARCHIVE_PENDING")
                self.assertEqual(after_commit["successor_employee_id"], winner_employee_id)
                self.assertEqual(after_commit["expected_routing_epoch"], 1)
                self.assertEqual(
                    connection.execute(
                        "SELECT routing_epoch FROM roles WHERE role_id = ?",
                        (role["role_id"],),
                    ).fetchone()[0],
                    2,
                )
                self.assertEqual(
                    verifier.database.integrity(),
                    {"foreign_key_violations": [], "integrity": "ok"},
                )
            finally:
                verifier.close()

    def test_32_processes_receive_one_message_with_one_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project_root = Path(temporary_directory)
            workforce = Workforce(project_root)
            workforce.initialize(mode="fallback")
            workforce.register_role(
                alias="sender",
                display_name="Sender",
                handbook={"duties": ["Send"]},
                session_id="thread-sender",
            )
            workforce.register_role(
                alias="recipient",
                display_name="Recipient",
                handbook={"duties": ["Receive"]},
                session_id="thread-recipient",
            )
            sent = workforce.send_message(
                session_id="thread-sender",
                recipient="recipient",
                body="Deliver exactly once per attempt",
                idempotency_key="single-shared-delivery",
            )
            workforce.close()

            reports = self._run_competitors(
                _receive_same_message,
                project_root=project_root,
                session_id="thread-recipient",
            )

            winners = [report for report in reports if report["message_ids"]]
            self.assertEqual(len(winners), 1)
            self.assertEqual(winners[0]["message_ids"], [sent["message_id"]])
            self.assertEqual(len(winners[0]["attempt_tokens"]), 1)
            self.assertTrue(winners[0]["attempt_tokens"][0].startswith("attempt_"))
            self.assertEqual(
                sum(len(report["attempt_tokens"]) for report in reports),
                1,
            )

            verifier = Workforce(project_root)
            try:
                delivery = verifier.database.connection.execute(
                    """
                    SELECT status, attempt_count, attempt_token, leased_employee_id
                    FROM message_deliveries
                    WHERE message_id = ?
                    """,
                    (sent["message_id"],),
                ).fetchone()
                self.assertEqual(delivery["status"], "DELIVERED")
                self.assertEqual(delivery["attempt_count"], 1)
                self.assertEqual(delivery["attempt_token"], winners[0]["attempt_tokens"][0])
                self.assertIsNotNone(delivery["leased_employee_id"])
                self.assertEqual(
                    verifier.database.integrity(),
                    {"foreign_key_violations": [], "integrity": "ok"},
                )
            finally:
                verifier.close()

    def _assert_fresh_tasks_activate_one_organization_slot_once(
        self, process_count: int
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            project_root = Path(temporary_directory)
            workforce = Workforce(project_root)
            workforce.initialize(mode="fallback")
            bootstrap = workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id=f"bootstrap-slot-race-{process_count}",
                session_id="thread-controller",
            )
            slot = workforce.organization_status()["slots"][0]
            workforce.close()
            session_ids = [
                f"thread-slot-racer-{process_count}-{index:02d}"
                for index in range(process_count)
            ]

            reports = self._run_competitors(
                _ticket_and_claim_same_organization_slot,
                project_root=project_root,
                session_ids=session_ids,
                worker_args=(slot["slot_id"], bootstrap["session_capability"]),
                process_count=process_count,
            )

            winners = [report for report in reports if report["claimed"]]
            fenced = [report for report in reports if not report["claimed"]]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(fenced), process_count - 1)
            self.assertEqual(len({winner["employee_id"] for winner in winners}), 1)
            self.assertTrue(
                all(
                    report["conflict_code"]
                    in {
                        "ORGANIZATION_ONBOARDING_IN_PROGRESS",
                        "ORGANIZATION_SLOT_ALREADY_ACTIVE",
                        "ORGANIZATION_SLOT_NOT_AVAILABLE",
                    }
                    for report in fenced
                )
            )
            verifier = Workforce(project_root)
            try:
                connection = verifier.database.connection
                role = connection.execute(
                    "SELECT * FROM roles WHERE role_id = ?", (slot["role_id"],)
                ).fetchone()
                self.assertEqual(role["status"], "ACTIVE")
                self.assertEqual(role["active_employee_id"], winners[0]["employee_id"])
                self.assertEqual(role["routing_epoch"], 1)
                active_slot = connection.execute(
                    "SELECT * FROM organization_slots WHERE slot_id = ?",
                    (slot["slot_id"],),
                ).fetchone()
                self.assertEqual(active_slot["status"], "ACTIVE")
                self.assertEqual(
                    active_slot["current_employee_id"], winners[0]["employee_id"]
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM employees
                        WHERE role_id = ? AND status = 'ACTIVE'
                        """,
                        (slot["role_id"],),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM employees WHERE role_id = ?",
                        (slot["role_id"],),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM employee_sessions
                        WHERE status = 'ACTIVE' AND employee_id = ?
                        """,
                        (winners[0]["employee_id"],),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM audit_events
                        WHERE event_type = 'ORGANIZATION_SLOT_ACTIVATED' AND role_id = ?
                        """,
                        (slot["role_id"],),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM organization_command_results
                        WHERE command_type = 'ROLE_TEMPLATE_CLAIM'
                        """
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    verifier.database.integrity(),
                    {"foreign_key_violations": [], "integrity": "ok"},
                )
            finally:
                verifier.close()

    def test_32_fresh_tasks_activate_one_organization_slot_once(self) -> None:
        self._assert_fresh_tasks_activate_one_organization_slot_once(PROCESS_COUNT)

    def test_64_fresh_tasks_activate_one_organization_slot_once(self) -> None:
        self._assert_fresh_tasks_activate_one_organization_slot_once(64)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    unittest.main()
