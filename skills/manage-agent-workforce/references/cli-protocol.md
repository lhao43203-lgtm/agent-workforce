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

Invoke the bundled script with the current trusted Python interpreter and an explicit absolute project root. JSON bodies come from stdin or `--input <path>` and are limited to 1 MiB. No command accepts a sender/session argument; identity comes from `CODEX_THREAD_ID` or `CODEX_SESSION_ID`. `role register`, organization bootstrap, template-slot claim, and `device claim` establish a `session_capability`; coordinator-created onboarding supplies one before claim. For an exact static bundled mutation from the current permanent root, trusted `PreToolUse` validates ownership and the host `turn_id`/`tool_use_id`, rotates the stored hash, and rewrites only that tool input with `AGENT_WORKFORCE_SESSION_CAPABILITY`; the CLI consumes the Hook-scoped capability on its first authentication, before dispatch. Models run the bare command and never recover or supply that value themselves. Manual/controller recovery still requires the issuer capability in the environment; handoff/template claim and returned ticket credentials use ephemeral stdin JSON and reject secret-bearing `--input` files. The database stores only capability hashes and still applies employee/epoch fencing.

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

Free-form `role register` is rejected after the project adopts an organization template. Fill only saved slots through trusted automatic onboarding or `role claim-template`.

`role status <role-id-or-alias>` has no body.

## Enterprise organization

Read [organization protocol](organization-protocol.md) before using these commands.

`organization template list` has no body.

`organization template show enterprise-web-saas-14 --version 3` has no body and returns the validated canonical snapshot/hash. Versions 1 and 2 remain available only when explicitly requested.

`organization bootstrap enterprise-web-saas-14 --version 3`

```json
{"command_id":"org-bootstrap-enterprise-v3"}
```

Run bootstrap once from a fresh unbound organization-controller root after `init` and `doctor`. Version 3 creates 15 PAUSED roles, 15 MISSING slots, and no employees. The controller remains unbound and receives a controller `session_capability`; keep it only in that root and use it through `AGENT_WORKFORCE_SESSION_CAPABILITY`. For first-response-loss recovery, a fresh `session_` UUID4 capability may be pre-seeded in that ephemeral environment before the first call. Only its hash is stored. An unauthenticated exact replay never returns or rotates the secret; an authenticated exact replay rotates it and fences the old value. Automatic mode onboards the saved slots in governance 7, development 4, then operations 4. Explicit versions 1 and 2 retain their legacy behavior.

`organization status` has no body. It returns the organization/template ID, version/hash, state, ownership state/revision, slot/employee status, missing-role count, and pending-upgrade state.

`organization onboarding ticket <slot_id>` is fallback-only and must run with the issuer's current `AGENT_WORKFORCE_SESSION_CAPABILITY` from the original bootstrap controller, or the current active `delivery-manager`, after a fresh independent target root exists:

```json
{"command_id":"ticket-<slot_id>-1","target_session_id":"<host-supplied fresh target task id>"}
```

The response contains one-time claim credentials and the exact nine-field organization acceptance tuple. Do not echo or persist them. The issuer cannot claim the slot; the target must be fresh, unbound, independently rooted, and in an unlocked batch. Do not use `--input`. If the ticket expires, run `reconcile`; after the slot returns to a retryable state, issue a new command for a new target. The expired claim token and target capability remain fenced.

`role claim-template <slot_id>` runs only inside the exact pre-bound automatic or ticket target:

```json
{
  "command_id":"claim-<slot_id>",
  "claim_token":"claim_...",
  "session_capability":"session_...",
  "acceptance":{
    "organization_id":"org_...",
    "template_id":"enterprise-web-saas-14",
    "template_version":2,
    "template_hash":"<sha256>",
    "slot_id":"slot_...",
    "role_id":"role_...",
    "handbook_version":1,
    "handbook_hash":"<sha256>",
    "agents_section_hash":"<sha256>"
  }
}
```

Do not use `--input`. The first valid exact claimant activates the slot; stale candidates, capabilities, template versions, or wrong slots are fenced.

`organization ownership finalize`

```json
{
  "command_id":"ownership-finalize-v1",
  "request_id":"ownership-request-v1",
  "adr_task_id":"task_...",
  "ownership":[{"owner_role":"product-manager","paths":["product/**"]}],
  "approval_message_ids":["msg_platform...","msg_security..."]
}
```

The shown ownership array is abbreviated; the real array must cover every alias exactly once with non-overlapping relative paths. Only authenticated `solution-architect` may call it. The ADR task must belong to that role, and the current `platform-engineer` plus `security-engineer` must have ACKed matching explicit `APPROVED` messages for the canonical ownership hash.

`organization upgrade enterprise-web-saas-14 --version N`

```json
{
  "command_id":"org-upgrade-vN",
  "request_id":"org-upgrade-request-vN",
  "source_task_id":"task_...",
  "approval_message_ids":["msg_product...","msg_architect...","msg_compliance..."]
}
```

Only authenticated `delivery-manager` may stage an upgrade. The source task must belong to that role; current `product-manager`, `solution-architect`, and `compliance-auditor` employees must have approved the exact target template hash. Existing aliases are immutable and additions are append-only.

`role handbook sync-template`

```json
{"command_id":"sync-<upgrade>-<role_id>"}
```

Every authenticated incumbent calls it separately. Confirmation is bound to its current employee ID and routing epoch and only stages consent. The final confirmation atomically commits all handbook/version pointers when every confirmation is still current; a role rotation requires that role to confirm again.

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

