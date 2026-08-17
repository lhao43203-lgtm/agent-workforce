# Lifecycle and recovery protocol

## Compaction threshold and Stop gate

1. `PostCompact(manual|auto)` writes a turn-keyed PROVISIONAL event for the current permanent root. Duplicate callbacks and known temporary-subagent turns do not count.
2. The App Server worker reads stable `contextCompaction.id` values from root history. It associates new stable IDs with oldest provisional rows before inserting missing confirmed rows, so `SessionStart(source=compact)` and duplicate callbacks do not double count.
3. Events 1 through 30 leave the employee ACTIVE. At event 31, one short transaction records the event, CAS-fences the employee to `DRAINING`, marks the role `ROTATING`, creates one rotation/token, and inserts `PREPARE_HANDOFF` behind a durable future `available_at` gate.
4. The first Stop while DRAINING requests exactly one continuation. The retiring employee checkpoints unfinished tasks and calls `handoff prepare` with decisions, assumptions, blockers, risks, and next actions.
5. The continued Stop releases the persistent prepare gate and does not block that continuation again. If the employee already prepared explicitly, the same durable state converges. A worker or Hook restart cannot bypass the durable gate before release.

Fallback uses provisional evidence as the available durable count. When App Server becomes available, stable-ID reconciliation confirms/deduplicates that evidence. Temporary employees always return `counted=false` and start no role rotation. Every new root employee starts at zero.

## Enterprise organization onboarding

Organization bootstrap is a separate initial-onboarding saga; it never fakes a predecessor rotation or employee. It saves one immutable `enterprise-web-saas-14` snapshot. Version 3 creates 15 PAUSED roles with MISSING slots and inserts durable `ONBOARD_ROLE_SLOT` work for the seven governance slots; explicit versions 1 and 2 retain their legacy behavior. The coordinator:

1. leases one slot action and confirms all prior batches are ACTIVE with exact expected handbooks;
2. calls App Server `thread/start` for a fresh independent root—never `thread/fork`;
3. pre-binds one PROVISIONING employee/session and delivers a one-time token, independent session capability, and the exact organization/template/slot/role/handbook/managed-policy acceptance tuple;
4. requires the candidate to read the Skill, saved snapshot, and its own handbook, run only `role claim-template`, and end the claim turn;
5. accepts the first exact claimant in one fenced transaction, making employee, role pointer, slot, and onboarding job ACTIVE; and
6. archives and retries candidates that fail, duplicate, or finish without claiming.

For version 3, after all seven governance slots activate, the same transaction unlocks the four development jobs; after those activate, it unlocks the four operations jobs. Only after all 15 activate does the organization become ACTIVE. Versions 1 and 2 retain their saved batch behavior. A thread response, turn response, or missing wake is never treated as role activation without the database claim. Every v3 dispatch carries the exact Sol/ultra profile; the six code aliases also receive the execution Skill, while the orchestrator receives the orchestration Skill.

Fallback keeps slots and jobs durable. The original unbound bootstrap controller, or the current active `delivery-manager`, may issue a one-time ticket only after a fresh independent target exists, binding the ticket to that host-supplied target session. The target receives credentials ephemerally and runs the same claim-only protocol. The issuer cannot target itself, no caller may invent identity, `--input` is forbidden, and batch order still applies. See [organization protocol](organization-protocol.md).

## Freeze, seal, and successor saga

