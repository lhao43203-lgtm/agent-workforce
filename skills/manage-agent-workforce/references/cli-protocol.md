# Agent Workforce CLI protocol

All commands emit one compact JSON object. Success is:

```json
{"ok":true,"code":"STABLE_CODE","data":{},"nextActions":[]}
```

Failure is:

```json
{"ok":false,"error":{"code":"STABLE_CODE","message":"...","retryable":false,"details":{}}}
```

Exit codes distinguish usage/input (`2`), identity/fencing (`3`), missing records (`4`), conflicts (`5`), and retryable failures (`6`). Do not parse human prose.

## Invocation

Use `python <plugin-root>/scripts/workforce.py --project-root <project-root> ...`. JSON bodies come from stdin or `--input <path>` and are limited to 1 MiB. No command accepts a sender/session argument; the process infers identity from `CODEX_THREAD_ID` or `CODEX_SESSION_ID`.

## Commands and bodies

`init`

```json
{"mode":"auto"}
```

`role register`

```json
{"alias":"builder","display_name":"Builder","handbook":{"duties":["Implement and verify"]}}
```

`role status <role-id-or-alias>` has no body.

`task create`

```json
{"objective":"Implement worker","acceptance_criteria":["Tests pass"],"status":"READY","command_id":"optional-idempotency-key"}
```

`task update <task_id>`

```json
{"expected_version":1,"status":"IN_PROGRESS","checkpoint":"Schema complete","artifacts":[],"verification":{"tests":"pass"},"command_id":"optional-idempotency-key"}
```

`task list [--role <role>] [--status <status>] [--limit 100]` has no body.

`message send <recipient-role>`

```json
{"body":"Review task","idempotency_key":"review-task-v1","task_id":"task_..."}
```

`message receive [--limit 10]` has no body.

`message ack <message_id>`

```json
{"attempt_token":"attempt_...","handler":"review","result":{"accepted":true}}
```

`handoff prepare <rotation_id>` has no body.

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

`handoff commit <rotation_id>` has no body and is normally coordinator-owned.

`history verify <employee_id>` has no body.

`history show <employee_id>` requires `{"reason":"explicit audit purpose"}`.

`doctor` and `reconcile` have no body.

## Error handling

- `IDENTITY_REQUIRED` / `UNBOUND_SESSION`: use the current root task and register or claim; never pass a forged identity.
- `STALE_EMPLOYEE`: stop mutations in this task and route to the current holder.
- `VERSION_CONFLICT`: list/read current task state, then merge intentionally.
- `IDEMPOTENCY_CONFLICT`: use the original payload or a new logical idempotency key.
- `ROLE_NOT_ROUTABLE`, `APP_SERVER_*`, or other retryable errors: leave outbox state pending and run `reconcile` later.
- `HANDOFF_MISMATCH`: reread the sealed handoff and compare every exact acceptance field.
