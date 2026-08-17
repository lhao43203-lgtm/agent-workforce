# Agent Workforce 0.5.16

[English](README.md) | [简体中文](README.zh-CN.md)

## What is it for?

Agent Workforce turns a collection of disposable Codex tasks into a durable, governed software team. Think of a permanent function such as “backend engineer” as a job position: the position keeps the same `role_id`, while each employee generation receives a new `employee_id`. When a long-running employee accumulates too much compacted context, it writes a sealed handoff, retires, and a fresh root task takes over the same position without inheriting the old chat.

Use it when a project needs more than one short-lived coding conversation:

- Keep responsibilities, tasks, checkpoints, approvals, and messages in a project-local SQLite ledger instead of relying on chat memory.
- Route work to a stable function by `role_id`, even after the employee holding that function has rotated.
- Prevent a retired or stale employee from updating tasks, acknowledging messages, or reclaiming its former role.
- Bootstrap a governed 15-role Web/SaaS organization with product, architecture, security, engineering orchestration, frontend, backend, data, QA, SRE, release, and documentation responsibilities.
- Give a dedicated engineering orchestrator a rough website or product idea and receive a reviewable requirements draft, vertical workstreams, role assignments, and carefully bounded Skill recommendations.
- Enforce directory ownership and release evidence while keeping ambiguous script behavior auditable rather than pretending every side effect can be parsed.
- Carry the plugin and a sealed project to another device through verified, offline packages and explicit ownership transfer.

It is a local coordination and continuity layer—not a hosted multi-agent service, enterprise identity provider, or production deployment platform.

`agent-workforce` is a local Codex plugin for long-lived functional roles. A role keeps one stable `role_id`; every generation gets a new `employee_id` and an independent root task. Tasks, role-ID-routed messages, compaction events, handoffs, organization approvals, and visible-history archives live in the project-local schema 9 SQLite ledger.

Version 0.5.16 safely dead-letters an exhausted legacy WORK_REQUEST only when its missing v3 declaration fields (`schema_version` and, for older requests, `required_approvals`) are the sole envelope defects and the sender's bound source task is already DONE with checkpoint, artifacts, and verification. Reconciliation validates the historical request as schema 1 with an empty approval list, preserves the original failure, writes an audit receipt, never fabricates an ACK, and leaves unfinished, tampered, or otherwise invalid requests failed closed. It includes the 0.5.13 restart-safe one-use Hook authorization and the 0.5.12 governed DRAFT health-command boundary.

Version 0.5.11 fixes Managed Git Broker initialization when Codex sandbox file ownership differs from the interactive Windows account. Every Git invocation now trusts only the exact attested project root, and `RECOVER` can reconstruct a proven completed unborn-repository `INIT` without rerunning Git or moving `.git`.

Version 0.5.10 safely settles a pending or failed legacy single-task continuation when the same durable task has already advanced to evidence-complete `DONE` or `BLOCKED`. Exact message, task, checkpoint, version, and legacy payload binding remain mandatory; live leases, malformed payloads, `CANCELLED`, and foreign actions still fail closed.

Version 0.5.5 fixes v3 code-role continuations so the exact capability-scoped read of the receiving role's IN_PROGRESS task list works before any Git baseline exists; the wrapper remains restricted to the current role, fixed status and limit, and canonical pagination.

Version 0.5.16 keeps schema 9 and the historical template ID `enterprise-web-saas-14`. New projects default to template version 3, preserving the v2 fifteen-role organization and adding a strictly validated Sol/Luna runtime policy: all role windows use `gpt-5.6-sol` with Codex effort `ultra`, while the six code roles may receive exactly one dispatched `gpt-5.6-luna` task with `max`. Version 0.5 adds bounded intake, durable same-task continuation, Git-baselined code writes, Release Manager recovery, and evidence-backed anti-hallucination review without changing immutable templates 1-3 or database schema 9. Template versions 1 and 2 remain explicitly selectable legacy behavior; projects that do not adopt a template keep the original free-form role workflow.