When the stored JSON body has `kind:"WORK_REQUEST"`, ACK is additionally fenced by the database: `result.request_id` must equal the request body and `result.task_id` must identify a task owned by the current receiving employee. Missing, sender-owned, stale-holder, or malformed task IDs return `WORK_REQUEST_TASK_REQUIRED` without consuming the message.

Organization approval request bodies and ACK results must both contain the same `request_id`, `source_task_id`, `target_hash`, `decision:"APPROVED"`, and evidence array. The current required role must ACK it. An ordinary ACK is not approval, and self-approval is rejected.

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

Run one claim from each fresh unbound target root task using the exact plugin/schema version that produced the export. The first valid target atomically changes device ownership and increments `ownership_epoch`; each role claim creates a new `employee_id`, preserves `role_id`, increments the role routing epoch once, consumes the sealed handoff, and reassigns unfinished tasks. The result includes `session_capability` plus a verified `onboarding` object containing handbook/handoff paths, hashes, and acceptance. Preserve these in that task; after the project becomes ACTIVE, read the two files before doing role work. The project remains `IMPORTING` until all transfer rotations are `ARCHIVED`, then becomes `ACTIVE`. The same claimant task may replay its exact claim after an ACK/commit/finalization crash; another task or role is fenced. Upgrade the plugin only after import is ACTIVE. A schema 8 sealed export must be imported with Agent Workforce 0.1.1 first; install 0.3.0 and migrate to schema 9 only after all target claims have made the project ACTIVE.

## Managed Git Broker

Version-3 employees never invoke Git directly or through a shell wrapper. Use `git broker` with one compact JSON object on stdin and the current root task's capability in `AGENT_WORKFORCE_SESSION_CAPABILITY`; never put the capability or request in argv or an input file. Every request has exactly `command_id`, `operation`, and `args`, with no duplicate JSON keys or extra fields.

Code roles may request only owned `STATUS` (`args:{}`) and `DIFF` (`args:{"cached":false,"paths":[...]}`). Only the current routed `release-manager` may request `INIT`, `ADD_PATHS`, `COMMIT`, `REVERT`, or `RECOVER`; `RECOVER` has exact empty `args:{}`. `COMMIT` binds the exact expected HEAD, staged-diff SHA-256, reviewed task ID, and reviewed task version; the first baseline alone uses null task evidence and a null expected HEAD. `REVERT` binds the exact current full commit ID and reviewed task evidence. `RECOVER` never reruns Git: it returns `NOT_EXECUTED` only when the project still matches the durable precondition, reconstructs `COMPLETED` only from a proven completed ADD state, and otherwise preserves the reservation with `GIT_BROKER_RECOVERY_REQUIRED`. The Broker uses one trusted Git executable in a sterile environment, disables repository hooks and executable configuration, enforces project ownership and a main-worktree repository identity, serializes mutation reservations, records bounded pre/post receipts, and fails closed on uncertain recovery. An active code-write tool or active code-task lease blocks mutation. Direct Git, an unsupported operation, a stale epoch, changed review evidence, or a reused command ID with different bytes is not a fallback path.

`PostToolUse` clears only the exact matching code-write tool ID; `Stop` may clear that root session's remaining IDs. Missing or malformed tool IDs never clear a fence. If the host terminates before it can deliver either callback, the fence intentionally remains fail closed because the Hook protocol has no authoritative process-liveness or boot-epoch proof; do not clear it by TTL or by editing SQLite. Resume the original root and reach a valid `Stop` boundary when possible. Otherwise report `GIT_BROKER_WORKTREE_RESERVED` for operator recovery rather than claiming the repository is safe.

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

`reconcile` has no body. It releases expired leases, requeues expired messages and wake actions, auditably retries only classified recoverable external failures, seals or verifies recoverable files, marks corrupt archives partial, and reports invariant violations. It does not retry permanent protocol/corruption failures or invent external success. For a permanently exhausted v3 legacy `WORK_REQUEST`, it may mark the message `DEAD_LETTER` only when the missing historical declaration fields (`schema_version` and, if absent, `required_approvals`) are the sole envelope defects and the sender-bound source task is evidence-complete `DONE`; it validates the historical request as schema 1 with an empty approval list, preserves the original failure, and writes an audit receipt without inventing an ACK. Unfinished, tampered, or otherwise invalid requests remain failed closed.

## Error handling

- `IDENTITY_REQUIRED` / `UNBOUND_SESSION`: register a new role or wait for a trusted successor/device-claim flow; never forge identity.
- `ORGANIZATION_NOT_CONFIGURED` / `ORGANIZATION_ALREADY_CONFIGURED`: adopt a template exactly once or use the existing saved organization.
- `ORGANIZATION_TEMPLATE_ENFORCED`: fill an approved organization slot; do not register a template-external role.
- `ORGANIZATION_BATCH_LOCKED`: activate and hash-verify every earlier batch before onboarding this slot.
- `ORGANIZATION_TICKET_*` / `ORGANIZATION_SLOT_*`: inspect organization status and use the original controller or current active `delivery-manager` with its current capability plus a fresh exact target; run `reconcile` after expiry and never reuse a secret or task identity.
- `ORGANIZATION_APPROVAL_*` / `SELF_APPROVAL_FORBIDDEN`: gather explicit ACKed decisions from current required employees for the same request/task/hash/evidence.
- `AGENTS_POLICY_MODIFIED`: stop the ownership/upgrade cutover and review the human-modified managed `AGENTS.md` section.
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
