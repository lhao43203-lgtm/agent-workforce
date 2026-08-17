---
name: execute-sol-luna-work
description: Govern bounded implementation delegation from a Sol controller to exactly one Luna task. Use for v3 Workforce roles when work is frozen, one role owns every path, acceptance commands are explicit, and an isolated Git worktree is available.
---

# Execute Sol Luna Work

Use this Skill only from the current role-bound Sol controller for a v3 Workforce employee. Skill text is procedural guidance, not cryptographic fencing; Workforce identity, routing epochs, durable state, App Server capability checks, and the parent Sol's independent review remain authoritative.

## Verify the exact controller before classification

1. Use `$agent-workforce:manage-agent-workforce` read-only status to verify that this task is the current ACTIVE parent for the exact `employee_id`, `role_id`, and `routing_epoch`. Stop on stale, retired, draining, unbound, or mismatched identity.
2. Verify that the controller window is exactly `gpt-5.6-sol` with Codex effort `ultra`. Classify the task before probing Luna. Only after the task qualifies for delegation, verify that App Server exposes exactly `gpt-5.6-luna` with effort `max`. Never substitute another model, alias, or effort. If the Luna capability is unavailable, `max` is unavailable, or capability discovery fails, reclassify the owning implementation as `SOL_DIRECT`; only the optional delegation action is `DEGRADED`, never the owning task.
3. Require one current `IN_PROGRESS` active durable task owned by this exact employee and role. Read that task, the role handbook, current DRAFT or FINAL ownership, approvals, Git status, acceptance commands, and relevant local source with read-only tools. Do not mutate files, Workforce state, or external systems during this preflight.

## Classify conservatively

- Choose `SOL_DIRECT` whenever architecture, API behavior, public contracts, data semantics, permissions, security, concurrency, migration, an unknown root cause, approval, cross-owner scope, Luna worktree isolation, or acceptance is unresolved; also choose it whenever risk is high. Missing Luna isolation or Luna capability changes only delegation. A v3 code implementation with no clean committed named-branch project baseline is `BLOCKED, never SOL_DIRECT`, until Release Manager creates the recoverable checkpoint; analysis may continue, but Sol must not attempt a fenced product-file write.
- Choose `LUNA_DELEGATED` only when every material decision is frozen, exactly one role owns every touched path, public contracts/data semantics/permissions stay unchanged, isolated Git work is possible, and explicit acceptance commands are known.
- Sol may resolve hard decisions first and then reclassify only the frozen remainder. Reclassification does not loosen ownership or approval requirements. Sol and Luna never edit the same task concurrently.
- If work crosses owners, return it to `engineering-orchestrator` and `delivery-manager` for `role_id` splitting. One Luna task never crosses finalized ownership.

## Freeze a self-contained implementation contract

Before dispatch, write one self-contained frozen implementation contract that Luna can execute without making product, architecture, API, data, security, migration, concurrency, ownership, or approval decisions. Include:

- objective, in-scope paths, explicit exclusions, and the single owning `role_id`;
- frozen decisions and assumptions, required behavior, unchanged public/data/permission contracts, and prohibited operations;
- exact acceptance commands, expected artifacts, real-diff review criteria, and stop/report conditions;
- the exact model/effort (`gpt-5.6-luna` + `max`), isolated worktree, no-fork/no-subagent rule, and no commit, push, deploy, publish, install, production/external write, or archive authority.

Canonicalize that contract and record its implementation-contract SHA-256. Do not dispatch a contract containing TBD decisions.

## Update the existing-task checkpoint

Use the existing manage Skill and ordinary task update; add no Workforce CLI command, database table, or schema field. The existing-task checkpoint must contain all of:

- `execution_class` and concrete classification reasons;
- implementation-contract SHA-256;
- Luna `threadId` and `hostId`, or unresolved `clientThreadId` until it is resolved;
- Local `HEAD` plus content-sensitive staged, unstaged, and untracked fingerprints;
- handoff state, repair round, real test results, and Sol review result.

Fingerprints must detect content changes, not just dirty path names: hash the staged diff, unstaged diff, and each untracked path plus file bytes. Never place a session capability, claim token, handoff token, secret, or hidden reasoning in the checkpoint.

## Select the Git starting state

- A code role must not edit product code until it owns one active durable task, a committed named-branch baseline HEAD exists, the worktree is clean at lease capture, and the Hook records a project-level active-task single-writer lease bound to the exact `task_id`, `employee_id`, `role_id`, HEAD, and branch. The shared project root permits at most one active code-writer task at a time. DRAFT ownership permits audited, reversible writes only inside the role's literal default owned paths; FINAL ownership is required before changing ownership or releasing, but never widens the shared-root code-writer lease. A Luna isolated worktree is accounted for separately and does not authorize another shared-root writer.
- Code roles never run Git mutations and never invoke Git directly. They use the capability-scoped managed Git Broker only for owned `STATUS` and `DIFF` inspection. The exact Release Manager Git allowlist is `INIT`, `ADD_PATHS`, evidence-bound `COMMIT`, evidence-bound `REVERT` (the controlled `git revert` recovery), and no-op/proven-complete `RECOVER`; only `release-manager` may request these mutations or recovery, and only after the active code task is terminal and the single-writer lease is releasable. Every direct or wrapped Git command fails closed.
- For a clean named branch, create the isolated Luna worktree from the recorded Local `HEAD` and branch identity.
- For a dirty/untracked working tree, preserve the parent tree and create an isolated starting state that includes the exact recorded staged, unstaged, and untracked content fingerprints. The contract must say how that baseline is materialized and verified without overwriting user work.
- If Luna isolation cannot reproduce an otherwise valid project baseline, use `SOL_DIRECT`. If the v3 project itself has no clean committed named-branch baseline, mark code implementation `BLOCKED` and route the exact recovery action to `release-manager`; do not loop Sol against the Hook fence.