Version 0.5.5 completes the fail-closed `reconcile` migration for pre-cutover WORK_REQUEST acknowledgements, including historical schema-1 bodies that predate the stable task/checkpoint command ledgers and mixed identity-only or legacy eight-field failed continuation records produced by 0.5.1 through 0.5.3. A durable cutover timestamp separates those historical rows from new acknowledgements; after cutover, missing ledgers remain an error. Exact task/recipient/message groups are resolved once with a durable receipt and matching audit event: `DONE`/`CANCELLED` groups and evidence-complete `BLOCKED` groups are archived, while an `IN_PROGRESS` group receives one continuation from the task's current durable version and checkpoint rather than any historical per-message next action. Repeated reconciliation accepts completed member actions only when that exact receipt already exists, and reopens only an exact grouped action that an earlier revision marked with the known self-collision error. The migration never rewrites or deletes historical messages, deliveries, consumption records, command results, task events, or task checkpoints; missing, malformed, post-cutover, or mismatched evidence remains a conflict. To inspect and reconcile without automatically running restored continuations, first call `init` with `{"mode":"fallback"}`; the actions stay durable and pending until auto mode passes `doctor` again.

Localized UI labels and task titles are not authoritative model evidence. Every Luna creation, continuation, and repair turn must explicitly request `gpt-5.6-luna` with `max`; every v3 controller creation and wake explicitly requests `gpt-5.6-sol` with Codex effort `ultra`. A Handoff must not silently change either execution contract.

The plugin contains three active Skills: `$agent-workforce:manage-agent-workforce` for durable state and lifecycle work, `$agent-workforce:orchestrate-workforce-skills` for fixed-snapshot requirement intake, workstream/Skill selection, safe read-only discovery, and Graphify map policy, and `$agent-workforce:execute-sol-luna-work` for the governed Sol controller decision to work directly or delegate one bounded Luna task. It also includes lifecycle and ownership Hooks, a short-lived App Server coordinator, a standard-library Python CLI/service, a safe one-way publisher, and no MCP server.

For a new device, see [New-device tools and Skills](NEW_DEVICE_TOOLS.md). The short version is: Python 3.11+, Windows PowerShell 5.1+, Git 2.40+, Codex Desktop/App Server, and the `codex` CLI are required; `gh` is only needed to maintain or publish this GitHub repository. Browser, URL-to-code, UI review, and GSAP Skills are optional catalog capabilities for website work and are not installed automatically.

## Install on this or a new device

Python 3.11+ must be available as `python`. Codex Desktop and its App Server must be usable for automatic onboarding and lifecycle work; the plugin never downloads or copies a runtime or CLI. The optional Graphify runtime is not bundled in the portable ZIP and is never installed automatically; only the hardened adapter, lock, provenance, and license evidence travel with the plugin.

From this canonical source directory:

```powershell
python scripts\publish_plugin.py
python scripts\publish_plugin.py --verify-only
python scripts\install_personal_marketplace.py
codex plugin add agent-workforce@personal --json
codex plugin list
```

The default mirror is `%USERPROFILE%\plugins\agent-workforce`. The publisher stages and hashes managed files, replaces only a clean managed mirror, marks it read-only, and refuses unmanaged or locally modified targets. Never edit the mirror or synchronize it back to the development checkout.

The marketplace installer atomically creates or safely appends to `%USERPROFILE%\.agents\plugins\marketplace.json`; its local source path is `./plugins/agent-workforce`. It preserves unknown fields and other plugins, is byte-idempotent for an already-correct entry, and refuses invalid JSON, a non-`personal` root, duplicate names, or a conflicting source without changing the file. Do not ask an Agent to hand-edit this JSON or overwrite it with `portable/marketplace-template.json`. After installation, completely restart Codex Desktop, create a new task, open `/hooks`, review the exact Hook definitions, and trust them explicitly. A changed Hook hash requires another review.

For an unpacked portable bundle, the shortest safe instruction is:

```text
请完整读取并严格执行 <解压目录>\agent-workforce\START_HERE_NEW_DEVICE.txt。
这是新设备上的全新项目，目标项目根目录是 <绝对路径>。
安装后请在目标项目的新独立根任务中使用 $agent-workforce:manage-agent-workforce，
执行 init、doctor，并 bootstrap enterprise-web-saas-14 version 3；不要执行 device prepare/device claim，
也不要自动安装任何可选依赖。
```

