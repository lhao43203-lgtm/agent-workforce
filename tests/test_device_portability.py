from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from unittest import mock

from agent_workforce.cli import main
from agent_workforce.db import SCHEMA_VERSION
from agent_workforce.hooks import handle_hook
from agent_workforce.service import Workforce, WorkforceError, local_device_id


SOURCE_DEVICE = "device-source-001"
TARGET_DEVICE = "device-target-002"


class SourceArchivePlatform:
    def __init__(self, thread_ids: list[str] | None = None) -> None:
        self.thread_ids = set(thread_ids or [])
        self.read_calls: list[str] = []
        self.archive_calls: list[str] = []

    def read_thread(self, *, thread_id: str, include_turns: bool) -> dict:
        if thread_id not in self.thread_ids:
            raise AssertionError(f"unexpected source thread read: {thread_id}")
        self.read_calls.append(thread_id)
        return {
            "id": thread_id,
            "turns": [
                {
                    "id": f"turn-{thread_id}",
                    "items": [
                        {
                            "type": "userMessage",
                            "id": f"message-{thread_id}",
                            "content": [{"type": "text", "text": f"history for {thread_id}"}],
                        }
                    ],
                }
            ],
        }

    def archive_thread(self, *, thread_id: str) -> dict:
        if thread_id not in self.thread_ids:
            raise AssertionError(f"unexpected source thread archive: {thread_id}")
        self.archive_calls.append(thread_id)
        return {"ok": True}

    def close(self) -> None:
        return None


class FailArchiveOncePlatform(SourceArchivePlatform):
    def __init__(self, thread_ids: list[str], failing_thread_id: str) -> None:
        super().__init__(thread_ids)
        self.failing_thread_id = failing_thread_id

    def archive_thread(self, *, thread_id: str) -> dict:
        if thread_id == self.failing_thread_id:
            self.failing_thread_id = ""
            raise RuntimeError("injected source archive failure")
        return super().archive_thread(thread_id=thread_id)


class ArchiveThenLoseResponsePlatform(SourceArchivePlatform):
    def __init__(self, thread_ids: list[str], affected_thread_id: str) -> None:
        super().__init__(thread_ids)
        self.affected_thread_id = affected_thread_id
        self.archived: set[str] = set()

    def archive_thread(self, *, thread_id: str) -> dict:
        self.archive_calls.append(thread_id)
        self.archived.add(thread_id)
        if thread_id == self.affected_thread_id:
            raise TimeoutError("archive response was lost after the external effect")
        return {"ok": True}

    def is_thread_archived(self, *, thread_id: str) -> bool:
        return thread_id in self.archived


class TamperSealedArchivePlatform(SourceArchivePlatform):
    def __init__(self, archive_paths: dict[str, Path]) -> None:
        super().__init__(list(archive_paths))
        self.archive_paths = archive_paths

    def archive_thread(self, *, thread_id: str) -> dict:
        result = super().archive_thread(thread_id=thread_id)
        self.archive_paths[thread_id].write_text(
            '{"tampered":true}\n', encoding="utf-8"
        )
        return result


class WorkforceDevicePortabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source_project = self.root / "source-project"
        self.target_project = self.root / "新设备 项目 副本"
        self.device_state_root = self.root / "device-state"
        self.source_project.mkdir()
        self.workforces: list[Workforce] = []

    def tearDown(self) -> None:
        for workforce in reversed(self.workforces):
            workforce.close()
        self.temp_dir.cleanup()

    def open_workforce(self, project: Path, device_id: str) -> Workforce:
        workforce = Workforce(
            project,
            device_id=device_id,
            device_state_root=self.device_state_root / device_id,
        )
        self.workforces.append(workforce)
        return workforce

    def test_device_private_state_cannot_be_stored_inside_the_project(self):
        unsafe_roots = [
            self.source_project,
            self.source_project / "device-state",
            self.source_project / ".agent-workforce" / "device-state",
        ]
        for unsafe_root in unsafe_roots:
            with self.subTest(unsafe_root=unsafe_root):
                with self.assertRaises(WorkforceError) as raised:
                    Workforce(
                        self.source_project,
                        device_id=SOURCE_DEVICE,
                        device_state_root=unsafe_root,
                    )
                self.assertEqual(raised.exception.code, "DEVICE_STATE_UNSAFE")
        self.assertFalse((self.source_project / ".agent-workforce").exists())

    def initialize_two_role_source(self) -> tuple[Workforce, dict, dict, dict, dict]:
        source = self.open_workforce(self.source_project, SOURCE_DEVICE)
        source.initialize(mode="auto")
        source.set_auto_gate("READY", {"source": "device-portability-test"})
        builder = source.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build the requested artifact"]},
            session_id="thread-builder-old",
        )
        reviewer = source.register_role(
            alias="reviewer",
            display_name="Reviewer",
            handbook={"duties": ["Review the requested artifact"]},
            session_id="thread-reviewer-old",
        )
        build_task = source.create_task(
            session_id="thread-builder-old",
            objective="Keep this build task across devices",
            acceptance_criteria=["The canonical task ID is unchanged"],
            status="IN_PROGRESS",
        )
        review_task = source.create_task(
            session_id="thread-reviewer-old",
            objective="Keep this review task across devices",
            acceptance_criteria=["The new reviewer owns the task"],
            status="READY",
        )
        build_task = source.update_task(
            session_id="thread-builder-old",
            task_id=build_task["task_id"],
            expected_version=build_task["version"],
            checkpoint="Continue the build from the portable task state.",
        )
        review_task = source.update_task(
            session_id="thread-reviewer-old",
            task_id=review_task["task_id"],
            expected_version=review_task["version"],
            checkpoint="Review the transferred build and record the result.",
        )
        source.send_message(
            session_id="thread-builder-old",
            recipient=reviewer["role_id"],
            body="Review the portable task after claiming the new device.",
            idempotency_key="portable-review-message",
            task_id=build_task["task_id"],
        )
        return source, builder, reviewer, build_task, review_task

    def assert_workforce_error(self, code: str, action) -> WorkforceError:
        with self.assertRaises(WorkforceError) as raised:
            action()
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    @staticmethod
    def database_dump(workforce: Workforce) -> str:
        return "\n".join(workforce.database.connection.iterdump())

    def copy_prepared_project(self, source: Workforce) -> Workforce:
        source.close()
        self.workforces.remove(source)
        shutil.copytree(self.source_project, self.target_project)
        return self.open_workforce(self.target_project, TARGET_DEVICE)

    @staticmethod
    def source_platform() -> SourceArchivePlatform:
        return SourceArchivePlatform(["thread-builder-old", "thread-reviewer-old"])

    def test_offline_copy_to_unicode_path_claims_each_role_without_losing_identity_or_work(self):
        source, builder, reviewer, build_task, review_task = self.initialize_two_role_source()
        original = {
            builder["role_id"]: builder,
            reviewer["role_id"]: reviewer,
        }
        platform = self.source_platform()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=platform
        )

        self.assertTrue(prepared["copy_ready"])
        self.assertEqual(
            set(platform.read_calls), {"thread-builder-old", "thread-reviewer-old"}
        )
        self.assertEqual(
            set(platform.archive_calls), {"thread-builder-old", "thread-reviewer-old"}
        )
        self.assertEqual(
            {entry["role_id"] for entry in prepared["roles"]}, set(original)
        )
        manifest_relative = PurePosixPath(prepared["manifest_path"])
        self.assertFalse(manifest_relative.is_absolute())
        self.assertTrue(
            (source.state_root / Path(*manifest_relative.parts)).is_file()
        )

        self.assert_workforce_error(
            "PROJECT_MOVED",
            lambda: source.update_task(
                session_id="thread-builder-old",
                task_id=build_task["task_id"],
                expected_version=build_task["version"],
                checkpoint="A source device must not mutate exported work.",
            ),
        )
        self.assert_workforce_error(
            "PROJECT_MOVED",
            lambda: source.send_message(
                session_id="thread-builder-old",
                recipient=reviewer["role_id"],
                body="This message must be fenced after export.",
                idempotency_key="post-export-message",
            ),
        )

        target = self.copy_prepared_project(source)
        first_claim = target.device_claim(
            session_id="thread-builder-new",
            transfer_id=prepared["transfer_id"],
            transfer_token=prepared["transfer_token"],
            manifest_hash=prepared["manifest_hash"],
            role=builder["role_id"],
        )

        self.assertEqual(first_claim["role_id"], builder["role_id"])
        self.assertNotEqual(first_claim["employee_id"], builder["employee_id"])
        self.assertEqual(first_claim["routing_epoch"], builder["routing_epoch"] + 1)
        self.assertEqual(first_claim["project_state"], "IMPORTING")
        self.assertEqual(target.doctor()["auto_gate"], "UNVERIFIED")
        self.assertTrue(Path(first_claim["onboarding"]["handoff_path"]).is_file())
        self.assertTrue(Path(first_claim["onboarding"]["handbook_path"]).is_file())
        self.assertEqual(
            first_claim["onboarding"]["handoff_hash"],
            first_claim["onboarding"]["acceptance"]["handoff_hash"],
        )
        self.assertEqual(
            first_claim["onboarding"]["handbook_hash"],
            first_claim["onboarding"]["acceptance"]["handbook_hash"],
        )

        second_claim = target.device_claim(
            session_id="thread-reviewer-new",
            transfer_id=prepared["transfer_id"],
            transfer_token=prepared["transfer_token"],
            manifest_hash=prepared["manifest_hash"],
            role="reviewer",
        )

        self.assertEqual(second_claim["role_id"], reviewer["role_id"])
        self.assertNotEqual(second_claim["employee_id"], reviewer["employee_id"])
        self.assertEqual(second_claim["routing_epoch"], reviewer["routing_epoch"] + 1)
        self.assertEqual(second_claim["project_state"], "ACTIVE")
        ownership = target.project_ownership_status()
        self.assertEqual(ownership["state"], "ACTIVE")
        self.assertEqual(ownership["device_id"], TARGET_DEVICE)
        self.assertTrue(ownership["device_matches"])
        self.assertEqual(target.doctor()["auto_gate"], "UNVERIFIED")

        claimed_employees = {
            first_claim["role_id"]: first_claim["employee_id"],
            second_claim["role_id"]: second_claim["employee_id"],
        }
        for role_id, old_role in original.items():
            current = target.role_status(role_id)
            self.assertEqual(current["role_id"], role_id)
            self.assertEqual(
                current["active_employee_id"], claimed_employees[role_id]
            )
            self.assertNotEqual(
                current["active_employee_id"], old_role["employee_id"]
            )
            self.assertEqual(current["routing_epoch"], old_role["routing_epoch"] + 1)

        migrated_tasks = {
            task["task_id"]: task
            for task in target.list_tasks(limit=100)
        }
        self.assertEqual(
            {build_task["task_id"], review_task["task_id"]}, set(migrated_tasks)
        )
        self.assertEqual(
            migrated_tasks[build_task["task_id"]]["current_employee_id"],
            first_claim["employee_id"],
        )
        self.assertEqual(
            migrated_tasks[review_task["task_id"]]["current_employee_id"],
            second_claim["employee_id"],
        )
        self.assertEqual(
            target.database.connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            1,
        )

        managed_columns = (
            ("handbook_versions", "file_path"),
            ("handoffs", "json_path"),
            ("handoffs", "markdown_path"),
            ("archives", "json_path"),
            ("archives", "markdown_path"),
        )
        observed_paths: list[str] = []
        for table, column in managed_columns:
            observed_paths.extend(
                row[0]
                for row in target.database.connection.execute(
                    f"SELECT {column} FROM {table}"
                ).fetchall()
            )
        self.assertTrue(observed_paths)
        for raw_path in observed_paths:
            relative = PurePosixPath(raw_path)
            self.assertFalse(relative.is_absolute(), raw_path)
            self.assertNotIn("\\", raw_path)
            self.assertNotIn(":", raw_path)
            self.assertNotIn("..", relative.parts)
            resolved = target.state_root / Path(*relative.parts)
            self.assertTrue(resolved.is_file(), raw_path)

        self.assertEqual(
            target.database.connection.execute(
                "SELECT COUNT(*) FROM outbox_actions WHERE action_type = 'ARCHIVE_EMPLOYEE'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            target.database.connection.execute(
                "SELECT COUNT(*) FROM rotations WHERE cause = 'DEVICE_MOVE' AND status = 'ARCHIVED'"
            ).fetchone()[0],
            2,
        )

    def test_source_archive_tampering_prevents_copy_ready(self):
        source, builder, reviewer, _, _ = self.initialize_two_role_source()
        platform = TamperSealedArchivePlatform(
            {
                "thread-builder-old": source.state_root
                / "archives"
                / builder["employee_id"]
                / "conversation.json",
                "thread-reviewer-old": source.state_root
                / "archives"
                / reviewer["employee_id"]
                / "conversation.json",
            }
        )

        self.assert_workforce_error(
            "ARCHIVE_INVALID",
            lambda: source.device_prepare(
                session_id="thread-transfer-controller", platform=platform
            ),
        )
        self.assertFalse(
            any((source.state_root / "transfers").glob("*/manifest.json"))
        )

    def test_prepare_warns_about_business_data_paths_without_rewriting_them(self):
        source, _, _, build_task, _ = self.initialize_two_role_source()
        source.update_task(
            session_id="thread-builder-old",
            task_id=build_task["task_id"],
            expected_version=build_task["version"],
            artifacts={"binary": "C:\\old-device\\build\\artifact.bin"},
        )

        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )

        self.assertTrue(prepared["copy_ready"])
        self.assertEqual(
            prepared["portability_warnings"][0]["task_id"], build_task["task_id"]
        )
        self.assertEqual(
            prepared["portability_warnings"][0]["field"], "artifacts_json"
        )

    def test_exported_prepare_is_read_only_and_returns_the_same_sealed_snapshot(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        manifest_path = source.state_root / PurePosixPath(prepared["manifest_path"])
        watched = [
            source.state_root / "workforce.sqlite3",
            source.state_root / "project.json",
            manifest_path,
        ]
        before = {path: path.read_bytes() for path in watched}
        before_dump = self.database_dump(source)

        replay_platform = self.source_platform()
        replayed = source.device_prepare(
            session_id="thread-another-controller", platform=replay_platform
        )

        self.assertEqual(replayed, prepared)
        self.assertEqual(self.database_dump(source), before_dump)
        self.assertEqual({path: path.read_bytes() for path in watched}, before)
        self.assertEqual(replay_platform.read_calls, [])
        self.assertEqual(replay_platform.archive_calls, [])
        self.assertFalse(
            (
                source.state_root
                / "transfers"
                / prepared["transfer_id"]
                / "source-capability.json"
            ).exists()
        )

    def test_late_view_render_cannot_change_a_copy_ready_manifest(self):
        source, _, _, build_task, _ = self.initialize_two_role_source()
        reached_render = threading.Event()
        release_render = threading.Event()
        writer_result: dict[str, str] = {}

        def update_from_stale_writer() -> None:
            writer = Workforce(
                self.source_project,
                device_id=SOURCE_DEVICE,
                device_state_root=self.device_state_root / SOURCE_DEVICE,
            )
            original_render = writer.render_views

            def delayed_render() -> None:
                reached_render.set()
                release_render.wait(10)
                original_render()

            try:
                with mock.patch.object(writer, "render_views", side_effect=delayed_render):
                    writer.update_task(
                        session_id="thread-builder-old",
                        task_id=build_task["task_id"],
                        expected_version=build_task["version"],
                        checkpoint="Committed before export; late view rendering must be fenced.",
                    )
                writer_result["status"] = "ok"
            except WorkforceError as exc:
                writer_result["status"] = exc.code
            finally:
                writer.close()

        writer_thread = threading.Thread(target=update_from_stale_writer)
        writer_thread.start()
        self.assertTrue(reached_render.wait(10))
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        release_render.set()
        writer_thread.join(10)

        self.assertEqual(writer_result["status"], "PROJECT_MOVED")
        replayed = source.device_prepare(
            session_id="thread-transfer-controller-replay", platform=None
        )
        self.assertEqual(replayed, prepared)

    def test_sealed_export_is_never_auto_migrated_before_claim(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        database_path = source.state_root / "workforce.sqlite3"
        source.close()
        self.workforces.remove(source)
        connection = sqlite3.connect(database_path)
        try:
            connection.execute(
                "DELETE FROM schema_migrations WHERE version = ?", (SCHEMA_VERSION,)
            )
            connection.commit()
        finally:
            connection.close()
        manifest_path = next(
            (source.state_root / "transfers").glob("*/manifest.json")
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest["files"]:
            if item["path"] == "workforce.sqlite3":
                item["size"] = database_path.stat().st_size
                item["sha256"] = Workforce._file_sha256(database_path)
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )

        with self.assertRaises(WorkforceError) as raised:
            Workforce(
                self.source_project,
                device_id=TARGET_DEVICE,
                device_state_root=self.device_state_root / TARGET_DEVICE,
            )
        self.assertEqual(raised.exception.code, "DEVICE_PLUGIN_VERSION_MISMATCH")
        verification = sqlite3.connect(database_path)
        try:
            versions = [
                row[0]
                for row in verification.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            ]
        finally:
            verification.close()
        self.assertNotIn(SCHEMA_VERSION, versions)

    def test_target_rejects_copied_sqlite_sidecars_before_opening_the_database(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        database_path = source.state_root / "workforce.sqlite3"
        source.close()
        self.workforces.remove(source)
        main_hash = Workforce._file_sha256(database_path)
        injector = sqlite3.connect(database_path)
        try:
            injector.execute("PRAGMA journal_mode = WAL")
            injector.execute("PRAGMA wal_autocheckpoint = 0")
            injector.execute(
                "UPDATE tasks SET objective = 'INJECTED FROM WAL' WHERE task_id = (SELECT task_id FROM tasks LIMIT 1)"
            )
            injector.commit()
            self.assertEqual(Workforce._file_sha256(database_path), main_hash)
            shutil.copytree(self.source_project, self.target_project)
        finally:
            injector.close()

        with self.assertRaises(WorkforceError) as raised:
            Workforce(
                self.target_project,
                device_id=TARGET_DEVICE,
                device_state_root=self.device_state_root / TARGET_DEVICE,
            )
        self.assertEqual(raised.exception.code, "DEVICE_EXPORT_SIDECAR_PRESENT")

    def test_tampered_transfer_manifest_has_zero_database_side_effects(self):
        source, builder, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        target = self.copy_prepared_project(source)
        manifest_path = target.state_root / Path(
            *PurePosixPath(prepared["manifest_path"]).parts
        )
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
        )
        before = self.database_dump(target)

        self.assert_workforce_error(
            "MANIFEST_HASH_MISMATCH",
            lambda: target.device_claim(
                session_id="thread-tampered-target",
                transfer_id=prepared["transfer_id"],
                transfer_token=prepared["transfer_token"],
                manifest_hash=prepared["manifest_hash"],
                role=builder["role_id"],
            ),
        )

        self.assertEqual(self.database_dump(target), before)
        self.assertIsNone(
            target.database.connection.execute(
                "SELECT 1 FROM employee_sessions WHERE session_id = ?",
                ("thread-tampered-target",),
            ).fetchone()
        )

    def test_same_device_cannot_claim_its_own_export_and_failure_is_side_effect_free(self):
        source, builder, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        self.assert_workforce_error(
            "SAME_DEVICE_TRANSFER",
            lambda: source.device_claim(
                session_id="thread-illegal-same-device",
                transfer_id=prepared["transfer_id"],
                transfer_token=prepared["transfer_token"],
                manifest_hash=prepared["manifest_hash"],
                role=builder["role_id"],
            ),
        )

    def test_device_prepare_requires_an_unbound_controller_and_resumes_after_archive_failure(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        self.assert_workforce_error(
            "DEVICE_PREPARE_REQUIRES_CONTROLLER",
            lambda: source.device_prepare(
                session_id="thread-builder-old", platform=self.source_platform()
            ),
        )
        self.assertEqual(source.project_ownership_status()["state"], "ACTIVE")
        self.assertEqual(source.count_rotations(source.role_status("builder")["role_id"]), 0)

        failed = FailArchiveOncePlatform(
            ["thread-builder-old", "thread-reviewer-old"], "thread-builder-old"
        )
        self.assert_workforce_error(
            "DEVICE_SOURCE_NATIVE_ARCHIVE_FAILED",
            lambda: source.device_prepare(
                session_id="thread-transfer-controller", platform=failed
            ),
        )
        self.assertEqual(source.project_ownership_status()["state"], "MOVING")

        resumed_platform = self.source_platform()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller-retry", platform=resumed_platform
        )
        self.assertTrue(prepared["copy_ready"])
        self.assertNotIn("thread-builder-old", resumed_platform.read_calls)
        self.assertIn("thread-builder-old", resumed_platform.archive_calls)

    def test_concurrent_export_resumes_never_return_divergent_sealed_receipts(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        failing = FailArchiveOncePlatform(
            ["thread-builder-old", "thread-reviewer-old"], "thread-builder-old"
        )
        self.assert_workforce_error(
            "DEVICE_SOURCE_NATIVE_ARCHIVE_FAILED",
            lambda: source.device_prepare(
                session_id="thread-transfer-controller", platform=failing
            ),
        )
        source.close()
        self.workforces.remove(source)
        barrier = threading.Barrier(2)

        def resume(session_id: str):
            workforce = Workforce(
                self.source_project,
                device_id=SOURCE_DEVICE,
                device_state_root=self.device_state_root / SOURCE_DEVICE,
            )
            try:
                barrier.wait()
                return (
                    "ok",
                    workforce.device_prepare(
                        session_id=session_id, platform=self.source_platform()
                    ),
                )
            except WorkforceError as exc:
                return ("error", exc.code)
            finally:
                workforce.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    resume,
                    [
                        "thread-transfer-controller-a",
                        "thread-transfer-controller-b",
                    ],
                )
            )
        successes = [value for status, value in results if status == "ok"]
        self.assertGreaterEqual(len(successes), 1, results)
        self.assertTrue(all(value == successes[0] for value in successes), results)

        reopened = self.open_workforce(self.source_project, SOURCE_DEVICE)
        replayed = reopened.device_prepare(
            session_id="thread-transfer-controller-replay", platform=None
        )
        self.assertEqual(replayed, successes[0])

    def test_export_reopens_and_finishes_after_crashing_before_manifest_seal(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        with mock.patch.object(
            source,
            "_build_transfer_manifest",
            side_effect=RuntimeError("injected manifest crash"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected manifest crash"):
                source.device_prepare(
                    session_id="thread-transfer-controller",
                    platform=self.source_platform(),
                )
        self.assertEqual(source.project_ownership_status()["state"], "EXPORTED")
        source.close()
        self.workforces.remove(source)

        reopened = self.open_workforce(self.source_project, SOURCE_DEVICE)
        prepared = reopened.device_prepare(
            session_id="thread-transfer-controller-retry", platform=None
        )
        self.assertTrue(prepared["copy_ready"])

    def test_lost_native_archive_response_is_confirmed_from_archived_thread_listing(self):
        source, _, _, _, _ = self.initialize_two_role_source()
        platform = ArchiveThenLoseResponsePlatform(
            ["thread-builder-old", "thread-reviewer-old"], "thread-builder-old"
        )

        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=platform
        )

        self.assertTrue(prepared["copy_ready"])
        self.assertEqual(source.project_ownership_status()["state"], "EXPORTED")
        self.assertEqual(
            source.database.connection.execute(
                "SELECT COUNT(*) FROM archives WHERE status = 'NATIVE_ARCHIVED'"
            ).fetchone()[0],
            2,
        )

    def test_empty_project_device_prepare_is_rejected_without_starting_a_transfer(self):
        source = self.open_workforce(self.source_project, SOURCE_DEVICE)
        source.initialize(mode="auto")
        before = source.project_ownership_status()

        self.assert_workforce_error(
            "DEVICE_ROLES_NOT_READY",
            lambda: source.device_prepare(
                session_id="thread-transfer-controller",
                platform=SourceArchivePlatform([]),
            ),
        )

        after = source.project_ownership_status()
        self.assertEqual(after, before)
        self.assertEqual(
            source.database.connection.execute(
                "SELECT COUNT(*) FROM device_transfers"
            ).fetchone()[0],
            0,
        )
        self.assertFalse((source.state_root / "transfers").exists())

    def test_concurrent_first_install_creates_one_stable_device_identity(self):
        identity_path = self.root / "new-install" / "device.json"
        barrier = threading.Barrier(32)

        def identify(_: int) -> str:
            barrier.wait()
            return local_device_id()

        environment = {
            "AGENT_WORKFORCE_DEVICE_FILE": str(identity_path),
            "AGENT_WORKFORCE_DEVICE_ID": "",
        }
        with mock.patch.dict(os.environ, environment, clear=False):
            with ThreadPoolExecutor(max_workers=32) as pool:
                observed = list(pool.map(identify, range(32)))

        self.assertEqual(len(set(observed)), 1)
        self.assertEqual(
            json.loads(identity_path.read_text(encoding="utf-8"))["device_id"],
            observed[0],
        )

    def test_interrupted_target_claim_is_hook_authorized_only_for_the_same_role_and_resumes(self):
        source, builder, reviewer, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        target = self.copy_prepared_project(source)
        claim_arguments = {
            "session_id": "thread-builder-new",
            "transfer_id": prepared["transfer_id"],
            "transfer_token": prepared["transfer_token"],
            "manifest_hash": prepared["manifest_hash"],
            "role": builder["role_id"],
        }
        with mock.patch.object(
            target, "commit_handoff", side_effect=RuntimeError("injected commit crash")
        ):
            with self.assertRaisesRegex(RuntimeError, "injected commit crash"):
                target.device_claim(**claim_arguments)

        rotation = target.database.connection.execute(
            "SELECT * FROM rotations WHERE transfer_id = ? AND role_id = ?",
            (prepared["transfer_id"], builder["role_id"]),
        ).fetchone()
        self.assertEqual(rotation["status"], "ACKED")
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        claim_path = self.target_project / "claim.json"
        claim_path.write_text("{}\n", encoding="utf-8")
        command = (
            f"{Path(sys.executable).resolve().as_posix()} {script} "
            f"--project-root \"{self.target_project.as_posix()}\" "
            f"device claim {builder['role_id']} --input \"{claim_path.as_posix()}\""
        )
        wrong_command = command.replace(builder["role_id"], reviewer["role_id"])
        payload = {
            "session_id": "thread-builder-new",
            "cwd": str(self.target_project),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "resume-device-claim",
            "tool_input": {"command": command},
        }
        with mock.patch(
            "agent_workforce.service.local_device_id", return_value=TARGET_DEVICE
        ):
            allowed = handle_hook(payload)
            denied = handle_hook(
                {
                    **payload,
                    "tool_use_id": "wrong-device-role",
                    "tool_input": {"command": wrong_command},
                }
            )
        self.assertEqual(allowed, {})
        self.assertEqual(
            denied["hookSpecificOutput"]["permissionDecision"], "deny"
        )

        resumed = target.device_claim(**claim_arguments)
        self.assertEqual(resumed["role_id"], builder["role_id"])
        self.assertEqual(resumed["project_state"], "IMPORTING")

    def test_target_claim_marker_failure_rolls_back_and_reopens_cleanly(self):
        source, builder, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        target = self.copy_prepared_project(source)
        arguments = {
            "session_id": "thread-builder-new",
            "transfer_id": prepared["transfer_id"],
            "transfer_token": prepared["transfer_token"],
            "manifest_hash": prepared["manifest_hash"],
            "role": builder["role_id"],
        }
        with mock.patch.object(
            target,
            "_write_ownership_marker_locked",
            side_effect=RuntimeError("injected marker crash"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected marker crash"):
                target.device_claim(**arguments)
        self.assertEqual(target.project_ownership_status()["state"], "EXPORTED")
        target.close()
        self.workforces.remove(target)

        reopened = self.open_workforce(self.target_project, TARGET_DEVICE)
        claimed = reopened.device_claim(**arguments)
        self.assertEqual(claimed["role_id"], builder["role_id"])
        self.assertEqual(claimed["project_state"], "IMPORTING")

    def test_committed_last_role_can_resume_import_finalization_after_a_crash(self):
        source, builder, reviewer, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        target = self.copy_prepared_project(source)
        target.device_claim(
            session_id="thread-builder-new",
            transfer_id=prepared["transfer_id"],
            transfer_token=prepared["transfer_token"],
            manifest_hash=prepared["manifest_hash"],
            role=builder["role_id"],
        )
        reviewer_arguments = {
            "session_id": "thread-reviewer-new",
            "transfer_id": prepared["transfer_id"],
            "transfer_token": prepared["transfer_token"],
            "manifest_hash": prepared["manifest_hash"],
            "role": reviewer["role_id"],
        }
        with mock.patch.object(
            target,
            "_finish_device_import",
            side_effect=RuntimeError("injected import finalization crash"),
        ):
            with self.assertRaisesRegex(RuntimeError, "import finalization crash"):
                target.device_claim(**reviewer_arguments)

        self.assertEqual(target.project_ownership_status()["state"], "IMPORTING")
        rotation = target.database.connection.execute(
            "SELECT * FROM rotations WHERE transfer_id = ? AND role_id = ?",
            (prepared["transfer_id"], reviewer["role_id"]),
        ).fetchone()
        self.assertEqual(rotation["status"], "ARCHIVED")
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        claim_path = self.target_project / "claim.json"
        claim_path.write_text("{}\n", encoding="utf-8")
        command = (
            f"{Path(sys.executable).resolve().as_posix()} {script} "
            f"--project-root \"{self.target_project.as_posix()}\" "
            f"device claim {reviewer['role_id']} --input \"{claim_path.as_posix()}\""
        )
        payload = {
            "session_id": "thread-reviewer-new",
            "cwd": str(self.target_project),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": "resume-import-finalization",
            "tool_input": {"command": command},
        }
        with mock.patch(
            "agent_workforce.service.local_device_id", return_value=TARGET_DEVICE
        ):
            self.assertEqual(handle_hook(payload), {})

        resumed = target.device_claim(**reviewer_arguments)
        self.assertEqual(resumed["project_state"], "ACTIVE")
        self.assertEqual(target.project_ownership_status()["state"], "ACTIVE")

    def test_two_roles_can_claim_concurrently_and_marker_cannot_regress(self):
        source, builder, reviewer, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(
            session_id="thread-transfer-controller", platform=self.source_platform()
        )
        copied = self.copy_prepared_project(source)
        copied.close()
        self.workforces.remove(copied)
        barrier = threading.Barrier(2)

        def claim(arguments: tuple[str, str]) -> dict:
            session_id, role_id = arguments
            workforce = Workforce(self.target_project, device_id=TARGET_DEVICE)
            try:
                barrier.wait()
                return workforce.device_claim(
                    session_id=session_id,
                    transfer_id=prepared["transfer_id"],
                    transfer_token=prepared["transfer_token"],
                    manifest_hash=prepared["manifest_hash"],
                    role=role_id,
                )
            finally:
                workforce.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    claim,
                    [
                        ("thread-builder-new", builder["role_id"]),
                        ("thread-reviewer-new", reviewer["role_id"]),
                    ],
                )
            )

        self.assertEqual({result["role_id"] for result in results}, {
            builder["role_id"],
            reviewer["role_id"],
        })
        target = self.open_workforce(self.target_project, TARGET_DEVICE)
        self.assertEqual(target.project_ownership_status()["state"], "ACTIVE")
        marker = json.loads(
            (target.state_root / "project.json").read_text(encoding="utf-8")
        )
        self.assertEqual(marker["ownership_state"], "ACTIVE")
        self.assertIsNone(marker["active_transfer_id"])

class WorkforceDevicePortabilityCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source_project = self.root / "cli-source"
        self.target_project = self.root / "CLI 新设备 项目"
        self.source_project.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def run_cli(
        project: Path,
        *arguments: str,
        body: dict | None = None,
        environment: dict[str, str],
        device_platform_factory=None,
    ) -> tuple[int, dict]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = main(
            ["--project-root", str(project), *arguments],
            stdin=io.StringIO(json.dumps({} if body is None else body)),
            stdout=stdout,
            stderr=stderr,
            environ=environment,
            device_platform_factory=device_platform_factory,
        )
        return exit_code, json.loads(stdout.getvalue() or stderr.getvalue())

    def test_cli_rejects_device_private_state_inside_the_project(self):
        exit_code, result = self.run_cli(
            self.source_project,
            "init",
            body={"mode": "auto"},
            environment={
                "AGENT_WORKFORCE_DEVICE_ID": SOURCE_DEVICE,
                "AGENT_WORKFORCE_DEVICE_STATE_DIR": str(
                    self.source_project / ".agent-workforce" / "device-private"
                ),
            },
        )

        self.assertNotEqual(exit_code, 0, result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "DEVICE_STATE_UNSAFE")
        self.assertFalse((self.source_project / ".agent-workforce").exists())

    def test_cli_device_prepare_uses_environment_identity_and_claim_body_has_three_fields(self):
        source_environment = {
            "AGENT_WORKFORCE_DEVICE_ID": SOURCE_DEVICE,
            "AGENT_WORKFORCE_DEVICE_STATE_DIR": str(self.root / "cli-device-state"),
        }
        init_code, initialized = self.run_cli(
            self.source_project,
            "init",
            body={"mode": "auto"},
            environment=source_environment,
        )
        self.assertEqual(init_code, 0, initialized)
        register_environment = {
            **source_environment,
            "CODEX_THREAD_ID": "thread-cli-old",
        }
        role_code, registered = self.run_cli(
            self.source_project,
            "role",
            "register",
            body={
                "alias": "builder",
                "display_name": "Builder",
                "handbook": {"duties": ["Build portable work"]},
            },
            environment=register_environment,
        )
        self.assertEqual(role_code, 0, registered)

        prepare_code, prepared = self.run_cli(
            self.source_project,
            "device",
            "prepare",
            environment={
                **source_environment,
                "CODEX_THREAD_ID": "thread-transfer-controller",
            },
            device_platform_factory=lambda: SourceArchivePlatform(["thread-cli-old"]),
        )
        self.assertEqual(prepare_code, 0, prepared)
        self.assertEqual(prepared["code"], "DEVICE_PREPARED")
        shutil.copytree(self.source_project, self.target_project)

        claim_body = {
            "transfer_id": prepared["data"]["transfer_id"],
            "transfer_token": prepared["data"]["transfer_token"],
            "manifest_hash": prepared["data"]["manifest_hash"],
        }
        claim_code, claimed = self.run_cli(
            self.target_project,
            "device",
            "claim",
            "builder",
            body=claim_body,
            environment={
                "AGENT_WORKFORCE_DEVICE_ID": TARGET_DEVICE,
                "AGENT_WORKFORCE_DEVICE_STATE_DIR": str(self.root / "cli-target-state"),
                "CODEX_THREAD_ID": "thread-cli-new",
            },
        )

        self.assertEqual(claim_code, 0, claimed)
        self.assertEqual(claimed["code"], "DEVICE_CLAIMED")
        self.assertEqual(claimed["data"]["role_id"], registered["data"]["role_id"])
        self.assertNotEqual(
            claimed["data"]["employee_id"], registered["data"]["employee_id"]
        )
        self.assertEqual(claimed["data"]["project_state"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