## Create exactly one resulting Luna task

1. Request exactly one `gpt-5.6-luna` + `max` task, with no fork and no subagents. "Exactly one" means one resulting task, not one attempted create call.
2. Every Luna creation, continuation, and repair turn must explicitly request `gpt-5.6-luna` with effort `max`. A task title, inherited UI selector, Handoff, or prior turn must not be trusted as model evidence. If the exact override cannot be applied and verified before a Luna task exists, do not send the turn: mark only optional delegation `DEGRADED` and continue the owning task as `SOL_DIRECT`. If creation returned an ambiguous identity after the platform may already have created a task, keep that exact creation action `PENDING` until the unique task is resolved; never create a replacement.
3. If creation returns only `clientThreadId`, resolve it to the corresponding `threadId` and `hostId` before any retry. If the outcome is ambiguous or a response is lost, list/find the unique task by the recorded client identity and frozen contract before retrying. Reuse that unique task; never create a duplicate.
4. Persist the resolved identity in the existing checkpoint. Do not create another Luna task during repair, transport, or recovery.
5. Luna may edit only its isolated worktree. It must return changed paths, the real diff, exact commands/results, failures, and the resulting Handoff state. It must not call Workforce CLI or receive the parent's capability.

## Review, Handoff, and repair

1. Before accepting Handoff, verify the parent is still the ACTIVE exact `employee_id`, `role_id`, and `routing_epoch`; a stale or retired parent rejects it, and never disclose its capability to Luna.
2. Verify the Local baseline still matches the checkpoint before Handoff. Unexpected parent or Luna baseline drift stops acceptance.
3. Handoff the same task once, inspect the baseline plus the real diff and changed paths, reject cross-owner or out-of-contract edits, and independently rerun the key acceptance commands as Sol. Run `git diff --check`. Verify every added dependency against the dependency manifest and lockfile; verify referenced symbols and APIs exist in the checked-out source or pinned official dependency; reject invented packages, nonexistent methods, placeholder or TODO implementations, swallowed failures, disabled checks, skipped tests, fabricated tests, and assertions that cannot fail.
4. Independently run the applicable typecheck, build, and test commands and record their exact results with the Sol review result in the existing checkpoint. Luna output is never acceptance evidence; neither a turn response, create response, claimed Handoff, nor copied command output proves acceptance.
5. If review fails, send the same Luna task a concrete diff finding or failed command and reuse it for at most two repair rounds. Never create a second Luna task. Once the task is already Local after Handoff, do not issue a second Handoff; continue repairs in that same task state and re-review its actual diff.
6. After two failed repair rounds, stop delegation and return the remaining work to `SOL_DIRECT`. Continue only through the same Luna task during repairs; never accept a failed diff directly. If repair cannot make the actual diff pass review, use the recovery receipt and roll back before rerouting.

## Produce recovery and anti-hallucination receipts

Before declaring either `SOL_DIRECT` or `LUNA_DELEGATED` implementation complete, the parent Sol must record a recovery receipt (the durable rollback receipt) containing the baseline HEAD, branch/worktree identity, active task and lease identity, changed paths, review outcome, and recovery boundary. Never promise exact path restoration. For an uncommitted mistake, the owning code role applies a reviewable reverse patch and reruns acceptance without a Git mutation. For a committed mistake, `release-manager` asks the managed Git Broker to create a traceable evidence-bound `REVERT`; destructive whole-tree recovery remains forbidden.

Also record an evidence-backed review verdict: baseline plus the real diff inspected, ownership checked, dependency manifest and lockfile checked, referenced symbols and APIs exist, `git diff --check` passed, applicable typecheck, build, and test commands independently rerun, and no placeholder, TODO, disabled assertion, swallowed error, fabricated fixture, fabricated test, or skipped test created a false green result. Agent prose and claimed test output are never review evidence.

## Preserve approval and risk boundaries

High-risk authentication or authorization work, destructive migration, payments, secrets, production/external writes, breaking public contracts, PII, and dependency upgrades still require the existing user and specialist approvals. Delegation never supplies or bypasses those approvals. If any such decision remains unresolved, classify the work `SOL_DIRECT`.

Concrete decisions:

- `LUNA_DELEGATED`: decisions and ownership are frozen; implement 120 repetitive typed adapters under one role-owned package, preserve every public signature and data rule, and run the listed unit/type commands. This is frozen high-volume mechanical implementation.
- `SOL_DIRECT`: diagnose an intermittent authorization bypass with an unknown root cause; the outcome may change permissions and security policy.
- `SOL_DIRECT`: design or execute a destructive migration, payment or PII flow, concurrency protocol, dependency upgrade, or breaking public-contract change.
- `SOL_DIRECT`: a "mechanical" bulk edit whose acceptance commands, ownership, or baseline are not yet fixed.

If any condition becomes false, keep or return the work to direct Sol execution. The parent Sol owns final acceptance, durable checkpointing, and routing.