1. Freeze captures immutable role work revision, routing epoch, handbook version/hash, unfinished task set and versions, pending messages, task checkpoints/artifacts/verification, and structured notes. For `engineering-orchestrator`, those task artifacts include current orchestration packet paths/hashes, Skill selections/candidate states, and Graphify map state; archives remain historical and are never loaded as successor context.
2. Write versioned JSON and Markdown through temp files, flush/fsync, SHA-256, atomic rename, then mark the database handoff `SEALED`. Reconciliation verifies both representations and repairs only a safe pre-claim sealed file from the database snapshot.
3. The worker uses `thread/start` to create a fresh independent root task. Never use `thread/fork`.
4. Reuse an existing PROVISIONING/STARTING candidate on a retry. The onboarding turn reads only the Skill, handbook, and named sealed handoff, verifies the token plus six acceptance fields, runs `handoff claim`, and ends. It must not mutate tasks, receive messages, or begin role work.
5. If onboarding returns without a valid claim, fail the candidate/session, enqueue `ARCHIVE_CANDIDATE`, and retry durably. If a thread exists before candidate registration fails, archive that orphan durably or best-effort immediately.
6. The first valid claimant changes the rotation to `ACKED`; this does not yet grant role authority.
7. Commit atomically retires the predecessor, activates the winner, increments routing epoch once, changes the role pointer, reassigns/version-bumps unfinished tasks, requeues unacknowledged messages, marks the handoff committed, fails losing candidates, and inserts archive plus `CONTINUE_SUCCESSOR` actions.
8. Only the continuation wake tells the ACTIVE successor to list tasks, receive messages, and resume work. The predecessor archive is never startup input.
9. Export allowlisted visible history and then call native thread archive. Archive failure leaves the committed role intact and retries from `ARCHIVE_PENDING`; an oversized App Server record produces an explicitly PARTIAL portable archive and uses a fresh App Server client for native archive.

In degraded mode, claim never self-enrolls an unbound root session. A coordinator or another trusted lifecycle path must first bind the exact PROVISIONING task and deliver an independent session capability inside that task. Claim/commit receive that capability only through ephemeral stdin JSON; the Hook rejects `--input` files for these secrets. Claim also requires the handoff token and exact acceptance tuple. Without trusted pre-binding, the rotation remains pending. Manual commit remains a controlled recovery action and must be followed by `reconcile` and an ACTIVE role-status check before work continues.

## Offline device move

1. A fresh unbound source controller calls `device prepare`; a bound employee is rejected so no role archives its own active turn.
2. In one fenced setup transaction, validate nonempty/ready roles, no active subagents or prior rotations/leases/machine actions, and durable checkpoints for every unfinished task. Change ownership `ACTIVE → MOVING` and create one `DEVICE_MOVE` rotation per role.
3. Seal each handoff, read and allowlist each old root's visible history, seal its portable archive, and call native archive while still on the source installation. If an archive response is lost, confirm the ID through paginated `thread/list(archived=true)` before recording success. Any interruption leaves `MOVING` and is replayable from another unbound source controller.
4. Freeze source successor actions, requeue unacknowledged deliveries, set automatic gate `UNVERIFIED`, CAS to `EXPORTED`, checkpoint/truncate WAL, and atomically write a manifest hashing the database and all managed files. Finalization is single-winner; completed replay is byte-preserving. `copy_ready=true` is the only copy authorization.
5. Close all project processes before copying. The target rejects copied SQLite WAL/SHM sidecars and checks sealed bytes before SQLite can recover untrusted state. Use the exact export schema version, verify the full manifest and one-time token before the first write, then CAS ownership to `IMPORTING`, bind the target installation, increment ownership epoch once, close old sessions, clear machine leases, and keep normal work fenced.
6. One fresh target root task runs the exact `device claim <role_id>` for each role. Claim/commit preserves `role_id`, creates a unique successor `employee_id`, advances routing epoch, reassigns tasks, and uses the source-sealed archive without calling any old source thread ID.
7. Each successful claim returns the verified handbook/handoff paths and hashes plus its session capability. Only after every transfer rotation is `ARCHIVED` does ownership become `ACTIVE`; each successor then reads those onboarding files before work. The target auto gate stays `UNVERIFIED` until `doctor` passes. The old source remains `PROJECT_MOVED`.