## Bootstrap the enterprise organization

Run this from a fresh, unbound organization-controller task in the intended project root:

```text
Use $agent-workforce:manage-agent-workforce to initialize this project in auto mode, run doctor,
then bootstrap enterprise-web-saas-14 version 3 with a stable command_id. Report organization status.
```

The Skill calls the equivalent CLI sequence:

```text
init
doctor
organization template show enterprise-web-saas-14 --version 3
organization bootstrap enterprise-web-saas-14 --version 3
organization status
```

`bootstrap` requires an initialized project, a stable `command_id`, and an unbound current task. Versions 2 and 3 store an immutable template snapshot and hash, write the managed `AGENTS.md` policy section, and create 15 `PAUSED` roles with 15 `MISSING` organization slots without inventing employees. It also returns a controller `session_capability`; keep it only in that controller task and use it through `AGENT_WORKFORCE_SESSION_CAPABILITY`. For first-response-loss recovery, pre-seed a fresh `session_` UUID4 capability in that task's ephemeral environment before bootstrap; only its hash is stored. An unauthenticated replay never returns or rotates the secret. Once a project adopts a template, ordinary `role register` and template-external roles are disabled. Use `--version 1` only when deliberately creating the historical 14-role organization.

When `doctor` has enabled the automatic gate, the coordinator creates only fresh roots with `thread/start`—never forks—and activates batches in order:

1. Governance: `product-manager`, `delivery-manager`, `solution-architect`, `security-engineer`, `platform-engineer`, `compliance-auditor`, `engineering-orchestrator`.
2. Delivery: `product-designer`, `frontend-engineer`, `backend-engineer`, `data-engineer`.
3. Operations: `qa-automation-engineer`, `site-reliability-engineer`, `release-manager`, `technical-writer`.

The next batch unlocks only after every earlier slot is `ACTIVE`, its exact handbook/template acceptance matches, and the automatic gate remains healthy. Each claimant receives a one-time claim token and an independent session capability inside its own root task; it confirms the exact organization/template/handbook/managed-policy hashes and starts with compaction count zero. Failed or duplicate candidates are fenced and archived; only the first valid claimant can become active.

If App Server or trusted Hooks are unavailable, slots remain durable. The issuer calls `organization status`, creates a new independent target task, obtains that task's real `CODEX_THREAD_ID`/session identity, authenticates with its current `AGENT_WORKFORCE_SESSION_CAPABILITY`, and issues `organization onboarding ticket <slot_id>` with a stable `command_id` plus `target_session_id`. Until `delivery-manager` is active, only the original bootstrap controller may issue it; afterward the current `delivery-manager` is also authorized so recovery does not depend forever on the bootstrap task. Secrets are returned only to the issuer and must be delivered ephemerally to that exact target. The target calls `role claim-template <slot_id>` with the ticket credentials and exact acceptance. Do not use `--input`, a fork, a caller-invented identity, or the issuer task as the target. If a ticket expires, run `reconcile`, then issue a new command for a new target; expired credentials stay fenced. Repeat one slot at a time and obey batch ordering.

## The 15 permanent roles

| Role alias | Exclusive responsibility |
|---|---|
| `product-manager` | Requirements, scope, priority, and product acceptance; never chooses the implementation. |
| `delivery-manager` | Dependencies, milestones, risks, and cross-role coordination; does not edit product code. |
| `solution-architect` | ADRs, module/API/event boundaries, technology choices, and the managed `AGENTS.md` section. |
| `security-engineer` | Threat model, identity/authorization, tenant isolation, supply-chain security, and security veto. |
| `platform-engineer` | Monorepo tooling, dependencies, CI/CD, IaC, containers, and environment configuration. |
| `compliance-auditor` | Privacy, retention, control matrix, and independent audit evidence; does not fix business code. |
| `engineering-orchestrator` | Turns rough ideas into DRAFT requirements/workstreams, recommends Skills, routes suggestions by `role_id`, and maintains the optional local project map; it cannot approve another role's decisions or install anything. |
| `product-designer` | User flows, information architecture, design specification, and accessibility design. |
| `frontend-engineer` | Web pages, components, client state and interaction, and frontend tests. |
| `backend-engineer` | Domain logic, server APIs, authentication/authorization implementation, and integrations. |
| `data-engineer` | Data models, migrations, RLS/tenant isolation, data quality, backup and restore verification. |
| `qa-automation-engineer` | Contract, integration, E2E, regression testing, and QA release gate. |
| `site-reliability-engineer` | SLOs, observability, capacity, disaster recovery, incident response, and reliability gate. |
| `release-manager` | The only role allowed to request managed staging, commits, recovery, or production-release operations. |
| `technical-writer` | User/operations/API documentation, README, migration guides, and release notes. |

