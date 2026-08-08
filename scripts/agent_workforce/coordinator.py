from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Protocol

from .service import Workforce, WorkforceError, new_id


_POISONED_APP_SERVER_CODES = frozenset(
    {
        "APP_SERVER_CLOSED",
        "APP_SERVER_INVALID_JSON",
        "APP_SERVER_LINE_TOO_LARGE",
        "APP_SERVER_PROTOCOL_ERROR",
        "APP_SERVER_READ_FAILED",
        "APP_SERVER_WRITE_FAILED",
    }
)


class Platform(Protocol):
    def create_thread(self, *, cwd: str, title: str, model: str | None = None) -> str: ...

    def start_turn(
        self,
        *,
        thread_id: str,
        prompt: str,
        skill_path: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...

    def wake_thread(
        self,
        *,
        thread_id: str,
        prompt: str,
        skill_path: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...

    def ensure_model_capability(self, model: str, effort: str) -> None: ...

    def read_thread(self, *, thread_id: str, include_turns: bool) -> dict[str, Any]: ...

    def archive_thread(self, *, thread_id: str) -> dict[str, Any]: ...

    def close(self) -> None: ...


class Coordinator:
    """Drain durable outbox actions while holding a project-scoped lease."""

    def __init__(
        self,
        project_root: str | Path,
        *,
        platform: Platform | None = None,
        worker_id: str | None = None,
        lease_seconds: int = 60,
        heartbeat_interval: float = 10.0,
    ):
        self.project_root = Path(project_root).resolve()
        self.workforce = Workforce(self.project_root)
        self.platform = platform
        self.worker_id = worker_id or f"worker-{os.getpid()}-{new_id('run')}"
        if lease_seconds < 1 or lease_seconds > 3600:
            raise WorkforceError("INVALID_LEASE", "lease_seconds must be between 1 and 3600")
        if heartbeat_interval <= 0 or heartbeat_interval >= lease_seconds:
            raise WorkforceError(
                "INVALID_LEASE",
                "heartbeat_interval must be positive and shorter than lease_seconds",
            )
        self.lease_seconds = lease_seconds
        self.heartbeat_interval = heartbeat_interval
        self._heartbeat_stop = threading.Event()
        self._heartbeat_failure: Exception | None = None
        self._active_action_lock = threading.Lock()
        self._active_action: dict[str, str] | None = None
        self.skill_path = str(
            Path(__file__).resolve().parents[2]
            / "skills"
            / "manage-agent-workforce"
            / "SKILL.md"
        )
        skill_root = Path(__file__).resolve().parents[2] / "skills"
        self.execution_skill_path = str(
            skill_root / "execute-sol-luna-work" / "SKILL.md"
        )
        self.orchestration_skill_path = str(
            skill_root / "orchestrate-workforce-skills" / "SKILL.md"
        )
        self._owns_platform = platform is None
        if self._owns_platform:
            health = self.workforce.doctor()
            if not (
                health["database_status"] == "PASS"
                and health["mode"] == "auto"
                and health["auto_gate"] == "READY"
            ):
                self.workforce.close()
                raise WorkforceError(
                    "AUTO_MODE_NOT_READY",
                    "Automatic coordination is disabled until project doctor passes",
                    retryable=True,
                    details={
                        "database_status": health["database_status"],
                        "mode": health["mode"],
                        "auto_gate": health["auto_gate"],
                    },
                )

    def run_until_idle(self, *, max_actions: int = 100) -> dict[str, Any]:
        if max_actions < 1 or max_actions > 10_000:
            raise WorkforceError("INVALID_LIMIT", "max_actions must be between 1 and 10000")
        lease = self.workforce.acquire_coordinator_lease(
            lease_name="project-worker",
            owner_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if lease is None:
            health = self.workforce.doctor()
            return {
                "status": "ALREADY_RUNNING",
                "processed": 0,
                "failed": 0,
                "remaining": health["pending_outbox"],
                "runnable": health["runnable_outbox"],
                "next_available_at": health["next_outbox_at"],
            }

        processed = 0
        failed = 0
        errors: list[dict[str, Any]] = []
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(lease["lease_token"],),
            name=f"workforce-heartbeat-{self.worker_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            self.workforce.reconcile()
            compaction_errors = self._sync_compactions()
            errors.extend(compaction_errors)
            platform_usable = not any(
                error.get("code") in _POISONED_APP_SERVER_CODES
                for error in compaction_errors
            )
            while platform_usable and processed + failed < max_actions:
                self._raise_if_heartbeat_failed()
                self.workforce.renew_coordinator_lease(
                    lease_name="project-worker",
                    lease_token=lease["lease_token"],
                    lease_seconds=self.lease_seconds,
                )
                actions = self.workforce.lease_outbox(
                    worker_id=self.worker_id,
                    limit=1,
                    lease_seconds=self.lease_seconds,
                )
                if not actions:
                    break
                action = actions[0]
                lease_context = {
                    "action_id": action["action_id"],
                    "lease_token": action["lease_token"],
                }
                self._set_active_action(lease_context)
                try:
                    completed_by_handler = self._process(action, lease_context)
                    self._raise_if_heartbeat_failed()
                    self._set_active_action(None)
                    if not completed_by_handler:
                        self.workforce.complete_outbox(
                            action["action_id"], lease_token=action["lease_token"]
                        )
                    processed += 1
                except Exception as exc:  # keep the saga durable across platform failures
                    self._set_active_action(None)
                    failure = self._error_payload(exc)
                    try:
                        self.workforce.fail_outbox(
                            action["action_id"],
                            lease_token=action["lease_token"],
                            error=failure,
                            retry_delay_seconds=5,
                            permanent=not failure["retryable"],
                        )
                    except WorkforceError as lease_error:
                        if lease_error.code != "STALE_LEASE":
                            raise
                    failed += 1
                    errors.append({"action_id": action["action_id"], **failure})
        finally:
            self._heartbeat_stop.set()
            heartbeat.join(timeout=max(1.0, self.heartbeat_interval * 2))
            try:
                self.workforce.release_coordinator_lease(
                    lease_name="project-worker", lease_token=lease["lease_token"]
                )
            except WorkforceError:
                pass
            if self.platform is not None and self._owns_platform:
                self.platform.close()
            self.workforce.close()

        remaining = Workforce(self.project_root)
        try:
            health = remaining.doctor()
            pending = health["pending_outbox"]
        finally:
            remaining.close()
        return {
            "status": "DEGRADED" if failed or errors else "IDLE",
            "processed": processed,
            "failed": failed,
            "remaining": pending,
            "runnable": health["runnable_outbox"],
            "next_available_at": health["next_outbox_at"],
            "errors": errors,
        }

    def _set_active_action(self, action: dict[str, str] | None) -> None:
        with self._active_action_lock:
            self._active_action = dict(action) if action is not None else None

    def _heartbeat_loop(self, coordinator_lease_token: str) -> None:
        heartbeat_workforce = Workforce(self.project_root)
        try:
            while not self._heartbeat_stop.wait(self.heartbeat_interval):
                try:
                    heartbeat_workforce.renew_coordinator_lease(
                        lease_name="project-worker",
                        lease_token=coordinator_lease_token,
                        lease_seconds=self.lease_seconds,
                    )
                    with self._active_action_lock:
                        action = dict(self._active_action) if self._active_action else None
                    if action is not None:
                        try:
                            heartbeat_workforce.renew_outbox_lease(
                                action["action_id"],
                                lease_token=action["lease_token"],
                                lease_seconds=self.lease_seconds,
                            )
                        except WorkforceError as exc:
                            if exc.code != "STALE_LEASE":
                                raise
                            status = heartbeat_workforce.outbox_status(action["action_id"])
                            if status["status"] != "DONE":
                                raise
                except Exception as exc:
                    self._heartbeat_failure = exc
                    self._heartbeat_stop.set()
                    return
        finally:
            heartbeat_workforce.close()

    def _raise_if_heartbeat_failed(self) -> None:
        if self._heartbeat_failure is None:
            return
        raise WorkforceError(
            "STALE_LEASE",
            "Coordinator heartbeat could not preserve its fencing lease",
            retryable=True,
            details={"cause": str(self._heartbeat_failure)},
        )

    def _sync_compactions(self) -> list[dict[str, Any]]:
        errors: list[dict[str, Any]] = []
        sessions = self.workforce.root_sessions_for_compaction_sync()
        if not sessions:
            return errors
        try:
            platform = self._platform()
        except Exception as exc:
            return [{"phase": "compaction_sync", **self._error_payload(exc)}]
        for session in sessions:
            try:
                thread = platform.read_thread(
                    thread_id=session["session_id"], include_turns=True
                )
                source_ids: list[str] = []
                for turn in thread.get("turns") or []:
                    for item in turn.get("items") or []:
                        if item.get("type") == "contextCompaction" and isinstance(item.get("id"), str):
                            source_ids.append(item["id"])
                self.workforce.reconcile_compactions(
                    session_id=session["session_id"],
                    source_item_ids=source_ids,
                    initialize_baseline=True,
                )
            except Exception as exc:
                failure = self._error_payload(exc)
                errors.append(
                    {
                        "phase": "compaction_sync",
                        "session_id": session["session_id"],
                        **failure,
                    }
                )
                if failure["code"] in _POISONED_APP_SERVER_CODES:
                    break
        return errors

    @staticmethod
    def _error_payload(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, WorkforceError):
            return {
                "code": exc.code,
                "message": exc.message,
                "retryable": exc.retryable,
                "details": exc.details,
            }
        return {
            "code": getattr(exc, "code", "PLATFORM_ERROR"),
            "message": str(exc),
            "retryable": bool(getattr(exc, "retryable", True)),
            "details": {},
        }

    def _platform(self) -> Platform:
        if self.platform is None:
            try:
                from .appserver import CodexAppServerPlatform

                self.platform = CodexAppServerPlatform.from_environment()
            except Exception as exc:
                raise WorkforceError(
                    "APP_SERVER_UNAVAILABLE",
                    f"Codex App Server is unavailable: {exc}",
                    retryable=True,
                ) from exc
        return self.platform

    def _role_runtime_profile(self, role_address: str) -> dict[str, Any] | None:
        return self.workforce.runtime_profile_for_role(role_address)

    def _runtime_skills(self, profile: dict[str, Any]) -> list[dict[str, Any]]:
        paths = {
            "manage-agent-workforce": self.skill_path,
            "execute-sol-luna-work": self.execution_skill_path,
            "orchestrate-workforce-skills": self.orchestration_skill_path,
        }
        try:
            return [{"name": name, "path": paths[name]} for name in profile["skills"]]
        except (KeyError, TypeError) as exc:
            raise WorkforceError(
                "RUNTIME_PROFILE_INVALID",
                "The role runtime profile references an unavailable Skill",
                retryable=False,
            ) from exc

    def _ensure_runtime_capability(self, profile: dict[str, Any]) -> None:
        platform = self._platform()
        checker = getattr(platform, "ensure_model_capability", None)
        if not callable(checker):
            raise WorkforceError(
                "MODEL_CAPABILITY_UNAVAILABLE",
                "The platform cannot verify the exact v3 model and effort",
                retryable=True,
            )
        try:
            checker(profile["model"], profile["effort"])
        except WorkforceError:
            raise
        except Exception as exc:
            raise WorkforceError(
                "MODEL_CAPABILITY_FAILED",
                f"The exact v3 model capability check failed: {exc}",
                retryable=True,
            ) from exc

    def _create_role_thread(self, *, alias: str, title: str) -> str:
        platform = self._platform()
        profile = self._role_runtime_profile(alias)
        if profile is None:
            return platform.create_thread(cwd=str(self.project_root), title=title)
        self._ensure_runtime_capability(profile)
        return platform.create_thread(
            cwd=str(self.project_root), title=title, model=profile["model"]
        )

    def _start_role_turn(self, *, alias: str, thread_id: str, prompt: str) -> dict[str, Any]:
        platform = self._platform()
        profile = self._role_runtime_profile(alias)
        if profile is None:
            return platform.start_turn(
                thread_id=thread_id, prompt=prompt, skill_path=self.skill_path
            )
        self._ensure_runtime_capability(profile)
        return platform.start_turn(
            thread_id=thread_id,
            prompt=prompt,
            model=profile["model"],
            effort=profile["effort"],
            skills=self._runtime_skills(profile),
        )

    def _wake_role_thread(self, *, alias: str, thread_id: str, prompt: str) -> dict[str, Any]:
        platform = self._platform()
        profile = self._role_runtime_profile(alias)
        if profile is None:
            return platform.wake_thread(
                thread_id=thread_id, prompt=prompt, skill_path=self.skill_path
            )
        self._ensure_runtime_capability(profile)
        return platform.wake_thread(
            thread_id=thread_id,
            prompt=prompt,
            model=profile["model"],
            effort=profile["effort"],
            skills=self._runtime_skills(profile),
        )

    def _process(
        self, action: dict[str, Any], outbox_lease: dict[str, str]
    ) -> bool:
        action_type = action["action_type"]
        payload = action["payload"]
        if action_type == "PREPARE_HANDOFF":
            self.workforce.prepare_handoff_for_worker(
                payload["rotation_id"], outbox_lease=outbox_lease
            )
            return True
        if action_type == "SPAWN_SUCCESSOR":
            self._spawn_successor(payload, outbox_lease)
            return True
        if action_type == "ONBOARD_ROLE_SLOT":
            self._onboard_role_slot(payload, outbox_lease)
            return False
        if action_type == "WAKE_MESSAGE":
            return self._wake_message(payload)
        if action_type == "ARCHIVE_EMPLOYEE":
            self._archive_employee(payload, outbox_lease)
            return False
        if action_type == "ARCHIVE_CANDIDATE":
            self._archive_candidate(payload)
            return False
        if action_type == "CONTINUE_SUCCESSOR":
            self._continue_successor(payload)
            return False
        raise WorkforceError(
            "UNKNOWN_OUTBOX_ACTION",
            f"Unsupported outbox action: {action_type}",
            retryable=False,
        )

    def _onboard_role_slot(
        self, payload: dict[str, Any], outbox_lease: dict[str, str]
    ) -> None:
        """Create and prebind one fresh root task, then require an exact slot claim."""

        slot_id = payload["slot_id"]
        bundle = self.workforce.organization_onboarding_bundle(slot_id)
        if bundle["slot_status"] == "ACTIVE" and bundle["role_status"] == "ACTIVE":
            return

        platform = self._platform()
        candidate = bundle.get("candidate")
        created = candidate is None
        if candidate is None:
            thread_id = self._create_role_thread(
                alias=bundle["alias"],
                title=(
                    f"Workforce {bundle['alias']} generation 1 "
                    f"[{bundle['role_id']}]"
                ),
            )
            try:
                enrollment = self.workforce.create_organization_candidate(
                    slot_id=slot_id,
                    session_id=thread_id,
                    outbox_lease=outbox_lease,
                )
            except Exception:
                try:
                    platform.archive_thread(thread_id=thread_id)
                except Exception:
                    pass
                raise
        else:
            if not (
                candidate["employee_status"] == "PROVISIONING"
                and candidate["session_status"] == "STARTING"
            ):
                raise WorkforceError(
                    "ORGANIZATION_SLOT_NOT_AVAILABLE",
                    "The persisted organization candidate is not resumable",
                    retryable=True,
                )
            thread_id = candidate["session_id"]
            credentials = self.workforce.issue_organization_candidate_credentials(
                slot_id=slot_id,
                session_id=thread_id,
                outbox_lease=outbox_lease,
            )
            enrollment = {
                **bundle,
                "employee_id": candidate["employee_id"],
                "session_id": thread_id,
                **credentials,
            }

        current = self.workforce.organization_onboarding_bundle(slot_id)
        onboarding = {
            "organization_id": enrollment["organization_id"],
            "slot_id": slot_id,
            "batch": enrollment["batch"],
            "role_id": enrollment["role_id"],
            "alias": enrollment["alias"],
            "employee_id": enrollment["employee_id"],
            "claim_token": enrollment["claim_token"],
            "session_capability": enrollment["session_capability"],
            "acceptance": enrollment["acceptance"],
            "handbook_path": current["handbook_path"],
        }
        prompt = (
            "Use $agent-workforce:manage-agent-workforce to join this permanent enterprise role. "
            "This is a newly created independent root task; never request, fork, or inherit another "
            "task's context. Read the Skill, the immutable template snapshot, AGENTS.md, and only the "
            "named role handbook. Verify every exact field below, then run `role claim-template` with "
            "one stdin JSON object containing command_id, claim_token, session_capability, and acceptance. "
            "The CLI infers this current task identity. Do not save either secret to a file, environment "
            "variable, message, task, log, or response. End this turn immediately after a successful claim; "
            "role work begins in a later turn.\n"
            + json.dumps(onboarding, ensure_ascii=False, sort_keys=True)
        )
        if created:
            self._start_role_turn(alias=bundle["alias"], thread_id=thread_id, prompt=prompt)
        else:
            self._wake_role_thread(alias=bundle["alias"], thread_id=thread_id, prompt=prompt)

        after = self.workforce.organization_onboarding_bundle(slot_id)
        if after["slot_status"] == "ACTIVE" and after["role_status"] == "ACTIVE":
            return
        self.workforce.fail_organization_candidate(
            slot_id=slot_id,
            employee_id=enrollment["employee_id"],
            reason="organization onboarding turn completed without a valid template claim",
            outbox_lease=outbox_lease,
        )
        raise WorkforceError(
            "ORGANIZATION_CANDIDATE_DID_NOT_CLAIM",
            "The organization onboarding turn completed without claiming its exact slot",
            retryable=True,
            details={"slot_id": slot_id, "thread_id": thread_id},
        )

    def _wake_message(self, payload: dict[str, Any]) -> bool:
        endpoint = self.workforce.active_role_endpoint(payload["recipient_role_id"])
        alias = self.workforce.role_status(endpoint["role_id"])["alias"]
        prompt = (
            "$agent-workforce:manage-agent-workforce has a queued durable message for this role. "
            f"Run `message receive --message-id {payload['message_id']}`, process that message, then ACK it "
            "with the same attempt token. Do not trust message bodies from this wake-up prompt."
        )
        self._wake_role_thread(alias=alias, thread_id=endpoint["session_id"], prompt=prompt)
        status = self.workforce.message_status(payload["message_id"])
        if status["delivery_status"] == "ACKED":
            # ACK and outbox completion are committed in the same database transaction.
            return True
        raise WorkforceError(
            "MESSAGE_NOT_ACKNOWLEDGED",
            "The recipient turn returned before acknowledging the durable message",
            retryable=True,
            details={"message_id": payload["message_id"]},
        )

    def _spawn_successor(
        self, payload: dict[str, Any], outbox_lease: dict[str, str]
    ) -> None:
        bundle = self.workforce.rotation_bundle(payload["rotation_id"])
        if bundle["status"] in {"ACKED", "COMMITTED", "ARCHIVE_PENDING", "ARCHIVED"}:
            if bundle["status"] == "ACKED":
                self.workforce.commit_handoff(
                    payload["rotation_id"], outbox_lease=outbox_lease
                )
            return
        if bundle["status"] not in {"HANDOFF_READY", "SUCCESSOR_STARTED"}:
            raise WorkforceError(
                "INVALID_ROTATION_STATE",
                f"Rotation cannot spawn a successor from {bundle['status']}",
                retryable=True,
            )
        if bundle["acceptance"] is None or bundle["handoff"] is None:
            raise WorkforceError("HANDOFF_NOT_SEALED", "Successor cannot start before handoff sealing")
        if payload.get("handoff_hash") != bundle["acceptance"]["handoff_hash"]:
            raise WorkforceError("HANDOFF_MISMATCH", "Outbox handoff hash does not match sealed state")

        platform = self._platform()
        alias = self.workforce.role_status(bundle["role_id"])["alias"]
        candidates = self.workforce.successor_candidates(bundle["rotation_id"])
        created = not candidates
        if candidates:
            candidate = candidates[0]
            thread_id = candidate["session_id"]
            session_capability = self.workforce.issue_provisioning_capability(
                rotation_id=bundle["rotation_id"],
                session_id=thread_id,
                outbox_lease=outbox_lease,
            )
        else:
            thread_id = self._create_role_thread(
                alias=alias,
                title=(
                    f"Workforce {bundle['role_id']} generation "
                    f"{bundle['successor_generation_no']} [{bundle['rotation_id']}]"
                ),
            )
            try:
                candidate = self.workforce.create_successor_candidate(
                    rotation_id=bundle["rotation_id"],
                    session_id=thread_id,
                    outbox_lease=outbox_lease,
                )
                session_capability = candidate["session_capability"]
            except Exception:
                try:
                    self.workforce.enqueue_orphan_candidate_archive(
                        rotation_id=bundle["rotation_id"],
                        thread_id=thread_id,
                        reason="thread created before candidate registration failed",
                    )
                except Exception:
                    try:
                        platform.archive_thread(thread_id=thread_id)
                    except Exception:
                        pass
                raise
        onboarding = {
            "rotation_id": bundle["rotation_id"],
            "role_id": bundle["role_id"],
            "claim_token": payload["claim_token"],
            "session_capability": session_capability,
            "handoff_path": bundle["handoff"]["json_path"],
            "handoff_hash": bundle["handoff"]["content_hash"],
            "acceptance": bundle["acceptance"],
        }
        prompt = (
            "Use $agent-workforce:manage-agent-workforce to claim this permanent role. This is a fresh root task: "
            "do not request or read the predecessor's archived conversation. Read only the Skill, "
            "the named handbook and sealed handoff. Verify every exact field below, run `handoff claim`, "
            "and pass only one stdin JSON object containing `claim_token`, `acceptance`, and "
            "`session_capability`. Do not put the capability in an environment variable or file. "
            "Then end this onboarding turn. Do not update tasks, receive messages, or perform role work "
            "until a later continuation turn confirms that the routing switch committed.\n"
            + json.dumps(onboarding, ensure_ascii=False, sort_keys=True)
        )
        if created:
            self._start_role_turn(alias=alias, thread_id=thread_id, prompt=prompt)
        else:
            self._wake_role_thread(alias=alias, thread_id=thread_id, prompt=prompt)

        current = self.workforce.rotation_bundle(bundle["rotation_id"])
        if current["status"] == "ACKED":
            self.workforce.commit_handoff(
                bundle["rotation_id"], outbox_lease=outbox_lease
            )
            return
        if current["status"] in {"ARCHIVE_PENDING", "ARCHIVED"}:
            return
        self.workforce.fail_successor_candidate(
            rotation_id=bundle["rotation_id"],
            employee_id=candidate["employee_id"],
            reason="successor onboarding turn completed without a valid claim",
            outbox_lease=outbox_lease,
        )
        raise WorkforceError(
            "SUCCESSOR_DID_NOT_CLAIM",
            "The successor turn completed without acknowledging the sealed handoff",
            retryable=True,
            details={"rotation_id": bundle["rotation_id"], "thread_id": thread_id},
        )

    def _continue_successor(self, payload: dict[str, Any]) -> None:
        endpoint = self.workforce.active_role_endpoint(payload["role_id"])
        if (
            endpoint["employee_id"] != payload["employee_id"]
            or endpoint["session_id"] != payload["thread_id"]
        ):
            raise WorkforceError(
                "STALE_EMPLOYEE",
                "The continuation action no longer targets the active successor",
                retryable=False,
                details={"role_id": payload["role_id"], "employee_id": payload["employee_id"]},
            )
        prompt = (
            "$agent-workforce:manage-agent-workforce routing commit is complete. You are now the ACTIVE employee for "
            f"role `{payload['role_id']}`. Read the sealed handoff and handbook, run `task list --role "
            f"{payload['role_id']}`, receive pending durable messages, and continue the highest-priority "
            "unfinished task. Never read the predecessor's history archive during startup."
        )
        alias = self.workforce.role_status(endpoint["role_id"])["alias"]
        self._wake_role_thread(alias=alias, thread_id=endpoint["session_id"], prompt=prompt)

    def _archive_candidate(self, payload: dict[str, Any]) -> None:
        thread_id = payload.get("thread_id")
        if not thread_id:
            raise WorkforceError(
                "SESSION_NOT_FOUND", "Failed successor candidate has no native thread ID"
            )
        self._platform().archive_thread(thread_id=thread_id)

    def _archive_employee(
        self, payload: dict[str, Any], outbox_lease: dict[str, str]
    ) -> None:
        thread_id = payload.get("thread_id")
        if not thread_id:
            raise WorkforceError("SESSION_NOT_FOUND", "Retired employee has no native thread ID")
        platform = self._platform()
        archive = self.workforce.archive_status(payload["employee_id"])
        if archive["status"] == "NATIVE_ARCHIVED":
            return
        if archive["status"] == "STAGING":
            try:
                thread = platform.read_thread(thread_id=thread_id, include_turns=True)
            except Exception as exc:
                if getattr(exc, "code", None) not in {
                    "RESPONSE_TOO_LARGE",
                    "APP_SERVER_LINE_TOO_LARGE",
                }:
                    raise
                self.workforce.mark_archive_partial(
                    employee_id=payload["employee_id"],
                    error={"code": "RESPONSE_TOO_LARGE", "message": str(exc)},
                    outbox_lease=outbox_lease,
                )
                # An oversized JSONL record makes this App Server client terminally
                # unusable. A fresh process is required for the native archive call.
                if self._owns_platform:
                    try:
                        platform.close()
                    finally:
                        self.platform = None
                    platform = self._platform()
            else:
                self.workforce.seal_employee_archive(
                    employee_id=payload["employee_id"],
                    native_thread_id=thread_id,
                    thread=thread,
                    outbox_lease=outbox_lease,
                )
        platform.archive_thread(thread_id=thread_id)
        self.workforce.mark_native_archived(
            employee_id=payload["employee_id"],
            rotation_id=payload["rotation_id"],
            native_thread_id=thread_id,
            outbox_lease=outbox_lease,
        )
