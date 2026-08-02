# Agent Workforce CLI protocol

## Envelope and invocation

Every command emits one compact JSON object. Success is:

```json
{"ok":true,"code":"STABLE_CODE","data":{},"nextActions":[]}
```

Failure is:

```json
{"ok":false,"error":{"code":"STABLE_CODE","message":"...","retryable":false,"details":{}}}
```

Exit codes distinguish usage/input (`2`), identity/fencing (`3`), missing records (`4`), conflicts (`5`), and retryable failures (`6`). Do not parse human prose.

Invoke the bundled script with the current trusted Python interpreter and an explicit absolute project root. JSON bodies come from stdin or `--input <path>` and are limited to 1 MiB. No command accepts a sender/session argument; identity comes from `CODEX_THREAD_ID` or `CODEX_SESSION_ID`. `role register` and `device claim` return `session_capability`; coordinator-created successor onboarding supplies one before claim. Normal employee mutations require it in `AGENT_WORKFORCE_SESSION_CAPABILITY`; handoff claim/commit require it in ephemeral stdin JSON and reject secret-bearing `--input` files. The database stores only its hash and still applies employee/epoch fencing.

## Project and roles

`init`

```json
{"mode":"auto"}
```

Use `fallback` only when explicitly selected. `init(auto)` sets `auto_gate=UNVERIFIED`; a successful post-init `doctor` platform probe sets it to `READY`.

`role register`

```json
{"alias":"builder","display_name":"Builder","handbook":{"duties":["Implement and verify"]}}
```

The result includes a unique `session_capability`. Keep it only in the registered root task.

`role status <role-id-or-alias>` has no body.

## Tasks

`task create`

```json
{"objective":"Implement worker","acceptance_criteria":["Tests pass"],"status":"READY","command_id":"create-worker-v1"}
```

`task update <task_id>`

```json
{"expected_version":1,"status":"IN_PROGRESS","checkpoint":"Schema complete","artifacts":[],"verification":{"tests":"pass"},"command_id":"checkpoint-schema-v1"}
```

`task list [--role <role>] [--status <status>] [--limit 100]` has no body.

`command_id` is optional but should be stable for every logical mutation. It is 1-256 characters without controls and is persisted per actor `role_id`, so idempotency survives employee rotation and process restart. Same ID, command type, and payload returns the exact stored result without another row/event/version change. Same ID with a different command type or payload returns `IDEMPOTENCY_CONFLICT`. The active/draining employee fence is checked before replay; a retired employee cannot use an old result to regain write authority. Omitting the field generates a new ID and therefore provides no caller-controlled replay key.

## Messages

`message send <recipient-role>`

```json
{"body":"Review task","idempotency_key":"review-task-v1","task_id":"task_..."}
```

`message receive [--limit 10] [--message-id msg_...]` has no body. Use `--message-id` for a durable wake: it leases only that canonical message. Repeating the exact receive while the same employee's lease is live returns the same attempt; an ACKed message returns an empty list. Batch receive intentionally leases up to `limit` queued messages.

`message ack <message_id>`

```json
{"attempt_token":"attempt_...","handler":"review","result":{"accepted":true}}
```

ACK validates employee, routing epoch, leased employee, token, and lease expiry. It writes the consumption result, message ACK, and `WAKE_MESSAGE` outbox completion in one transaction. Same handler/message/result is idempotent; a different result conflicts.

## Handoffs

`handoff prepare <rotation_id>` accepts an optional body:

```json
{
  "decisions":["Keep the SQLite schema backward compatible"],
  "assumptions":["The project has only one writable device"],
  "blockers":[{"task_id":"task_...","reason":"Waiting for permission"}],
  "risks":["A native archive may require retry"],
  "next_actions":[{"task_id":"task_...","action":"Run the recovery test"}]
}
```

Only those five fields are accepted. Each is an array of strings or finite JSON objects, at most 500 entries; the combined body is limited to 1 MiB. If omitted, blockers derive from BLOCKED task checkpoints and next actions derive from unfinished task checkpoints. Once frozen, repeating the exact notes is idempotent and changing them returns `HANDOFF_NOTES_CONFLICT`.

The result also contains non-secret `data.fallback_onboarding` metadata with `rotation_id`, `role_id`, `handoff_path`, `handoff_hash`, the exact six-field `acceptance` object, and `requires_trusted_prebinding=true`. It deliberately contains no claim token or session capability and cannot enroll an arbitrary task.

`handoff claim <rotation_id>`

```json
{
  "claim_token":"claim_...",
  "session_capability":"session_...",
  "acceptance":{
    "handoff_version":1,
    "handoff_hash":"...",
    "handbook_version":1,
    "handbook_hash":"...",
    "work_revision":4,
    "task_set_hash":"..."
  }
}
```

The current session must already be the exact coordinator/trusted-lifecycle-created PROVISIONING candidate. The handoff token, exact acceptance tuple, and independent `session_capability` in the stdin body must all match. Claim never self-enrolls an unbound task and does not activate the employee. Do not use `--input` for this secret-bearing body.

`handoff commit <rotation_id>` requires ephemeral stdin JSON `{"session_capability":"session_..."}` for a manual controlled recovery; auto mode is coordinator-owned and commits internally. Commit atomically activates the winner, retires the predecessor, advances the epoch, reassigns unfinished tasks, requeues messages, fails losing candidates, seals the handoff as committed, and enqueues archive/continuation actions. Do not use `--input` for the capability.