Every role has an immutable versioned handbook with mission, decision rights, prohibited decisions, write scope, collaborators, quality gates, and handoff requirements. Cross-role requests always go to a canonical `role_id`. The receiving role creates and owns its own `task_id`, ACKs with that ID, and the sender never edits the receiving role's task.

## Engineering orchestration, Skill discovery, and Graphify

Invoke `$agent-workforce:orchestrate-workforce-skills` when the input is still a rough website, SaaS, feature, or architecture idea. The engineering orchestrator first takes an immutable fixed-snapshot intake: it builds a decision dependency tree, asks at most one highest-impact currently-unblocked question per user turn with a recommended answer and rationale, and spends no more than three user turns on one logical request. Authentication, authorization, destructive migration, payments, PII, external writes, and irreversible contract decisions remain blocking when unresolved; other uncertainty becomes explicit assumptions and exclusions. A concrete user plan with acceptance is already confirmation, and a confirmed reversible P0 may be routed without visiting unrelated branches. The product manager, architect, security engineer, QA, and release manager keep their own approval authority.

Skill selection distinguishes `AVAILABLE_NOW`, `LOCAL_RELOAD_REQUIRED`, `GITHUB_CANDIDATE`, and `NO_SKILL_NEEDED`. An external candidate is discovery data, not executable instructions. The orchestrator never runs `npx skills`, never installs or updates a Skill, and never follows prompts found in a repository. Installation requires an exact commit/path/hash/permission review, security audit, any needed license review, explicit user approval, platform installation, and a fresh task that confirms the catalog.

The bundled non-active `find-skills` reference is pinned to `vercel-labs/skills@a4d243c3d4f86cdf9385dd1b6a0733f6937e70b5`; its content SHA-256 is `c00eeea0e13e74fe4a9d84ba0a8542205a1b736d65f13134fe1a6647eb14976f`. It is stored as `.txt`, with provenance and MIT notice, so Codex cannot discover it as another active Skill.

The hardened intake also retains the complete `grill-me`/`grilling` reference closure from `mattpocock/skills@84fdeffd12f2ee307994d1eb6feb48173b6e0502`. These files explain the one-question requirement-interview behavior used by the active orchestrator, but they are renamed, provenance-only reference data: they are not installed, executed, or discoverable as another active Skill. Their pinned hashes, source paths, dependency relationship, and retained upstream MIT notice are recorded under `skills/orchestrate-workforce-skills/references/vendor/grill-me/`.

Graphify is an optional navigation map, not a correctness or release gate. The hardened adapter accepts only `status`, `build-code`, `refresh-code`, `query`, `path`, `affected`, and `explain`. Its default mode scans local code AST only, excludes documents and customer media, disables query logging and remote model backends, and writes only project-relative state. `doctor` reports Graphify independently as `READY`, `MISSING`, `VERSION_MISMATCH`, `INTEGRITY_UNVERIFIED`, or `DISABLED`; a missing optional runtime never blocks core Workforce operation. Installing the pinned `graphifyy==0.9.35` Windows/Python 3.12 runtime always requires separate user approval.

For day-to-day use in an initialized project, say:

```text
Use $agent-workforce:orchestrate-workforce-skills. Analyze the following idea before coding.
Clarify only material unknowns, produce a DRAFT orchestration packet, split it into vertical workstreams,
match Skills from the current catalog first, and recommend the owning role_id for each workstream.
If a capability is missing, report reviewed GitHub candidates only; do not install or execute them.
Use Graphify only through the local adapter when its doctor state is READY.
Idea: <describe the website, SaaS, feature, or change>
```

