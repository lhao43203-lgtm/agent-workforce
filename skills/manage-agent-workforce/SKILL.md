---
name: manage-agent-workforce
description: Manage a project-local workforce of persistent functional roles, per-generation employees, versioned tasks, role-ID-routed durable messages, context-compaction retirement, sealed handoffs, fresh successor onboarding, and audited history. Use when Codex needs to initialize or diagnose an Agent Workforce project, register or inspect a role, create or checkpoint a task, delegate through a temporary subagent, send or consume a durable message, rotate a role after compaction, claim or recover a handoff, reconcile interrupted lifecycle work, or inspect historical archives for an explicit audit.
---

# Manage Agent Workforce

Use the bundled CLI as the only mutation boundary. Never edit `workforce.sqlite3`, generated views, handoffs, archives, or publisher manifests directly.

## Resolve paths and identity

Treat the directory three levels above this `SKILL.md` as `<plugin-root>`. Invoke:

```text
python <plugin-root>/scripts/workforce.py --project-root <project-root> <command>
```

The host supplies `CODEX_THREAD_ID` or `CODEX_SESSION_ID`. Never accept, request, or synthesize a sender/session ID as a CLI argument.

Read [CLI protocol](references/cli-protocol.md) before constructing commands. Read [lifecycle protocol](references/lifecycle-protocol.md) for rotation, reliable wake-up, Hook recovery, or degraded operation. Read [architecture and invariants](references/architecture.md) for audits, security decisions, or implementation changes.

## Preserve identity and ownership

- Keep one permanent `role_id` for a function across every generation.
- Give every generation a new `employee_id`; never route to or reuse an old employee ID.
- Address messages to canonical `role_id` values. Treat aliases as input conveniences only.
- Keep one row per task in the unified task table. Treat task events as append-only and versions as monotonic.
- Carry permanent roles only in independent root tasks. Never use a fork as a successor.
- Treat `STALE_EMPLOYEE`, a stale routing epoch, stale row version, or stale attempt token as a final fence. Stop mutating from that task.

## Start or resume a root role

1. Run `doctor`. If state is absent, run `init` once; use `auto` unless the user explicitly requests `fallback`.
2. Run `doctor` again after `init(auto)`. Automatic coordination remains gated at `UNVERIFIED` until the live App Server probe sets it to `READY`.
3. If the fresh root task is unbound, register a new permanent role or claim the supplied sealed handoff.
4. Read role status, list unfinished tasks for the role, and receive queued messages.
5. Continue from task checkpoints, artifacts, and verification state. Do not reconstruct current work from chat history.
6. Persist material progress with the exact task version and a stable `command_id` before reporting it.

## Create and checkpoint tasks

- Persist a task before delegation or substantive work.
- Use a concrete objective, non-empty acceptance criteria, and only `BACKLOG`, `READY`, `IN_PROGRESS`, `BLOCKED`, `DONE`, or `CANCELLED`.
- Supply a stable `command_id` for each logical create/update. The durable role-scoped ledger returns the exact original result for the same command and payload, without another task event or version increase. Reusing the ID for a different command or payload returns `IDEMPOTENCY_CONFLICT`.
- On `VERSION_CONFLICT`, reread the task and merge intentionally; never blindly overwrite.
- While `DRAINING`, only checkpoint, block, finish, or cancel already-owned tasks. Create no task and accept no new work.

## Send and consume durable messages

1. Send to a `role_id` with a stable idempotency key for the logical message and optional `task_id`.
2. Trust the database message body, not text copied into a wake-up prompt.
3. For a wake that names a message, run `message receive --message-id <msg_id>` so no unrelated delivery is leased. Use batch receive only when intentionally draining the inbox.
4. Process the leased message once and keep external effects in a transactional outbox where possible.
5. ACK promptly with the same message ID and `attempt_token`. ACK and wake-action completion commit together. An expired lease is requeued with a fresh one-time token and a runnable wake action.
6. If a wake turn ends without ACK, leave the durable action retryable; never report delivery from the wake call alone.

