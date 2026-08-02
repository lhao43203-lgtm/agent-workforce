# Architecture and invariants

## Components and project state

Each initialized project owns `.agent-workforce/`:

- `workforce.sqlite3` is authoritative.
- `project.json` records mode and the automatic worker gate.
- `handbooks/` stores immutable handbook versions.
- `handoffs/` stores sealed JSON and Markdown successor packages.
- `archives/` stores portable visible-history archives.
- `views/employee-registry.md` and `views/task-table.md` are generated outputs, never inputs.

The plugin contains one Skill, lifecycle Hooks, a standard-library Python CLI/service, a short-lived App Server coordinator, and a safe publisher. It intentionally has no MCP server.

SQLite uses WAL, `foreign_keys=ON`, `busy_timeout`, and `synchronous=FULL`. Historical foreign keys use `ON DELETE RESTRICT`; there is no cascade deletion.

## Identity and durable records

Canonical UUID4 IDs use `role_`, `emp_`, `task_`, `msg_`, and `rot_` prefixes. Aliases resolve only at the input boundary.

Durable state includes roles and handbook versions; employees and sessions; authorized/active subagent runs; tasks and append-only events; role-scoped task command results; messages, leased delivery attempts, and consumption ledger; provisional/confirmed compactions; rotations, handoffs, and frozen task sets; archives; outbox actions; coordinator leases; migrations; and audit events.

The database is the mutation and fencing boundary. Hooks and prompts are advisory safeguards.

## Required invariants

- Every ACTIVE role points to exactly one ACTIVE ROOT employee of the same role and routing epoch.
- At most one ACTIVE root employee exists per role. Temporary subagents never become the role pointer.
- Every nonterminal task belongs to the current employee for its owner role.
- Task versions increase monotonically and have one append-only event per version.
- A task `command_id` maps to one command type and payload hash per actor role. Exact replay returns the persisted result; conflicting reuse fails.
- An ACKed message has exactly one consumption record. Wake completion and ACK are atomic.
- A sender idempotency key maps to one payload hash. Same key/payload returns the original message; different payload conflicts.
- One employee triggers at most one rotation. A successor generation may have multiple candidates, but only one claimant commits.
- A committed handoff's claimant is current, the epoch increases once, and every unfinished frozen task is reassigned atomically.
- Non-winning candidates are FAILED and have durable native-archive actions.
- Retired employees and expired outbox/message leases fail fenced writes.
- New employees start with compaction count zero and never read predecessor archives during onboarding.

Task updates, sends, receives/ACKs, handoff mutations, and lease renewals validate the applicable role, employee, routing epoch, row version, attempt token, or lease token in the same conditional write.

## Outbox and coordinator

Database changes and external intent enter the outbox in one transaction. Important actions are `PREPARE_HANDOFF`, `SPAWN_SUCCESSOR`, `WAKE_MESSAGE`, `CONTINUE_SUCCESSOR`, `ARCHIVE_EMPLOYEE`, and `ARCHIVE_CANDIDATE`.

The project worker:

1. acquires one project-scoped SQLite lease;
2. reconciles local state and stable compaction IDs;
3. leases one due action at a time;
4. renews both project and active-action leases on a heartbeat thread;
5. completes only with durable evidence, or records retry metadata and a bounded backoff;
6. drains currently runnable work and exits instead of installing a Windows service.

`pending_outbox` includes pending/leased work, including future gates. `runnable_outbox` counts only due PENDING work; `next_outbox_at` drives short retry scheduling. The launcher retries ordinary transient backoff while it is at most 60 seconds. Long-dated actions are explicit lifecycle gates and wait for a Hook or reconciliation release. A heartbeat failure fences the worker; stale leases cannot complete actions. Permanently failed actions remain visible in `failed_outbox` and force `DEGRADED` lifecycle status.

Message delivery is at least once. `message receive --message-id` prevents a targeted wake from leasing unrelated messages. The wake action is not complete merely because a turn started or returned; only the recipient ACK commits message consumption and wake completion. Expired delivery leases clear the token, requeue the message, and reopen its wake action.

## Rotation transaction boundary

Freeze records the exact work revision, handbook version/hash, unfinished task IDs and versions, pending messages, artifacts, verification, and structured handoff notes. JSON/Markdown files use temp write, flush/fsync, SHA-256, atomic rename, then database `SEALED` state.

Onboarding and activation are separate. A candidate is only PROVISIONING during the claim-only turn. The commit transaction changes the predecessor to RETIRED, winner to ACTIVE, role pointer and epoch, task holders/versions, handoff state, message leases, losing candidates, and archive/continuation outbox actions together. The continuation turn begins role work only after this transaction.

Retries reuse an existing valid PROVISIONING/STARTING candidate. A candidate that returns without a valid claim is failed and archived before another attempt. If native thread creation succeeds but candidate registration fails, an orphan archive action or best-effort archive prevents an unmanaged successor task.

## Automatic and fallback modes

`auto` requires a passing database doctor, `auto_gate=READY`, executable access, App Server initialize/authentication, and trusted Hooks. Hooks perform fast local capture and launch the hidden short-lived worker. They do not claim external success.

`fallback` preserves the same database saga. Hook context and available desktop task tools guide a human/model through fresh-thread creation, token-bound claim, commit, continuation, and archive. A valid claim token plus all six sealed acceptance fields can atomically enroll an otherwise unbound fresh root session; a failed validation creates no employee. External actions remain pending until evidenced.

The publisher is also one-way and fenced: the D-drive source is authoritative; the C-drive personal mirror has a hash manifest and read-only files. Publishing refuses non-managed or locally modified targets and never reads changes back into source.

## Temporary-subagent boundary

Temporary subagents are accounting/delegation records behind one parent task gateway. A parent spawn must name exactly one canonical `task_id`; Hooks persist turn-scoped authorization, register the temporary employee when possible, and exclude the run from permanent compaction counting.

Official subagent Hooks expose the parent's shared session/turn and no independently fenceable child CLI identity. Therefore a child must not call the workforce CLI. Subagent Hooks record/exclude the child, PreToolUse denies known child-turn CLI calls, and service fences temporary, unbound, or stale identities when distinguishable. These controls cannot provide cryptographic attribution for every child process sharing the parent environment. The parent alone persists task/message effects. This is an explicit v1 platform limit, not an independent-identity guarantee.

## Trust, privacy, and v1 limits

Plugin Hooks use Codex's normal hash-based review. Installation or enablement does not trust them. Disabled, changed, or untrusted Hooks degrade automation without weakening database fencing or deleting state.

Portable archives use a positive allowlist. They retain visible user/agent/plan messages, tool names and statuses, command/query/output hashes and sizes, safe file-change summaries, result references, and resource references. They exclude hidden reasoning, encrypted content, raw tool/MCP arguments, raw tool results, raw commands/output, working directories, and search queries. `history show` requires a reason and writes an audit event. Archives are local plaintext, and successors never load them.

Version 1 supports one machine, local disk, and one SQLite database per project. It does not provide multi-machine synchronization, a management UI, strict exactly-once semantics for arbitrary external effects, automatic file edit conflict resolution, or operation while the machine/application is off. Rotation has no business generation cap but remains bounded by storage, platform permissions, uptime, and Codex concurrency.
