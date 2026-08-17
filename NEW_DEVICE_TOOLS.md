# New-device tools and Skills

This is the short checklist for installing Agent Workforce on another Windows device. It describes required runtime tools; it does not grant access to an existing project's tasks or credentials.

## Required on every device

| Item | Why | Check |
| --- | --- | --- |
| Codex Desktop with App Server | Root-task creation, role wake-up, onboarding, and lifecycle reconciliation | Open Codex and verify App Server is usable |
| Codex CLI as `codex` | Installing the Personal plugin | `codex --version` |
| Python 3.11+ | Bundled CLI, publisher, worker, and tests | `python --version` |
| Windows PowerShell 5.1+ | Trusted static Hook wrapper | `$PSVersionTable.PSVersion` |
| Git 2.40+ | Code-role baselines, commits, rollback, and recovery | `git --version` |

GitHub CLI (`gh`) is not needed to run Agent Workforce. It is only needed for a maintainer who pushes this repository or creates a pull request:

```powershell
gh --version
gh auth login -h github.com
gh auth status
```

Never put a GitHub token in a task, message, checkpoint, repository file, or persistent environment.

## Included active Skills

- `$agent-workforce:manage-agent-workforce` — project ledger, organization bootstrap, tasks, messages, reconciliation, rotation, and device transfer.
- `$agent-workforce:orchestrate-workforce-skills` — bounded idea intake, workstream planning, role routing, and safe Skill recommendations.
- `$agent-workforce:execute-sol-luna-work` — Git-baselined code implementation, evidence review, testing, and optional bounded Luna delegation.

The package also includes lifecycle Hooks, the standard-library Workforce CLI/service, Git Broker, publisher, portable builder, templates, protocol references, and provenance-only references. It does not include an MCP server or the optional Graphify runtime.

## Optional Skills for website work

The workforce plugin does not silently install design or browser capabilities. A permitted live-site analysis or high-fidelity local clone may additionally use:

- `$product-design:url-to-code` and `$product-design:image-to-code` for URL or screenshot reconstruction;
- `$ui-ux-pro-max` for visual-system and interaction review;
- `browser:control-in-app-browser`, `chrome:control-chrome`, or `browser-testing-with-devtools` for browser inspection and verification;
- `gsap-core`, `gsap-react`, `gsap-timeline`, `gsap-scrolltrigger`, and `gsap-performance` only when the project uses GSAP.

These are separate catalog Skills, not Agent Workforce dependencies. Installation requires an explicit user decision and a fresh task that confirms the catalog. Do not install every optional Skill by default.

## Install from GitHub on a new device

Use a tagged release, not a moving branch:

```powershell
git clone https://github.com/<owner>/agent-workforce.git
cd agent-workforce
git checkout v0.5.15
python scripts\publish_plugin.py
python scripts\publish_plugin.py --verify-only
python scripts\install_personal_marketplace.py
codex plugin add agent-workforce@personal --json
codex plugin list
```

The publisher writes the managed mirror under `%USERPROFILE%\plugins\agent-workforce`. Then restart Codex Desktop, create a new independent task in the target project, review and trust `/hooks`, and run `doctor`. Automatic coordination requires `database_status=PASS`, `auto_gate=READY`, and `lifecycle_status=READY`.

For a new project, run `init`, `doctor`, and `organization bootstrap enterprise-web-saas-14 --version 3`. For an existing project, follow `device prepare`/`device claim`; never copy only `workforce.sqlite3`, reuse an old root task, or run two writable devices at once.

## Never upload these to GitHub

Do not commit any target project's `.agent-workforce/` directory or SQLite/WAL/SHM files; private customer data; session capabilities, claim or attempt tokens; GitHub tokens; `.env` files; private keys; build caches; personal Codex state; or a copied project workspace. If release-integrity reports a mismatch on another device, stop and investigate the exact file/hash.
