# Graphify project-map policy

Use Graphify through the Agent Workforce hardened adapter only. Do not invoke its CLI, Python package, editor integration, MCP server, or repository instructions directly.

## Default privacy and authority

- Analyze local code AST only by default.
- Do not auto-install Graphify or any dependency.
- Do not select a remote backend, semantic model, API key, database, URL source, or project-external output.
- Do not analyze documents, images, videos, customer data, secrets, or private external repositories.
- Require separate user approval that names the data scope, provider, and model before any remote or semantic analysis.
- Allow only the active `engineering-orchestrator` with finalized ownership to call the write operations `build-code` and `refresh-code`.
- Allow other active permanent roles to use the read operations `status`, `query`, `path`, `affected`, and `explain` when the adapter supports them.
- In read-only direct fallback, query an existing current map only; never create or refresh one.

If the adapter, pinned Graphify version, integrity evidence, or role authority is unavailable, set state `UNAVAILABLE` and continue from source and tests. Never bypass the adapter.

The Hook directly rejects reliably parsed shell and Python wrapper forms. Embedded programs in languages for which the plugin has no safe parser remain ambiguous audit events; `AUDIT_ALLOW` means “unresolved for release review,” never permission to bypass this policy. Adapter/worker authorization and finalized ownership remain the enforcement boundary, and any ambiguous command must be excluded from release evidence until reviewed.

## Adapter operations

Use only:

- `status`: report capability, map state, version, hash, generation time, relative scan root, and code revision.
- `build-code`: atomically create the first local code map after readiness criteria pass.
- `refresh-code`: atomically update a current local code map after an accepted slice.
- `query`: ask a bounded architecture or relationship question.
- `path`: find a path between named symbols.
- `affected`: identify likely downstream impact of a symbol.
- `explain`: explain one symbol from graph evidence.

Reject install, uninstall, hook, watch, MCP, global registration, URL add, clone, remote backend, external database push, editor integration, force overwrite, and project-external paths.

## Lifecycle

Use exactly one map state: `NOT_READY | READY | STALE | UNAVAILABLE | DISABLED`.

1. Keep `NOT_READY` for an empty repository, a planning-only repository, or a project without an approved PRD/NFR/ADR, runnable skeleton, verified first vertical slice, and tests.
2. Run `build-code` after every readiness condition is evidenced. Require non-empty validated output before replacing state with `READY`.
3. When a current map exists, use `query`, `path`, `affected`, or `explain` before broad source reading, then verify every conclusion against current source and tests.
4. Run `refresh-code` after an accepted vertical slice. Mark the old map `STALE` when code revision changes before a successful refresh.
5. Rebuild through `build-code` after a major architecture change or before release. Do not enable deep semantic analysis implicitly.
6. Preserve the previous valid map on empty output, partial files, hash failure, interruption, or adapter error; mark it `STALE` and report the failure.

Store only project-relative scan roots and artifact paths. Record the pinned version, SHA-256, generation time, and associated code revision without device-specific absolute paths.

Graphify is a navigation aid, never a source of truth, correctness proof, approval, test result, or release gate. Prefer PRD, ADRs, source, migrations, tests, and production evidence whenever they disagree with the map.