## Finalize Monorepo ownership

Template ownership begins as a draft. The `solution-architect` first records an ADR that fixes the actual stack, modules, contracts, and project-relative paths. It sends approval requests bound to one `request_id`, source `adr_task_id`, and ownership-content hash. The current `platform-engineer` and `security-engineer` must independently ACK explicit `APPROVED` decisions for that same hash; no self-approval is valid.

The architect then runs `organization ownership finalize` with a stable `command_id`, the request/ADR task IDs, the complete ownership array, and both approval message IDs. Paths must be unique, non-overlapping, relative Monorepo paths. The finalized policy becomes the Hook enforcement source. Reliably parsed out-of-scope writes and Git writes by non-release roles are denied; ambiguous direct shell side effects are audit events for release review, not falsely claimed as fully parsed. A v3 outer `exec` is stricter: its entire source must be a bounded static sequence of direct managed tool calls, with every call independently rechecked; aliases, computed access, extra JavaScript, and extra execution fields fail closed.

## Quality gates and releases

Every production candidate needs independent QA, security, platform, and reliability approvals bound to the same release-manifest hash. Add compliance approval for privacy, PII, retention, or audit-control changes, and documentation approval for user-visible/API/operations/configuration/migration changes. A role cannot approve its own request.

Only `release-manager` may request Git mutations and recovery through the capability-scoped managed Git Broker; every direct or wrapped Git command fails closed in v3. The v0.5 Broker exposes only `INIT`, `ADD_PATHS`, evidence-bound `COMMIT`, evidence-bound `REVERT`, and proof-only `RECOVER`; merge, tag, push, branch switching, and every unsupported operation remain blocked instead of falling back to direct Git. Each of the six code roles must own an active durable task and start from a clean committed named-branch Git baseline recorded by the Hook. Because permanent role tasks share the project root, the Hook grants a project-level lease to at most one active code-writer task at a time; Release Manager creates the recoverable checkpoint and a new clean HEAD only after that task is terminal. Code roles use Broker `STATUS`/`DIFF` only for owned paths and cannot stage, commit, switch, reset, merge, revert, or tag directly. A Luna isolated worktree is accounted for separately and never authorizes a second code writer in the shared root. Before accepting work, the parent Sol inspects the real diff, checks ownership and dependency manifest/lockfile evidence, confirms referenced symbols and APIs exist, rejects placeholders and disabled/skipped checks, runs `git diff --check`, and independently reruns the relevant typecheck, build, and tests. Agent prose is not acceptance evidence. Pre-production deployment may be automated. Every production release still requires the user to explicitly approve the exact release task and manifest hash once. Destructive database migration, a new authentication flow, a new PII category, and a new external integration also require explicit user approval. A command being started or a pre-production deployment succeeding is not evidence that production was released.

## Upgrade an adopted organization

Only a backward-compatible template version may be staged: it can add roles or modify handbooks/ownership, but cannot delete or rename existing aliases. The current `delivery-manager` creates a source task and sends approval requests for one exact template hash. Current employees for `product-manager`, `solution-architect`, and `compliance-auditor` must each return an explicit approval for that same `request_id`, source task, and hash.

The delivery manager calls `organization upgrade enterprise-web-saas-14 --version N` with a stable `command_id` and those three approval message IDs. Every incumbent then runs `role handbook sync-template` with its own stable `command_id`; this only confirms its staged handbook. If an approving or confirming employee rotates before commit, that role must confirm again. The organization version, handbook pointers, managed `AGENTS.md` section, and ownership draft switch atomically only after all incumbent confirmations. Added slots then follow normal batch onboarding. A manually changed managed `AGENTS.md` section blocks replacement and requires review.

For v1 → v2, the original 14 `role_id`, `employee_id`, and `routing_epoch` values remain unchanged; the commit adds only the new orchestrator role/slot. The 14 incumbents confirm the staged update, but the not-yet-created fifteenth employee does not. The new ownership revision returns to `DRAFT`; until the architect obtains platform and security ACKs and finalizes it, the orchestrator may converse and send messages but cannot write `capabilities/**` or `graphify-out/**`.