## Offline device transfer

`device prepare` has no body. Run it only from a fresh source task that is not bound to any employee. It rejects zero roles, active subagents, unfinished rotations, live leases/machine actions, and unfinished tasks without checkpoints. It requires App Server read/archive access, seals each role handoff and portable archive, natively archives every source role task, freezes successor creation, requeues unacknowledged deliveries, fences the source, checkpoints WAL, and hashes all managed files.

Success returns:

```json
{
  "transfer_id":"xfer_...",
  "transfer_token":"transfer_...",
  "manifest_hash":"<sha256>",
  "manifest_path":"transfers/xfer_.../manifest.json",
  "copy_ready":true,
  "roles":[{"role_id":"role_...","rotation_id":"rot_..."}],
  "portability_warnings":[]
}
```

An interrupted source preparation is resumed by the same exact command from any fresh unbound controller task on the owning source device. After a completed seal, replay is strictly read-only and returns the identical receipt without App Server access. The token is an offline migration capability; its recovery copy is held in source-device private state outside the project. `AGENT_WORKFORCE_DEVICE_STATE_DIR` is rejected when its canonical path is inside the project or traverses a reparse point. Do not put the token in task checkpoints, messages, handoffs, or archives. `portability_warnings` reports likely absolute paths in task business fields without rewriting them. Copy the full project only after `copy_ready=true`, all project processes are closed, and no SQLite WAL/SHM sidecar is included.

`device claim <canonical-role_id>` requires exactly:

```json
{
  "transfer_id":"xfer_...",
  "transfer_token":"transfer_...",
  "manifest_hash":"<sha256>"
}
```

Run one claim from each fresh unbound target root task using the exact plugin/schema version that produced the export. The first valid target atomically changes device ownership and increments `ownership_epoch`; each role claim creates a new `employee_id`, preserves `role_id`, increments the role routing epoch once, consumes the sealed handoff, and reassigns unfinished tasks. The result includes `session_capability` plus a verified `onboarding` object containing handbook/handoff paths, hashes, and acceptance. Preserve these in that task; after the project becomes ACTIVE, read the two files before doing role work. The project remains `IMPORTING` until all transfer rotations are `ARCHIVED`, then becomes `ACTIVE`. The same claimant task may replay its exact claim after an ACK/commit/finalization crash; another task or role is fenced. Upgrade the plugin only after import is ACTIVE.

## History and recovery

`history verify <employee_id>` has no body.

`history show <employee_id>` requires:

```json
{"reason":"explicit audit purpose"}
```

`doctor` has no body. Key fields are:

- `database_status`: `PASS` only when SQLite integrity, foreign keys, and custom invariants pass;
- `mode` and `auto_gate`: automatic-mode configuration and hard gate;
- `ownership`: project ID, owning/current device IDs, `ACTIVE|MOVING|EXPORTED|IMPORTING` state, ownership epoch, active transfer, and whether this installation matches;
- `pending_outbox`: delayed plus currently leased/pending durable actions;
- `runnable_outbox`: pending actions whose `available_at` is due now;
- `next_outbox_at`: earliest delayed pending action;
- `failed_outbox`: failed actions; recoverable App Server/authentication classes can be auditably requeued by `reconcile`, while protocol/integrity failures require investigation;
- `lifecycle_status`: `DEGRADED` when failed outbox actions exist.

`reconcile` has no body. It releases expired leases, requeues expired messages and wake actions, auditably retries only classified recoverable external failures, seals or verifies recoverable files, marks corrupt archives partial, and reports invariant violations. It does not retry permanent protocol/corruption failures or invent external success.

## Error handling

- `IDENTITY_REQUIRED` / `UNBOUND_SESSION`: register a new role or wait for a trusted successor/device-claim flow; never forge identity.
- `SUCCESSOR_NOT_PREBOUND`: keep the rotation pending until App Server or another trusted lifecycle path binds the fresh successor task.
- `STALE_EMPLOYEE`: stop mutations and route to the current holder.
- `VERSION_CONFLICT`: reread current task state and merge intentionally.
- `IDEMPOTENCY_CONFLICT`: use the original payload or a new logical key.
- `STALE_ATTEMPT`: discard the old token and receive the redelivered message.
- `HANDOFF_MISMATCH` / `HANDOFF_INVALID`: reread and verify sealed files and all six acceptance fields.
- `DEVICE_PREPARE_REQUIRES_CONTROLLER`: rerun source preparation from a fresh unbound migration-controller task.
- `DEVICE_CHECKPOINTS_REQUIRED` / `DEVICE_TRANSFER_BUSY`: checkpoint unfinished work and finish active subagents, rotations, leases, or machine actions before retrying.
- `PROJECT_MOVED`: the sealed source is permanently read-only; continue only from the copied target.
- `DEVICE_MISMATCH`: this copy was not claimed by the current installation; use the exact sealed transfer capability, never edit ownership rows.
- `MANIFEST_*`: stop; the copied managed state is missing, changed, or corrupt. Make a new copy from the sealed source rather than bypassing verification.
- `ROLE_NOT_ROUTABLE`, `APP_SERVER_*`, or another retryable error: leave outbox state pending and run `reconcile` later.
