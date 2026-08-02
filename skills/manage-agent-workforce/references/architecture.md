# Architecture and invariants

## Components and project state

Each initialized project owns `.agent-workforce/`:

- `workforce.sqlite3` is authoritative.
- `project.json` records mode and the automatic worker gate.
- `handbooks/` stores immutable handbook versions.
- `handoffs/` stores sealed JSON and Markdown successor packages.
- `archives/` stores portable visible-history archives.
- `transfers/` stores offline move capabilities and sealed manifests; it is never startup context.
- `views/employee-registry.md` and `views/task-table.md` are generated outputs, never inputs.

The plugin contains one Skill, lifecycle Hooks, a standard-library Python CLI/service, a short-lived App Server coordinator, and a safe publisher. It intentionally has no MCP server.

SQLite uses WAL, `foreign_keys=ON`, `busy_timeout`, and `synchronous=FULL`. Historical foreign keys use `ON DELETE RESTRICT`; there is no cascade deletion.

## Identity and durable records

Canonical UUID4 IDs use `role_`, `emp_`, `task_`, `msg_`, and `rot_` prefixes. Aliases resolve only at the input boundary.

Durable state includes project/device ownership and transfer sagas; roles and handbook versions; employees and sessions; authorized/active subagent runs; tasks and append-only events; role-scoped task command results; messages, leased delivery attempts, and consumption ledger; provisional/confirmed compactions; rotations, handoffs, and frozen task sets; archives; outbox actions; coordinator leases; migrations; and audit events.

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
- A root session's first full-history sync persists pre-registration compaction IDs as a baseline; provisional Hook evidence is matched only to the newest stable IDs, and only later unseen IDs age the employee.
- `CONTEXT_COMPACTION` rotations have no transfer ID. Every `DEVICE_MOVE` rotation references its active device transfer.
- Project ownership has one monotonically increasing epoch and one owning device. `MOVING`, `EXPORTED`, and `IMPORTING` fence ordinary writes; only the exact source-prepare or target-claim saga may bypass that fence.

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

`pending_outbox` includes pending/leased work, including future gates. `runnable_outbox` counts only due PENDING work; `next_outbox_at` drives short retry scheduling. The launcher retries ordinary transient backoff while it is at most 60 seconds. Long-dated actions are explicit lifecycle gates and wait for a Hook or reconciliation release. A heartbeat failure fences the worker; stale leases cannot complete actions. FAILED actions remain visible and force `DEGRADED`; reconciliation auditably requeues only classified recoverable App Server/authentication failures, while protocol, corruption, and other permanent failures remain FAILED.

Message delivery is at least once. `message receive --message-id` prevents a targeted wake from leasing unrelated messages. The wake action is not complete merely because a turn started or returned; only the recipient ACK commits message consumption and wake completion. Expired delivery leases clear the token, requeue the message, and reopen its wake action.

## Rotation transaction boundary

Freeze records the exact work revision, handbook version/hash, unfinished task IDs and versions, pending messages, artifacts, verification, and structured handoff notes. JSON/Markdown files use temp write, flush/fsync, SHA-256, atomic rename, then database `SEALED` state.

Onboarding and activation are separate. A candidate is only PROVISIONING during the claim-only turn. The commit transaction changes the predecessor to RETIRED, winner to ACTIVE, role pointer and epoch, task holders/versions, handoff state, message leases, losing candidates, and archive/continuation outbox actions together. The continuation turn begins role work only after this transaction.

Retries reuse an existing valid PROVISIONING/STARTING candidate. A candidate that returns without a valid claim is failed and archived before another attempt. If native thread creation succeeds but candidate registration fails, an orphan archive action or best-effort archive prevents an unmanaged successor task.

## Automatic and fallback modes

`auto` requires a passing database doctor, `auto_gate=READY`, executable access, App Server initialize/authentication, and trusted Hooks. Hooks perform fast local capture and launch the hidden short-lived worker. They do not claim external success.

