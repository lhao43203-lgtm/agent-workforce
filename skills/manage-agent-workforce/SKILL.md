---
name: manage-agent-workforce
description: Manage persistent functional-agent registration, versioned task ledgers, role-ID-routed reliable messaging, context-compaction retirement, sealed handoffs, immutable history archives, and fresh successor onboarding. Use when Codex needs to initialize or inspect a workforce, register a permanent role or temporary subagent, create or resume a task, communicate with another role, checkpoint work, retire or replace an employee, claim a handoff, verify history, or recover lifecycle state after restart.
---

# Manage Agent Workforce

Use the bundled CLI as the only mutation boundary. Never edit `workforce.sqlite3`, generated views, handoffs, or archives directly.

## Resolve paths

Treat the directory three levels above this `SKILL.md` as `<plugin-root>`. Invoke:

```text
python <plugin-root>/scripts/workforce.py --project-root <project-root> <command>
```

The host supplies `CODEX_THREAD_ID` or `CODEX_SESSION_ID`. Never accept, request, or synthesize a sender/session ID as a CLI argument.

Read [CLI protocol](references/cli-protocol.md) before constructing a command. For rotation, Hook recovery, or degraded operation, also read [lifecycle protocol](references/lifecycle-protocol.md). For audits or implementation changes, read [architecture and invariants](references/architecture.md).

## Preserve identities

- A permanent function keeps one stable `role_id` forever.
- Every generation receives a new `employee_id`; never reuse or route by an old employee ID.
- Address messages to a canonical `role_id`. Aliases are input conveniences only.
- Keep one row per task in the unified task table. Use append-only task events and monotonic versions.
- A temporary subagent is an employee behind its parent's task gateway. It cannot hold a permanent role and its compactions never count toward retirement.
- Before calling `spawn_agent`, include exactly one canonical `task_id` in the delegated message. The PreToolUse Hook records that gateway authorization; the official SubagentStart payload does not contain a task ID and is matched to this authorization by parent turn.

## Start or resume work

1. Run `doctor`. If the project is uninitialized, run `init` once; default to `auto` unless the user explicitly requests fallback, then run `doctor` again. `init(auto)` leaves the automatic worker gated as `UNVERIFIED`; only a passing post-init `doctor` changes it to `READY`.
2. If this root task has no binding, register a permanent role or claim the supplied sealed handoff. A permanent role must use an independent root task.
3. Read role status, list unfinished tasks for the role, and receive queued messages.
4. Continue from the newest task checkpoint and verification state. Do not reconstruct current state from chat history.
5. After material progress, update the task with the exact expected version, checkpoint, artifacts, and verification result.

## Create and update tasks

- Persist a task before delegating or starting substantive work.
- Record a concrete objective and non-empty acceptance criteria.
- Use only `BACKLOG`, `READY`, `IN_PROGRESS`, `BLOCKED`, `DONE`, or `CANCELLED`.
- On `VERSION_CONFLICT`, read the current task and reconcile intentionally; never blindly overwrite.
- A draining employee may only finish a checkpoint and prepare its handoff. A quiesced or retired employee must stop all task mutations.

## Send and consume messages

1. Send to `role_id` with a stable idempotency key for the logical message and optional `task_id`.
2. The system persists the message and wake action before attempting delivery.
3. Receive returns an `attempt_token`. Process the message once, keeping external effects in a transactional outbox where applicable.
4. ACK promptly with the same message ID, attempt token, handler, and result. Delivery attempts have a recoverable lease; after expiry, the old token is stale and the message may be redelivered. Retry the identical ACK after uncertainty only while its lease is current.
5. Treat `STALE_EMPLOYEE`, `STALE_ATTEMPT`, and a replaced routing epoch as final fencing signals; do not retry from the retired task.

## Rotate a permanent role

- Count only stable root-thread `contextCompaction.id` values when App Server is available. Hook-only evidence is provisional and later reconciled.
- Compactions 1–30 do not rotate. The 31st unique event changes the employee to `DRAINING` and creates one durable rotation job.
- Prepare the handoff when instructed. Ensure every unfinished task has a current checkpoint, next action, artifacts, and verification evidence.
- At the threshold, use the single Stop continuation to update existing task checkpoints. Do not create or receive new work while `DRAINING`; after that continuation, the durable worker may freeze the snapshot if the employee did not prepare it explicitly.
- A successor must be a fresh independent root task. It reads only this Skill, the versioned handbook, sealed handoff, current task rows, and queued messages—never the predecessor archive.
- Claim only after the six exact acceptance fields match: handoff version/hash, handbook version/hash, work revision, and task-set hash.
- The coordinator commits the first valid claimant atomically. Duplicate candidates must stop; retired employees can never reclaim the role.

## Handle degraded mode

If Hooks, App Server, authentication, or executable access is unavailable:

1. Keep database and outbox state pending; do not invent a successful wake, spawn, or archive.
2. Run `doctor` and `reconcile`.
3. Follow Hook-injected actions using available desktop task tools, always creating a fresh independent successor task rather than forking.
4. Tell the user which external capability remains unavailable if the saga still cannot advance.

Automatic progress is best-effort while Codex is open and Hooks are trusted. The database fencing and recovery protocol remain authoritative.

## Access history

- Verify an archive before reading it.
- Use `history show` only with an explicit audit reason; the access is recorded.
- Archives are read-only historical evidence. Never use them to onboard a successor.
- Never archive hidden reasoning, encrypted fields, raw tool arguments, or raw tool results. Retain visible messages, plans, safe tool summaries, references, and hashes only.

## Finish a turn

Before reporting completion:

- Update task status/checkpoint and verification.
- ACK processed messages.
- Run `reconcile` after any interrupted lifecycle step.
- Run `doctor`; do not claim healthy state when database integrity or invariants fail.
- Report canonical IDs for any role, employee, task, message, or rotation the user must reference next.
