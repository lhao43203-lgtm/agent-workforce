# Implementation Plan: Enterprise Web/SaaS 14-Role Organization Template

## Overview

Upgrade Agent Workforce to plugin `0.2.0` and database schema `9`, while preserving schema-8 projects that do not adopt an organization template. Add a sealed `enterprise-web-saas-14` template, durable organization/slot/upgrade state, three-batch root-task onboarding, handbook staging and atomic upgrades, enforceable ownership gates, generated organization status, and portable release artifacts.

## Architecture Decisions

- Keep the JSON template as the single source of role handbooks and shared policy; persist a normalized immutable snapshot and SHA-256 in each adopting project.
- Represent vacant permanent roles as `PAUSED` role rows plus durable organization slots; never create placeholder employees.
- Add organization commands without changing existing success/error envelopes or non-template role behavior.
- Use database fencing and one-time hashed capabilities as the authority boundary; Hooks remain defense in depth.
- Extend the transactional outbox for onboarding and candidate cleanup so App Server failures converge through `reconcile`.

## Phases

### Phase 1: Contract and schema

- Add failing tests for template validation, schema-8 migration, bootstrap replay/conflicts, and status rendering.
- Add schema-9 organization, slot, approval, onboarding, and idempotency records.
- Add the canonical template loader/hash contract and organization service/CLI read/bootstrap commands.

### Phase 2: Role claiming and upgrades

- Add failing tests for one-time tickets, concurrent slot claims, template fences, handbook staging, approvals, and atomic cutover.
- Implement automatic/trusted claim paths, session capability binding, controlled expansion, and per-role handbook sync.

### Phase 3: Coordinator and policy enforcement

- Add failing fake-App-Server tests for gated three-batch `thread/start`, retries, loser/orphan archival, and degraded tickets.
- Add onboarding outbox actions and reconcile behavior.
- Add ownership finalization, deterministic path/Git authorization, ambiguous-shell auditing, and release evidence checks.

### Phase 4: Packaging and acceptance

- Update Skill/protocol/architecture/portable guidance and plugin metadata to `0.2.0`.
- Validate plugin and Skill, run the complete unittest suite and concurrency/stress checks, publish the read-only mirror, reinstall from the personal marketplace, and build a verified new-device ZIP.

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Existing schema-8 sealed transfers require the exporting version | High | Keep strict exact-version import; document import-before-upgrade and test migration only after ACTIVE import. |
| App Server responses can be lost | High | Persist candidate/job identity before external calls and reconcile by durable thread evidence. |
| Arbitrary shell scripts hide write targets | Medium | Block only confidently parsed violations, audit ambiguous commands, and require release review. |
| Fourteen root tasks exceed transient platform capacity | Medium | Gate creation in three batches and retry with durable backoff. |

## Completion Gate

- All schema-8 regression tests pass after migration support is added.
- Organization contract, concurrency, onboarding, upgrade, Hook, device, publisher, and portable tests pass.
- The 1000-rotation stress test preserves one role ID, unique employee IDs, one ACTIVE employee, and stale-employee fences.
- SQLite `integrity_check`, `foreign_key_check`, and custom invariants pass.

