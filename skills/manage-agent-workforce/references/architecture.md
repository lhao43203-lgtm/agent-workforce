# Architecture and invariants

## Components and project state

Each initialized project owns `.agent-workforce/`:

- `workforce.sqlite3` is authoritative.
- `project.json` records mode and the automatic worker gate.
- `handbooks/` stores immutable handbook versions.
- `handoffs/` stores sealed JSON and Markdown successor packages.
- `archives/` stores portable visible-history archives.
- `transfers/` stores offline move capabilities and sealed manifests; it is never startup context.
- `templates/` stores adopted immutable organization snapshots inside managed state; bundled template source remains under the plugin.
- `views/employee-registry.md`, `views/task-table.md`, and `views/organization-status.md` are generated outputs, never inputs.

The plugin contains two complementary Skills, lifecycle Hooks, a standard-library Python CLI/service, a short-lived App Server coordinator, and a safe publisher. It intentionally has no MCP server.

Schema 9 SQLite uses WAL, `foreign_keys=ON`, `busy_timeout`, and `synchronous=FULL`. Historical foreign keys use `ON DELETE RESTRICT`; there is no cascade deletion.

## Identity and durable records

Canonical UUID4 IDs use `org_`, `slot_`, `role_`, `emp_`, `task_`, `msg_`, and `rot_` prefixes. Aliases resolve only at the input boundary.

Durable state includes project/device ownership and transfer sagas; organizations, saved template versions, organization slots, onboarding jobs, ownership revisions, approval evidence, handbook staging and upgrades; roles and handbook versions; employees and sessions; authorized/active subagent runs; tasks and append-only events; role-scoped task command results; messages, leased delivery attempts, and consumption ledger; provisional/confirmed compactions; rotations, handoffs, and frozen task sets; archives; outbox actions; coordinator leases; migrations; and audit events.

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
- A template project points to exactly one organization and one immutable active template snapshot. Its slot aliases and role IDs are unique; ordinary role registration and template-external aliases are rejected.
- An ACTIVE organization slot points to exactly one ACTIVE root employee through its permanent role. Only one claimant can activate a missing slot, and a fresh organization employee starts with compaction count zero.
- Organization batches unlock in order. Template v2 governance 7 precede development 4, which precede operations 4; immutable template v1 retains its historical 6+4+4 sequence. All earlier slots must be active with matching handbook/template acceptance.
- Final ownership covers every organization alias once with non-overlapping project-relative paths. Organization approvals are ACKed by current distinct employees and bind an exact requester, source task, request ID, target hash, decision, and evidence.
- A template upgrade retains every existing alias in stable order. Incumbent handbook confirmations are fenced by employee ID and routing epoch; the version and all handbook pointers change only in one complete cutover.

Task updates, sends, receives/ACKs, handoff mutations, and lease renewals validate the applicable role, employee, routing epoch, row version, attempt token, or lease token in the same conditional write.

## Outbox and coordinator

Database changes and external intent enter the outbox in one transaction. Important actions are `ONBOARD_ROLE_SLOT`, `PREPARE_HANDOFF`, `SPAWN_SUCCESSOR`, `WAKE_MESSAGE`, `CONTINUE_SUCCESSOR`, `ARCHIVE_EMPLOYEE`, and `ARCHIVE_CANDIDATE`.

The project worker:

1. acquires one project-scoped SQLite lease;
2. reconciles local state and stable compaction IDs;
3. leases one due action at a time;
4. renews both project and active-action leases on a heartbeat thread;
5. completes only with durable evidence, or records retry metadata and a bounded backoff;
6. drains currently runnable work and exits instead of installing a Windows service.

`pending_outbox` includes pending/leased work, including future gates. `runnable_outbox` counts only due PENDING work; `next_outbox_at` drives short retry scheduling. The launcher retries ordinary transient backoff while it is at most 60 seconds. Long-dated actions are explicit lifecycle gates and wait for a Hook or reconciliation release. A heartbeat failure fences the worker; stale leases cannot complete actions. FAILED actions remain visible and force `DEGRADED`; reconciliation auditably requeues only classified recoverable App Server/authentication failures, while protocol, corruption, and other permanent failures remain FAILED.

Message delivery is at least once. `message receive --message-id` prevents a targeted wake from leasing unrelated messages. The wake action is not complete merely because a turn started or returned; only the recipient ACK commits message consumption and wake completion. Expired delivery leases clear the token, requeue the message, and reopen its wake action.

Version 0.5.5 reconciles pre-cutover multi-message `WORK_REQUEST_TASK_BINDING_CONFLICT` groups without changing schema 9 or rewriting history. A durable cutover timestamp admits historical schema-1 acknowledgements only when both stable task/checkpoint command ledgers are absent and the ACK predates the cutover; new missing-ledger acknowledgements fail closed. Mixed identity-only and legacy eight-field failed continuation rows emitted by 0.5.1 through 0.5.3 may be superseded only when their message/role/task identity and durable task event evidence match that historical binding. Resolution requires one exact task/recipient/message group, an immutable receipt in `project_settings`, and a matching audit event in the same immediate transaction. `DONE`/`CANCELLED` and evidence-complete `BLOCKED` groups are archived; an `IN_PROGRESS` group gets one continuation whose baseline is the task's current durable version/checkpoint, never a historical per-message next action. Completed per-message rows are accepted only after the exact receipt exists, and only a grouped action with the exact receipt, payload, and known prior self-collision error may be reopened. Existing messages, deliveries, consumption rows, command results, task events, task state, and checkpoint remain unchanged. Missing, malformed, post-cutover, or mismatched evidence fails closed. In fallback mode, reconciliation may record the resolution while restored continuations remain durable `PENDING` until automatic coordination is enabled and healthy.

