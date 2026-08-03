# Agent Workforce

`agent-workforce` is a local Codex plugin for long-lived functional roles. A role keeps one stable `role_id`; each successor gets a new `employee_id`, a fresh root task, and only the sealed handbook and handoff needed to continue work. Tasks, messages, rotations, and visible-history archives remain in a project-local SQLite ledger.

The plugin provides:

- `$agent-workforce:manage-agent-workforce`, the only supported mutation workflow;
- project lifecycle Hooks for compaction counting, fencing, recovery, and temporary-subagent accounting;
- a short-lived App Server coordinator backed by transactional outbox and leases;
- safe one-way publishing from the development source to a personal read-only mirror.

It does not add an MCP server.

For a new-device/new-project installation, unpack the portable bundle and ask Codex to read `START_HERE_NEW_DEVICE.txt`. That guide publishes the plugin safely, preserves any existing personal marketplace entries, stops for manual Hook trust, and bootstraps a new project without invoking the old-project device-transfer protocol.

## Publish and install locally

Prerequisites on every device are Codex Desktop and Python 3.11 or newer available as `python` on `PATH`; the plugin uses only the Python standard library and never installs or copies runtimes silently.

The checked-out repository is the canonical development source. From its root, publish only through the bundled publisher:

```powershell
python scripts\publish_plugin.py
python scripts\publish_plugin.py --verify-only
```

The default mirror is `%USERPROFILE%\plugins\agent-workforce`. The publisher inventories and hashes managed files, stages the copy, atomically replaces a clean managed mirror, and marks published files read-only. It refuses an unmanaged target or a mirror changed since its last manifest. Never edit the mirror or synchronize it back to the development checkout.

Expose the mirror from the personal marketplace at `%USERPROFILE%\.agents\plugins\marketplace.json`, with the local plugin path resolved from the user-profile marketplace root (for this layout, `./plugins/agent-workforce`). Install or refresh it with `codex plugin add agent-workforce@personal --json`, verify `codex plugin list` reports `installed, enabled`, then completely restart Codex Desktop and use a new task. Never copy files into the plugin cache manually. See the official [plugin packaging and local marketplace guide](https://developers.openai.com/plugins/build/plugins).

Installing or enabling the plugin does not trust its command Hooks. Start a new Codex task, open `/hooks`, review the exact bundled definitions, and trust them explicitly. Any Hook change has a new hash and requires another review. Do not bypass Hook trust for normal operation. See the official [Codex Hooks guide](https://learn.chatgpt.com/docs/hooks).

## Initialize a project

In the project to manage, ask Codex:

```text
Use $agent-workforce:manage-agent-workforce to initialize this project in auto mode, run doctor, and register the first permanent role.
```

Initialization creates `.agent-workforce/workforce.sqlite3`, immutable handbook/handoff/archive files, and generated employee/task views. `init` in `auto` mode deliberately leaves the automatic gate `UNVERIFIED`; a successful post-initialization `doctor` App Server probe changes it to `READY`. If App Server, authentication, executable access, or trusted Hooks are unavailable, use `fallback` mode or follow the Skill's degraded recovery flow. Durable work remains pending rather than being reported as delivered.

`role register` and `device claim` return a per-task `session_capability`; automatic successor onboarding receives a separate capability in its coordinator-created task. Keep it in that task only. Normal employee mutations use `AGENT_WORKFORCE_SESSION_CAPABILITY`; handoff claim/commit carry it only in ephemeral stdin JSON, never an input file. The database stores only its hash and validates it together with the pre-bound task ID. A task ID or handoff token alone is not write authority.

The first App Server history sync establishes a per-session compaction baseline, so compactions from before a role was registered never age its first employee. `handoff prepare` returns non-secret `fallback_onboarding` metadata, but it never exposes the handoff token and cannot self-enroll an arbitrary task. If App Server or another trusted lifecycle path cannot pre-bind a fresh successor, the rotation remains pending instead of accepting a caller-selected task ID.

## Move a project to another device

This plugin supports a strict offline move, not simultaneous multi-device synchronization:

1. On the source device, checkpoint every unfinished task and finish active subagents, rotations, leases, and machine-bound outbox work.
2. Create a fresh migration-controller task that is not registered as an employee. From that task, use `$agent-workforce:manage-agent-workforce` to run `device prepare`. The command reads and seals every role task's visible history, natively archives those source tasks, freezes the source, checkpoints/truncates WAL, and returns `copy_ready=true`, a transfer ID, a one-time transfer token, and a manifest hash.
3. Review any `portability_warnings`. Task checkpoints, artifacts, and verification fields are business data: absolute paths in them are reported but never rewritten. Use project-relative paths for project artifacts and separately migrate external files.
4. Only after `copy_ready=true`, close every project process so no `workforce.sqlite3-wal` or `-shm` sidecar remains, then copy the whole project directory, including `.agent-workforce/`, to the new device. The old source remains `PROJECT_MOVED` and read-only.
5. Copy this self-contained plugin directory (or fetch the exact same revision), run its publisher on the new device, install the exact plugin/schema version that created the export, and trust its Hooks. Upgrade only after the import is ACTIVE. Open one fresh independent root task per role. In each task, run `device claim <role_id>` with the exact transfer ID, token, and manifest hash.
6. The project stays `IMPORTING` and normal writes remain fenced until every role has a new employee. The final claim changes it to `ACTIVE`; then run `doctor` to re-enable the target device's automatic gate.

Managed database paths are project-relative, so a copied project may live on another drive or under a path containing spaces or non-ASCII characters. The recovery copy of the transfer token lives in source-device private state outside the project and is not copied. An `AGENT_WORKFORCE_DEVICE_STATE_DIR` override is canonicalized and rejected if it is inside the project or traverses a reparse point. Do not copy a live WAL database, reuse a pre-`prepare` copy, or open the sealed source as a second writer.

## Verify the source

```powershell
python -m unittest discover -v
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\manage-agent-workforce
git diff --check
```

The optional full 1000-rotation test is enabled with `AGENT_WORKFORCE_FULL_STRESS=1`.

## Scope and privacy

Version 1 is local-disk, one SQLite database per project, and one writable device at a time. It supports a fenced offline source-to-target move, but no concurrent multi-machine synchronization, management UI, strict exactly-once guarantee for arbitrary external effects, or automatic file-conflict resolution. "Unlimited rotation" means no business generation cap; disk, application uptime, platform permissions, and Codex concurrency remain real limits.

Portable archives retain allowlisted visible conversation and safe tool metadata for audit. They exclude hidden reasoning, encrypted data, raw tool arguments/results, raw commands and output, working directories, and search queries. Archives are local plaintext until the user explicitly removes them; successors never read them during onboarding.
