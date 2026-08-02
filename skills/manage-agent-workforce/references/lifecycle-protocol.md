# Lifecycle and recovery protocol

## Normal event flow

1. `PostCompact` stores a provisional root-thread event. At the threshold it defers the worker until the one allowed Stop continuation has recorded final checkpoints; earlier compactions may start the short-lived project worker in auto mode.
2. The worker reads visible App Server history, associates stable `contextCompaction.id` values, and deduplicates callbacks.
3. At count 31, one transaction fences the current employee, marks the role rotating, creates one rotation, and writes `PREPARE_HANDOFF` to the outbox.
4. Freeze captures the exact role work revision, handbook version/hash, unfinished task set and versions, pending messages, artifacts, next actions, and verification.
5. JSON and Markdown are written through temp-file, fsync, SHA-256, atomic rename, then database seal.
6. `thread/start` creates an independent root task. Never use `thread/fork`.
7. The first candidate that verifies the complete acceptance tuple and claim token wins. Commit retires the old employee, activates the successor, increments the routing epoch once, reassigns unfinished tasks, and requeues unacknowledged deliveries in one transaction.
8. Portable visible history is allowlist-filtered and sealed. Native thread archive happens afterward. Archive failure leaves `ARCHIVE_PENDING` without rolling back role ownership.

## Hook behavior

- Uninitialized projects have zero Hook side effects.
- `SessionStart(source=compact)` reconciles and injects context; it does not add a second count.
- `Stop` may request one continuation for a draining employee. It never loops indefinitely.
- `PreToolUse` is only an advisory fence. SQLite routing-epoch and row/token comparisons are the authority.
- Temporary subagents require an existing canonical `task_id` in the parent `spawn_agent` request. PreToolUse persists the gateway before the official task-ID-less SubagentStart callback. They communicate through the parent, never hold the role pointer, and same-turn compactions never count.
- Hook installation or modification requires user trust again. Disabled or untrusted Hooks cause degraded mode, not data loss.

## Durable recovery

Run `reconcile` after process interruption. It:

- expires abandoned outbox leases;
- expires abandoned message delivery leases and requeues them with a fresh one-time attempt token;
- regenerates staging handoff files from the database snapshot;
- verifies sealed handoff files, deterministically repairs pre-claim file loss, and refuses a claimant if hashes still differ;
- verifies sealed archives and marks corrupt/incomplete ones partial;
- preserves every task, message, event, employee, and rotation record.

The worker uses a project-scoped SQLite lease, so repeated Hook launches converge on one active coordinator. External operations use outbox leases and idempotency keys. A stale worker cannot complete a replaced lease.

## Degraded mode

Auto mode requires an executable Codex CLI, an App Server initialize handshake, valid authentication/configuration, trusted Hooks, and a running app environment. When any dependency is unavailable:

- keep wake/spawn/archive actions pending;
- expose `DEGRADED` status and the failing layer;
- use Hook-injected instructions plus available desktop task tools to continue the same saga;
- never report delivery, successor creation, or archive success without durable evidence.

Automatic wake-ups and retirement cannot occur while the application and machine are off. “Unlimited rotation” means no business generation cap; storage, concurrency, runtime, and platform limits still apply.