## Organization bootstrap and governance boundary

`enterprise-web-saas-14` is saved as one canonical template snapshot per version rather than duplicated role source files. Version 2 bootstrap creates 15 PAUSED permanent roles and 15 MISSING slots but no employees; immutable version 1 retains its historical 14. The automatic coordinator creates a fresh independent App Server root per slot and performs a claim-only turn with an exact nine-field organization acceptance tuple. Candidate creation, claim, role pointer activation, slot activation, and batch unlock are fenced database transitions; a thread-start response is not activation evidence.

The project `AGENTS.md` contains a generated section with its own content hash. Template upgrade replaces only the prior generated section when the saved hash still matches; human drift stops the cutover. Role handbooks hold mission, decisions, boundaries, scope, collaborators, gates, and handoff requirements. The project rules and role handbooks are separate authority layers.

Ownership Hooks enforce only confidently parsed paths and deny every direct or wrapped Git command for v3. SQLite organization identity and finalized ownership are authoritative inputs. The capability-scoped managed Git Broker revalidates the current root identity, routing epoch, ownership, repository controls, in-flight writes, active-task lease, review evidence, and exact pre/post state; only `release-manager` may request its bounded mutations. For v3 code roles, an owned write additionally requires a clean committed named-branch baseline and a project-level lease bound to the current durable task, employee, role, HEAD, and branch. The shared project root permits at most one active code-writer task at a time; Release Manager advances the recoverable checkpoint only after that task is terminal. Arbitrary shell or nested script effects that cannot be resolved safely produce audit evidence for the release gate rather than a false completeness guarantee.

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

An organization export includes its snapshot, version pointer, slots, handbooks, ownership revisions, approval evidence, upgrade state, and generated-policy hash. A schema 8 sealed project must be imported with plugin 0.1.1 and reach ACTIVE before installing 0.3.0 and migrating it to schema 9; only then may it upgrade to 0.5.13. The newer plugin must not reinterpret or rewrite the old sealed manifest.

This gives one writable device and a strict offline source-to-target move. Without a shared service, a stale pre-prepare copy cannot be remotely fenced and must never be used as another writer.

## Temporary-subagent boundary

Temporary subagents are accounting/delegation records behind one parent task gateway. A parent spawn must name exactly one canonical `task_id`; Hooks persist turn-scoped authorization, register the temporary employee when possible, and exclude the run from permanent compaction counting.

Official subagent Hooks expose the parent's shared session/turn and no independently fenceable child CLI identity. Therefore a child must not call the workforce CLI. Subagent Hooks record/exclude the child, PreToolUse denies known child-turn CLI calls, and service fences temporary, unbound, or stale identities when distinguishable. These controls cannot provide cryptographic attribution for every child process sharing the parent environment. The parent alone persists task/message effects. This is an explicit current platform limit, not an independent-identity guarantee.

## Trust, privacy, and v0.5 limits

Plugin Hooks use Codex's normal hash-based review. Installation or enablement does not trust them. Disabled, changed, or untrusted Hooks degrade automation without weakening database fencing or deleting state.

Portable archives use a positive allowlist. They retain visible user/agent/plan messages, tool names and statuses, command/query/output hashes and sizes, safe file-change summaries, result references, and resource references. They exclude hidden reasoning, encrypted content, raw tool/MCP arguments, raw tool results, raw commands/output, working directories, and search queries. `history show` requires a reason and writes an audit event. Archives are local plaintext, and successors never load them.

Version 0.5 supports local disk, one SQLite database per Monorepo, one writable device at a time, at most one active code-writer task in the shared project root, and a fenced offline move. Luna isolated worktrees are accounted for separately because Luna has no Workforce employee identity; they never authorize a second shared-root writer. Non-code artifact writers remain subject to ownership and Hook fencing, with no general concurrency entitlement. The Sol/Luna Skill is policy guidance rather than cryptographic fencing; database identity, routing epoch, Git baseline, worktree, and Handoff checks remain authoritative. It does not provide concurrent multi-machine synchronization, enterprise SSO, an external approval system, a management UI, production connectors, strict exactly-once semantics for arbitrary external effects, automatic file edit conflict resolution, or operation while the machine/application is off. Rotation has no business generation cap but remains bounded by storage, platform permissions, uptime, and Codex concurrency.

Root employee sessions also carry a random capability. The host task ID selects the session, the capability proves possession, and SQLite still validates active employee, role pointer, and routing epoch in the same mutation path. For exact bundled mutations, trusted `PreToolUse` may rotate that capability from the current root binding and inject it only into the authorized process using host turn/tool identity; a durable hash-only record makes the issued value one-use, and the CLI consumes it on first authentication. The raw value is not placed in prompts, tasks, messages, archives, or audit details. Hook output/tool infrastructure can still retain rewritten command bytes, so one-use consumption and normal Hook trust review remain required. Tokens are never valid substitutes for a current epoch and are excluded from handoff/archive content.