If the sealed export uses schema 8, the target must first use Agent Workforce 0.1.1 for every claim and reach ACTIVE. Only then may it install 0.3.0 and migrate to schema 9. The schema 9 implementation must never rewrite or bypass a schema 8 sealed manifest during first import.

This is at-most-one-writable-copy operational discipline, not real-time replication. A stale copy made before source sealing has no remote fence.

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
- The first full App Server sync stores a session baseline and ignores stable compaction IDs from before role registration. If provisional Hook rows already exist, only the newest matching stable IDs are associated; later unseen IDs count normally.
- `Stop` permits one checkpoint continuation and releases its durable gate on the continued Stop.
- `PreToolUse` is defense in depth. SQLite epoch/version/token/lease fencing remains authoritative.
- For an exact bundled mutation from the current active permanent root, `PreToolUse` requires host-supplied `turn_id` and `tool_use_id`, rotates the session capability, injects it only into the approved subprocess, and records hashes rather than the secret. The CLI atomically consumes that Hook-scoped capability on first authentication. Missing host identity, stale/temporary/unbound employees, non-static wrappers, and replay fail closed. Wake and continuation prompts never ask the model to retain or recover a capability.
- For template projects, `PreToolUse` consults organization ownership. It denies confidently parsed out-of-scope file writes and, in v3, every direct or wrapped Git command for every role. `release-manager` uses only the capability-scoped managed Git Broker. Ambiguous non-Git shell/script effects are recorded as audit events for release review; the Hook does not claim complete arbitrary-script analysis.
- `PreToolUse Agent` requires exactly one canonical `task_id`; `SubagentStart/Stop` record temporary runs and prevent their compactions from counting.
- Official child Hooks share parent session/turn identity. Temporary agents must use the parent task gateway and never invoke the CLI; known child-turn CLI attempts are denied, but independent child-process attribution is unavailable in the current platform integration.
- Installing, enabling, or changing the plugin does not trust its Hooks. Review the exact hash with `/hooks`; disabled/untrusted Hooks force degraded operation.

## Durable worker and recovery

The event worker holds one project SQLite lease and one active outbox lease. A heartbeat renews both during slow App Server calls. Losing either lease fences completion. Actions use idempotency keys; retries reuse durable candidates and state rather than assuming a prior external call failed.

After each action, distinguish:

- runnable work: PENDING and `available_at <= now`;
- delayed work: PENDING with future `available_at`;
- leased work: owned until heartbeat/expiry;
- failed work: a classified external recovery may be auditably requeued by `reconcile`; protocol, integrity, and other permanent errors remain FAILED for investigation. A permanently exhausted v3 legacy `WORK_REQUEST` is dead-lettered only when its missing historical declaration fields (`schema_version` and, if absent, `required_approvals`) are the sole envelope defects and its sender-bound source task is evidence-complete `DONE`; reconciliation validates schema 1 with an empty approval list, preserves the original failure, records the decision, and never fabricates an ACK.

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
2. Treat `data.fallback_onboarding` from the retiring task as non-secret diagnostic metadata; it does not authorize task creation or claim.
3. If a trusted lifecycle path already pre-bound the successor, use only the handoff token and independent session capability delivered inside that exact task, then perform the controlled claim/commit flow.
4. Otherwise leave the successor action pending. Do not accept a caller-selected task ID or report wake, creation, continuation, portable archive, or native archive as successful without durable evidence.
5. Tell the user which trusted App Server/Hook capability must return if the saga remains pending.

Initial organization onboarding has its own narrow manual fallback: the original bootstrap controller, or the current active `delivery-manager`, may bind one one-time ticket to an already-created fresh independent target session. This exception does not authorize manual successor rotation, arbitrary task enrollment, ticket self-claim, or bypass of batch/acceptance fencing.

Automatic wake-up and rotation cannot run while the application or machine is off. "Unlimited rotation" means no application-level generation limit, not unlimited storage, concurrency, or platform availability.
