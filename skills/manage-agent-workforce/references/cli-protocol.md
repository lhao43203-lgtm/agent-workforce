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

Invoke `python <plugin-root>/scripts/workforce.py --project-root <project-root> ...`. JSON bodies come from stdin or `--input <path>` and are limited to 1 MiB. No command accepts a sender/session argument; identity comes from `CODEX_THREAD_ID` or `CODEX_SESSION_ID`.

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
  "assumptions":["The project remains single-machine"],
  "blockers":[{"task_id":"task_...","reason":"Waiting for permission"}],
  "risks":["A native archive may require retry"],
  "next_actions":[{"task_id":"task_...","action":"Run the recovery test"}]
}
```

Only those five fields are accepted. Each is an array of strings or finite JSON objects, at most 500 entries; the combined body is limited to 1 MiB. If omitted, blockers derive from BLOCKED task checkpoints and next actions derive from unfinished task checkpoints. Once frozen, repeating the exact notes is idempotent and changing them returns `HANDOFF_NOTES_CONFLICT`.

`handoff claim <rotation_id>`

```json
{
  "claim_token":"claim_...",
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

In auto mode, the current session is a coordinator-created PROVISIONING candidate. In fallback, a fresh unbound independent root session may present the valid one-time token and exact acceptance tuple; enrollment and claim then occur atomically, so invalid input creates no candidate. Claim does not activate the employee.

`handoff commit <rotation_id>` has no body. It is coordinator-owned in auto mode and is used manually only in a controlled fallback recovery. Commit atomically activates the winner, retires the predecessor, advances the epoch, reassigns unfinished tasks, requeues messages, fails losing candidates, seals the handoff as committed, and enqueues archive/continuation actions.

## History and recovery

`history verify <employee_id>` has no body.

`history show <employee_id>` requires:

```json
{"reason":"explicit audit purpose"}
```

`doctor` has no body. Key fields are:

- `database_status`: `PASS` only when SQLite integrity, foreign keys, and custom invariants pass;
- `mode` and `auto_gate`: automatic-mode configuration and hard gate;
- `pending_outbox`: delayed plus currently leased/pending durable actions;
- `runnable_outbox`: pending actions whose `available_at` is due now;
- `next_outbox_at`: earliest delayed pending action;
- `failed_outbox`: permanently failed actions requiring investigation;
- `lifecycle_status`: `DEGRADED` when failed outbox actions exist.

`reconcile` has no body. It releases expired leases, requeues expired messages and wake actions, seals or verifies recoverable files, marks corrupt archives partial, and reports invariant violations. It does not invent external success.

## Error handling

- `IDENTITY_REQUIRED` / `UNBOUND_SESSION`: register a new role or use the fresh-session handoff claim flow; never forge identity.
- `STALE_EMPLOYEE`: stop mutations and route to the current holder.
- `VERSION_CONFLICT`: reread current task state and merge intentionally.
- `IDEMPOTENCY_CONFLICT`: use the original payload or a new logical key.
- `STALE_ATTEMPT`: discard the old token and receive the redelivered message.
- `HANDOFF_MISMATCH` / `HANDOFF_INVALID`: reread and verify sealed files and all six acceptance fields.
- `ROLE_NOT_ROUTABLE`, `APP_SERVER_*`, or another retryable error: leave outbox state pending and run `reconcile` later.