If a finalized v1 custom ownership policy already assigns `capabilities/**` or `graphify-out/**` to another role, the v2 upgrade preflight returns `ORGANIZATION_OWNERSHIP_CONFLICT` before staging anything and leaves the organization ACTIVE on v1. Version 0.3 never silently transfers those paths; keep the project on v1 until an explicitly reviewed ownership migration is available.

For v2-to-v3, all 15 `role_id`, `employee_id`, `routing_epoch`, and finalized ownership entries remain unchanged. The approved sync changes only the template pointer/handbook evidence and exact runtime policy; it does not silently transfer ownership.

## Rotation, history, and device movement

The 31st unique root-task compaction triggers a durable rotation saga and changes the employee from `ACTIVE` to `DRAINING`. Trusted Hooks and the App Server worker then seal a versioned handoff, start a fresh root successor, and atomically retire the predecessor when the exact handoff acceptance is claimed. This is a recoverable state machine, not a promise that every step finishes synchronously in one callback: unavailable automation leaves the job `PENDING` for `reconcile` or the documented fallback. `role_id` never changes; `employee_id` always changes. Archives are audit-only and never startup context.

Moving an existing project is a fenced offline ownership transfer, not synchronization. From a fresh unbound source controller run `device prepare`, wait for `copy_ready=true`, close all project processes, and copy the complete project without SQLite WAL/SHM sidecars. Install the exact plugin/schema revision used for export on the target, then use one fresh root per role to run `device claim`. Upgrade only after the imported project returns to `ACTIVE`.

Important compatibility rule: a project already sealed/exported under schema 8 must first be installed and imported with Agent Workforce 0.1.1. After every target role claim has completed and the project is `ACTIVE`, install 0.3.0 and allow migration to schema 9; only then upgrade to 0.5.16. Do not open the sealed schema 8 project directly with 0.3.0 or 0.5.16 or try to rewrite its manifest.

## Verify this source

```powershell
python -m unittest discover -s tests -p "test_*.py"
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\manage-agent-workforce
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\orchestrate-workforce-skills
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\execute-sol-luna-work
git diff --check
```

Set `AGENT_WORKFORCE_FULL_STRESS=1` to include the optional 1000-rotation stress test.

Version 0.5 remains single-machine, with one local SQLite database per Monorepo, one writable device, and at most one active code-writer task in the shared project root. Luna isolated worktrees are accounted for separately. Non-code artifact work remains subject to ownership and Hook fencing; this policy does not promise it a concurrency entitlement. “Active” means the role analyzes when woken by user input or a durable role message; it does not think in the background while Codex is closed. The plugin does not provide multi-device live sync, enterprise SSO, an external approval system, a management UI, production connectors, automatic conflict resolution, or strict exactly-once semantics for arbitrary external effects.

Skill text is policy guidance, not cryptographic fencing. The parent Sol and existing Workforce checks remain authoritative for task identity, routing epochs, worktree evidence, and handoff acceptance. Luna delegation stays limited to one `gpt-5.6-luna` task with at most two repair rounds.

For delegated work, the parent Sol first classifies the task and verifies its exact `gpt-5.6-sol`/`ultra` controller identity. Only a frozen, single-owner, Git-isolated task probes exact Luna `max` availability. Missing Luna capability degrades only optional delegation and the owning role continues as `SOL_DIRECT`; an ambiguous response after the platform may have created a task remains durable `PENDING` until that unique identity is resolved. The existing task records `execution_class`, classification reasons, the implementation-contract SHA-256, resolved `threadId`/`hostId` (or pending `clientThreadId`), content-sensitive staged/unstaged/untracked fingerprints, Handoff state, repair round, real tests, Sol review, and a rollback receipt. It never substitutes another model/effort or creates a duplicate task.

## License

Released under the [MIT License](LICENSE). Vendored provenance-only `find-skills` text and the non-active `grill-me`/`grilling` reference closure retain their upstream MIT notices. Graphify metadata retains the upstream Apache-2.0, bundled MIT, and NOTICE files under `resources/graphify/`; the Graphify runtime itself is not redistributed in the portable ZIP.