`fallback` preserves the same database saga but fails closed on successor identity. `handoff prepare` returns non-secret `fallback_onboarding` metadata with no claim token. Only a coordinator or another trusted lifecycle path may pre-bind a fresh PROVISIONING task and deliver its independent session capability; claim requires that capability plus the handoff token and all six sealed acceptance fields. If trusted pre-binding is unavailable, the durable rotation remains pending. External actions remain pending until evidenced.

The publisher is also one-way and fenced: the development checkout is authoritative; the `%USERPROFILE%\plugins\agent-workforce` personal mirror has a hash manifest and read-only files. Publishing refuses non-managed or locally modified targets and never reads changes back into source.

## Offline device ownership transfer

Managed database paths are canonical POSIX paths relative to `.agent-workforce/`; all reads pass a containment resolver. Legacy absolute paths are migrated by ID-derived canonical names and a retryable data-migration marker. Symlinks and traversal are rejected.

`device prepare` must run from an unbound controller task so no employee attempts to archive its own active turn. It verifies quiescence/checkpoints, creates one `DEVICE_MOVE` rotation per role, seals and verifies handoffs/archives, confirms native archive (including a lost-response check through archived `thread/list`), freezes machine-bound successor work, requeues deliveries, changes ownership to `EXPORTED`, truncates WAL, and hashes the database plus every managed file. A source-private recovery capability lives outside the project; configured roots and capability paths are canonicalized, and project-contained or reparse paths are rejected. Once its manifest hash is recorded, export replay cannot change a managed byte. Only then is the project safe to copy.

Before opening a sealed copy, target preflight rejects SQLite WAL/SHM sidecars and checks declared file bytes. `device claim` then verifies the user-held manifest hash before any target write. The first valid target performs the ownership CAS and marker update in one guarded transaction; each fresh role task claims and commits one frozen handoff and receives its verified handbook/handoff onboarding bundle. Source archives are already sealed/native-archived, so the target never reads, resumes, wakes, or archives an old source thread ID. Import remains fenced until all roles have active successors. Interrupted ACK, commit, or finalization is replayable only by the same exact claimant and role.

This gives one writable device and a strict offline source-to-target move. Without a shared service, a stale pre-prepare copy cannot be remotely fenced and must never be used as another writer.

## Temporary-subagent boundary

Temporary subagents are accounting/delegation records behind one parent task gateway. A parent spawn must name exactly one canonical `task_id`; Hooks persist turn-scoped authorization, register the temporary employee when possible, and exclude the run from permanent compaction counting.

Official subagent Hooks expose the parent's shared session/turn and no independently fenceable child CLI identity. Therefore a child must not call the workforce CLI. Subagent Hooks record/exclude the child, PreToolUse denies known child-turn CLI calls, and service fences temporary, unbound, or stale identities when distinguishable. These controls cannot provide cryptographic attribution for every child process sharing the parent environment. The parent alone persists task/message effects. This is an explicit v1 platform limit, not an independent-identity guarantee.

## Trust, privacy, and v1 limits

Plugin Hooks use Codex's normal hash-based review. Installation or enablement does not trust them. Disabled, changed, or untrusted Hooks degrade automation without weakening database fencing or deleting state.

Portable archives use a positive allowlist. They retain visible user/agent/plan messages, tool names and statuses, command/query/output hashes and sizes, safe file-change summaries, result references, and resource references. They exclude hidden reasoning, encrypted content, raw tool/MCP arguments, raw tool results, raw commands/output, working directories, and search queries. `history show` requires a reason and writes an audit event. Archives are local plaintext, and successors never load them.

Version 1 supports local disk, one SQLite database per project, one writable device at a time, and a fenced offline move. It does not provide concurrent multi-machine synchronization, a management UI, strict exactly-once semantics for arbitrary external effects, automatic file edit conflict resolution, or operation while the machine/application is off. Rotation has no business generation cap but remains bounded by storage, platform permissions, uptime, and Codex concurrency.

Root employee sessions also carry a random capability. The host task ID selects the session, the capability proves possession, and SQLite still validates active employee, role pointer, and routing epoch in the same mutation path. Tokens are never valid substitutes for a current epoch and are excluded from handoff/archive content.
