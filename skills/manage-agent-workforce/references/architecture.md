# Architecture and invariants

## Project state

Each initialized project owns `.agent-workforce/`:

- `workforce.sqlite3` is authoritative.
- `handbooks/` stores immutable handbook versions.
- `handoffs/` stores sealed JSON and Markdown successor packages.
- `archives/` stores portable visible-history archives.
- `views/employee-registry.md` and `views/task-table.md` are generated views, never inputs.

SQLite uses WAL, `foreign_keys=ON`, `busy_timeout`, and `synchronous=FULL`. Historical foreign keys use `ON DELETE RESTRICT`; there is no cascade deletion.

## Identity and state

Canonical IDs are UUID4 values prefixed with `role_`, `emp_`, `task_`, `msg_`, and `rot_`. Aliases are resolved only at the CLI boundary.

Core state includes roles and handbook versions; employees and sessions; authorized/active subagent runs; tasks and append-only task events; messages, leased delivery attempts, and consumption ledger; compaction events; rotations, handoffs, and frozen task sets; archives; outbox actions; coordinator leases; migrations; and audit events.

## Required invariants

- Every active role points to exactly one active root employee of the same role and routing epoch.
- At most one active root employee exists per role. Temporary subagents are excluded from that index and can never become the role pointer.
- Every nonterminal task belongs to the current active employee for its owner role.
- Task versions increase monotonically and have one append-only event per version.
- An ACKed message has exactly one consumption record for its recipient/handler/message key.
- A sender idempotency key maps to one payload hash. Same key/same payload returns the original message; same key/different payload is a conflict.
- One employee can trigger at most one rotation; one successor generation can have multiple candidates but only one committed claimant.
- A committed handoff's claimant is the current employee, routing epoch increased exactly once, and all unfinished frozen tasks were reassigned atomically.
- Retired employees and expired outbox/message leases fail every fenced write.
- New employees start with compaction count zero and never read predecessor archives during onboarding.

Run `doctor` for `PRAGMA integrity_check`, `foreign_key_check`, custom invariants, pending outbox count, and automatic-mode capability checks. A database failure is never downgraded to a warning.

## Trust and privacy boundary

The plugin is local-first and single-machine. It does not add an MCP server, network database, management UI, multi-machine sync, or strict exactly-once guarantees for arbitrary external systems.

Portable archives use a positive allowlist. They exclude reasoning, encrypted content, raw MCP/tool arguments, raw tool results, raw commands, working directories, search queries, and raw command output. They retain visible user/agent/plan messages, tool names/statuses, command/query/output hashes and sizes, safe file-change summaries, and resource references. History access requires an explicit reason and writes an audit event.

Codex's official `SubagentStart` payload carries the parent session ID and no task ID. The PreToolUse `Agent` hook therefore requires exactly one canonical task ID in the parent spawn request and persists a turn-scoped authorization before start. Even an unauthorized start is recorded as an unbound subagent run so a same-turn `PostCompact` can never increment the permanent employee.
