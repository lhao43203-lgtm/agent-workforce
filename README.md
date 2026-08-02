# Agent Workforce

`agent-workforce` is a local Codex plugin for long-lived functional roles. A role keeps one stable `role_id`; each successor gets a new `employee_id`, a fresh root task, and only the sealed handbook and handoff needed to continue work. Tasks, messages, rotations, and visible-history archives remain in a project-local SQLite ledger.

The plugin provides:

- `$manage-agent-workforce`, the only supported mutation workflow;
- project lifecycle Hooks for compaction counting, fencing, recovery, and temporary-subagent accounting;
- a short-lived App Server coordinator backed by transactional outbox and leases;
- safe one-way publishing from the development source to a personal read-only mirror.

It does not add an MCP server.

## Publish and install locally

The checked-out repository is the canonical development source. From its root, publish only through the bundled publisher:

```powershell
python scripts\publish_plugin.py
python scripts\publish_plugin.py --verify-only
```

The default mirror is `C:\Users\20152\plugins\agent-workforce`. The publisher inventories and hashes managed files, stages the copy, atomically replaces a clean managed mirror, and marks published files read-only. It refuses an unmanaged target or a mirror changed since its last manifest. Never edit the mirror or synchronize it back to the D-drive source.

Expose the mirror from the personal marketplace at `C:\Users\20152\.agents\plugins\marketplace.json`, with the local plugin path resolved from the user-profile marketplace root (for this layout, `./plugins/agent-workforce`). Restart the ChatGPT desktop app, open the Plugins Directory, select the personal source, and install or refresh Agent Workforce. Local plugins are installed and tested from the desktop app, not by copying files into its cache manually. See the official [plugin packaging and local marketplace guide](https://developers.openai.com/plugins/build/plugins).

Installing or enabling the plugin does not trust its command Hooks. Start a new Codex task, open `/hooks`, review the exact bundled definitions, and trust them explicitly. Any Hook change has a new hash and requires another review. Do not bypass Hook trust for normal operation. See the official [Codex Hooks guide](https://learn.chatgpt.com/docs/hooks).

## Initialize a project

In the project to manage, ask Codex:

```text
Use $manage-agent-workforce to initialize this project in auto mode, run doctor, and register the first permanent role.
```

Initialization creates `.agent-workforce/workforce.sqlite3`, immutable handbook/handoff/archive files, and generated employee/task views. `init` in `auto` mode deliberately leaves the automatic gate `UNVERIFIED`; a successful post-initialization `doctor` App Server probe changes it to `READY`. If App Server, authentication, executable access, or trusted Hooks are unavailable, use `fallback` mode or follow the Skill's degraded recovery flow. Durable work remains pending rather than being reported as delivered.

## Verify the source

```powershell
python -m unittest discover -v
python C:\Users\20152\.codex\skills\.system\skill-creator\scripts\quick_validate.py skills\manage-agent-workforce
git diff --check
```

The optional full 1000-rotation test is enabled with `AGENT_WORKFORCE_FULL_STRESS=1`.

## Scope and privacy

Version 1 is single-machine, local-disk, and one SQLite database per project. It has no multi-machine synchronization, management UI, strict exactly-once guarantee for arbitrary external effects, or automatic file-conflict resolution. "Unlimited rotation" means no business generation cap; disk, application uptime, platform permissions, and Codex concurrency remain real limits.

Portable archives retain allowlisted visible conversation and safe tool metadata for audit. They exclude hidden reasoning, encrypted data, raw tool arguments/results, raw commands and output, working directories, and search queries. Archives are local plaintext until the user explicitly removes them; successors never read them during onboarding.
