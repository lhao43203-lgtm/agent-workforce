# Lifecycle and recovery protocol

## Compaction threshold and Stop gate

1. `PostCompact(manual|auto)` writes a turn-keyed PROVISIONAL event for the current permanent root. Duplicate callbacks and known temporary-subagent turns do not count.
2. The App Server worker reads stable `contextCompaction.id` values from root history. It associates new stable IDs with oldest provisional rows before inserting missing confirmed rows, so `SessionStart(source=compact)` and duplicate callbacks do not double count.
3. Events 1 through 30 leave the employee ACTIVE. At event 31, one short transaction records the event, CAS-fences the employee to `DRAINING`, marks the role `ROTATING`, creates one rotation/token, and inserts `PREPARE_HANDOFF` behind a durable future `available_at` gate.
4. The first Stop while DRAINING requests exactly one continuation. The retiring employee checkpoints unfinished tasks and calls `handoff prepare` with decisions, assumptions, blockers, risks, and next actions.
5. The continued Stop releases the persistent prepare gate and does not block that continuation again. If the employee already prepared explicitly, the same durable state converges. A worker or Hook restart cannot bypass the durable gate before release.

Fallback uses provisional evidence as the available durable count. When App Server becomes available, stable-ID reconciliation confirms/deduplicates that evidence. Temporary employees always return `counted=false` and start no role rotation. Every new root employee starts at zero.

## Freeze, seal, and successor saga

1. Freeze captures immutable role work revision, routing epoch, handbook version/hash, unfinished task set and versions, pending messages, task checkpoints/artifacts/verification, and structured notes.
2. Write versioned JSON and Markdown through temp files, flush/fsync, SHA-256, atomic rename, then mark the database handoff `SEALED`. Reconciliation verifies both representations and repairs only a safe pre-claim sealed file from the database snapshot.
3. The worker uses `thread/start` to create a fresh independent root task. Never use `thread/fork`.
4. Reuse an existing PROVISIONING/STARTING candidate on a retry. The onboarding turn reads only the Skill, handbook, and named sealed handoff, verifies the token plus six acceptance fields, runs `handoff claim`, and ends. It must not mutate tasks, receive messages, or begin role work.
5. If onboarding returns without a valid claim, fail the candidate/session, enqueue `ARCHIVE_CANDIDATE`, and retry durably. If a thread exists before candidate registration fails, archive that orphan durably or best-effort immediately.
6. The first valid claimant changes the rotation to `ACKED`; this does not yet grant role authority.
7. Commit atomically retires the predecessor, activates the winner, increments routing epoch once, changes the role pointer, reassigns/version-bumps unfinished tasks, requeues unacknowledged messages, marks the handoff committed, fails losing candidates, and inserts archive plus `CONTINUE_SUCCESSOR` actions.
8. Only the continuation wake tells the ACTIVE successor to list tasks, receive messages, and resume work. The predecessor archive is never startup input.
9. Export allowlisted visible history and then call native thread archive. Archive failure leaves the committed role intact and retries from `ARCHIVE_PENDING`; an oversized App Server record produces an explicitly PARTIAL portable archive and uses a fresh App Server client for native archive.

In degraded mode, a valid one-time claim token and exact acceptance tuple may atomically enroll a fresh unbound root session as the candidate and claim it. Invalid files, token, state, or acceptance create no candidate. Manual commit remains a controlled recovery action and must be followed by `reconcile` and an ACTIVE role-status check before work continues.

## Reliable role messaging

1. `message send` resolves the recipient `role_id`, then inserts the message, delivery row, and `WAKE_MESSAGE` action in one transaction. A sender-role idempotency key maps to exactly one payload hash.
2. The worker resolves the role's current employee/session and wakes that task with the message ID only; the wake prompt is not the trusted body.
3. The recipient runs `message receive --message-id <msg_id>`. The database leases only that message to the current employee and returns an unguessable attempt token and expiry. Repeating receive during the same live lease returns the same attempt.
4. The handler applies idempotent database effects and ACKs with the exact token. Consumption ledger, delivery/message ACK, and wake-action completion commit together.
5. A wake turn that returns without ACK raises a retryable coordinator error. The action remains pending with backoff.
6. An expired lease clears its old token, queues the delivery again, and reopens a DONE/FAILED wake action. Old employee epochs and old tokens cannot ACK after handoff or redelivery.

The protocol is at least once. Keep arbitrary external effects in a transactional outbox; the plugin does not promise strict exactly once outside its database.

## Hook behavior

- Uninitialized projects have no Hook side effects.
- `SessionStart` and `UserPromptSubmit` reconcile state, launch the worker only when the auto gate is READY, and inject pending actions when degraded.
- `PostCompact` records fast provisional evidence. `SessionStart(source=compact)` reconciles but never increments independently.
- `Stop` permits one checkpoint continuation and releases its durable gate on the continued Stop.
- `PreToolUse` is defense in depth. SQLite epoch/version/token/lease fencing remains authoritative.
- `PreToolUse Agent` requires exactly one canonical `task_id`; `SubagentStart/Stop` record temporary runs and prevent their compactions from counting.
- Official child Hooks share parent session/turn identity. Temporary agents must use the parent task gateway and never invoke the CLI; known child-turn CLI attempts are denied, but independent child-process attribution is unavailable in v1.
- Installing, enabling, or changing the plugin does not trust its Hooks. Review the exact hash with `/hooks`; disabled/untrusted Hooks force degraded operation.

## Durable worker and recovery

The event worker holds one project SQLite lease and one active outbox lease. A heartbeat renews both during slow App Server calls. Losing either lease fences completion. Actions use idempotency keys; retries reuse durable candidates and state rather than assuming a prior external call failed.

After each action, distinguish:

- runnable work: PENDING and `available_at <= now`;
- delayed work: PENDING with future `available_at`;
- leased work: owned until heartbeat/expiry;
- failed work: permanent error requiring investigation.

Transient failures receive a five-second durable backoff. The short-lived launcher drains runnable actions, waits/retries bounded delays up to 60 seconds, may schedule another hidden short process, and exits. Long-dated Stop gates wait for a lifecycle Hook/reconcile release. It is not a Windows service.

Run `reconcile` after interruption. It:

- releases expired outbox and message-delivery leases safely; an acquiring worker can replace an expired project lease;
- requeues expired messages and targeted wake actions;
- completes or verifies staging/sealed handoff files;
- detects database/file hash mismatch and repairs only safe pre-claim handoffs;
- verifies archives and marks corrupt/incomplete ones PARTIAL;
- preserves all task, message, event, employee, rotation, and audit history.

Run `doctor` to distinguish `pending_outbox`, `runnable_outbox`, `next_outbox_at`, and `failed_outbox`. Database failure or invariant violations are fatal; failed outbox work makes lifecycle status DEGRADED.

## Degraded operation

Automatic mode requires executable access, App Server initialize/authentication, a running app, `auto_gate=READY`, and trusted Hooks. If any layer is unavailable:

1. Preserve pending actions and run `doctor` plus `reconcile`.
2. Use available desktop task tools to wake existing tasks or create a fresh independent successor task.
3. Use the sealed capability-bound claim flow, then controlled commit and reconciliation.
4. Do not report wake, successor creation, continuation, portable archive, or native archive as successful without durable evidence.
5. Tell the user which platform capability must return if the saga remains pending.

Automatic wake-up and rotation cannot run while the application or machine is off. "Unlimited rotation" means no application-level generation limit, not unlimited storage, concurrency, or platform availability.