Delivery is at least once. Retry the identical ACK only while its lease is current, and make handlers idempotent.

## Delegate through temporary subagents

Include exactly one canonical `task_id` in every `spawn_agent` delegation. The parent root task remains the only durable gateway: the child returns results to the parent, and the parent performs task updates, messages, and ACKs.

Do not let a temporary subagent invoke the workforce CLI. Official Hook payloads expose the parent's shared session/turn context and do not provide a separately fenceable child CLI identity. Subagent Hooks record the temporary employee and exclude child compactions; PreToolUse denies known child-turn CLI calls; service fencing rejects temporary, unbound, or stale identities when the host can distinguish them. These are defense-in-depth controls, not independent child identity attribution. A child never holds a permanent role or participates in its retirement count.

## Rotate a permanent role

- Count manual and automatic root-task compactions. `PostCompact` evidence is provisional; App Server reconciliation associates stable `contextCompaction.id` values and deduplicates callbacks. `SessionStart(source=compact)` does not add a second count.
- Keep generations 1 through 30 active. At the 31st unique event, allow the CAS transition to `DRAINING` and one durable rotation job.
- Use the single Stop continuation to update every unfinished task and call `handoff prepare` with structured `decisions`, `assumptions`, `blockers`, `risks`, and `next_actions`. The persistent outbox gate prevents freezing before this continuation is released, even if the Hook or worker restarts.
- Verify the sealed handoff's JSON/Markdown and six acceptance fields: handoff version/hash, handbook version/hash, work revision, and task-set hash.
- Keep onboarding claim-only. The fresh candidate reads the Skill, handbook, and sealed handoff; runs `handoff claim`; then ends the turn without task mutation or inbox receive.
- Let the coordinator commit the first valid claimant atomically. Only after commit may the durable continuation wake the ACTIVE successor to list tasks, receive messages, and continue work.
- Reuse a still-valid provisioning candidate after a retry. Mark a candidate that finishes without claiming as failed and archive it durably. Commit fences and archives every losing candidate.
- Never read the predecessor archive during onboarding.

## Recover in fallback mode

If App Server, authentication, executable access, or trusted Hooks are unavailable:

1. Run `doctor` and `reconcile`; leave outbox actions pending when an external operation is unproven.
2. Follow Hook-injected actions with available desktop task tools. Create a fresh independent root task, never a fork.
3. In that unbound fresh task, run `handoff claim` with the one-time claim token and exact six-field acceptance tuple. The valid capability atomically registers the session as a provisioning candidate and claims the handoff; a mismatch creates no employee.
4. Run `handoff commit <rotation_id>` from the controlled recovery flow, then `reconcile`. Continue role work only after role status shows the new employee ACTIVE.
5. Report the unavailable external capability if archive, wake, or successor continuation remains pending.

Automatic progress is best-effort while the machine and Codex are running and Hooks are trusted. SQLite fencing and durable recovery are authoritative in both modes.

## Inspect health and history

- Treat failed database integrity or custom invariants as fatal.
- Use `runnable_outbox` to distinguish work executable now from delayed `pending_outbox`; inspect `next_outbox_at` before declaring a worker stuck. Any `failed_outbox` makes lifecycle status `DEGRADED` and requires investigation.
- Run `reconcile` after an interrupted lifecycle step. The worker renews project and active-action leases by heartbeat and retries transient failures with bounded durable backoff.
- Verify an archive before reading it. Use `history show` only with an explicit audit reason; access is recorded.
- Treat archives as read-only history, never startup context. They exclude hidden reasoning, encrypted fields, raw tool arguments/results, raw commands/output, working directories, and search queries.

## Finish a turn

- Persist task status, checkpoint, artifacts, and verification with a stable `command_id`.
- ACK every processed message.
- Run `reconcile` after uncertainty and `doctor` before claiming healthy lifecycle state.
- Report canonical IDs the user or another role must reference next.
