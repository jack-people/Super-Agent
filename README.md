# Super-Agent

[![CI](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A local Python runtime for persistent engineering tasks, isolated execution, and human review.

Super-Agent connects a browser conversation dashboard to a task queue, workers, and durable state. Follow-up messages stay with their task, workers produce reviewable artifacts, and interrupted work can recover after restart.

**Development status** — Version 0.6.0 is an early-stage release. Simulation is the default. Real execution requires a configured workspace and executor. The built-in [Worker tools](#worker-tools) run without an external coding agent.

[中文指南](docs/quickstart.zh-CN.md) · [Architecture](docs/architecture/CURRENT_ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md) · [Known limitations](Pending.md)

## Just-in-time context management

**Core design principle (proposed).** Treat the model’s context window as limited working memory. A task may run for days, but the amount of information the model needs at each turn should depend mainly on the work at hand.

- **Navigate by task state.** One agent owns the task. It starts with milestones and refines the next step using the goal, constraints, progress, and acceptance criteria recorded in structured state.
- **Load details on demand.** The runtime uses dependencies and recent access to select essential facts and an index of related material. The agent can follow a summary back to a specific version of the source.
- **Release temporary material.** Update state after every turn and keep the conversation intact within a step. Once a step passes verification, carry its decisions and artifact references into a fresh context. When a source changes, revisit dependent conclusions and invalidate checks tied to the old version.

For example, a worker investigating a login failure might load the failing test and the authentication interface. The next step can start from the changed files, verification results, and open questions. Full logs remain available by reference. The router reviews any findings proposed for reuse across tasks.

## Features

- Submit engineering tasks and follow up in the local conversation dashboard.
- Execute through simulation, a configured CLI, OpenSandbox, or the built-in `direct_model` executor (host-side model API with tools running in OpenSandbox).
- Store conversations, task attempts, and review artifacts in SQLite or PostgreSQL.
- Receive GitHub events and optionally connect Feishu notifications.
- Review generated changes in isolated workspaces.

## Quick start

Download the ZIP from **Code → Download ZIP** and extract it, or clone this repository. Open a terminal in the project directory.

**Windows, Python 3.10+**

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
.\run.ps1
```

**Linux / macOS, Python 3.10+**

```sh
sh install.sh
.venv/bin/python -m super_agent
```

**Docker**

```sh
docker compose up -d --build
docker compose logs app
```

Open the Dashboard login link printed in the terminal or container logs. Send a task using the default local-user actor. The default simulation uses SQLite and serves the dashboard at 127.0.0.1:8765.

[Installation, wheel distribution, PostgreSQL, and deployment guide](docs/installation.md)

## Real execution

Copy a matching template from [config/](config/README.md) to `config.local.json`. Configure `repository`, `allowed_actors`, `workspace_root`, and the agent command for your environment.

Start `python -m super_agent` and use **系统状态与设置 → 执行模式** in the dashboard. Select your configured executor and click **切换模式**. Login is required.

Single-process services offer simulation and the real executor specified by the local configuration. The selection persists in the state directory. Queued tasks, running tasks, and background jobs must finish before switching.

The `direct_model` executor needs no external coding-agent CLI. The host calls an OpenAI-compatible model API with tool calling, and the model uses [Worker tools](#worker-tools) to operate on the sandbox workspace. Model credentials stay on the host. `run_command` requires both `commands.run` and `workspace.write`; the default permission ceiling does not grant `commands.run`. Old configurations without `commands.run` keep read/write tools but silently lose `run_command`; see [config/README.md](config/README.md) to migrate explicitly.

| Integration | Requirements |
| --- | --- |
| PostgreSQL | Run `pip install ".[postgres]"` and set `SUPER_AGENT_DATABASE_URL` |
| Feishu | Run `pip install ".[feishu]"` and configure credentials in environment variables |
| OpenSandbox | Install the `opensandbox` Python SDK and configure an OpenSandbox service and execution image |
| Local CLI | Install your coding agent and configure a target Git repository |

The PostgreSQL PowerShell utilities default to port `8001` and `D:\PostgreSQL\19\bin`. Adjust these for your installation. Keep tokens in environment variables and local settings in `config.local.json`.

## Worker tools

In `direct_model` mode, the router receives the request and one worker handles the task. For example, a worker can locate a function with `find_symbol`, read the relevant lines, make a targeted change with `edit_file`, run a configured check with `run_check`, and inspect the patch with `get_diff`.

The [built-in registry](super_agent/tools/builtin/__init__.py) defines 13 tools. Each task exposes only the tools its permissions allow. The [dispatcher](super_agent/tools/dispatcher.py) checks permissions, arguments, and time limits at invocation.

| Purpose | Built-in tools |
| --- | --- |
| Browse and search | `list_files`, `read_file`, `search_text` |
| Navigate code | `list_symbols`, `find_symbol`, `repo_map` |
| Change files | `edit_file`, `apply_patch`, `write_file` |
| Verify and review | `run_check`, `run_command`, `get_diff`, `read_artifact` |

- **Sandbox execution.** File operations and commands run in OpenSandbox. Preset checks require `checks.run` and `workspace.read`. Custom commands require `commands.run` and `workspace.write`.
- **Optional extensions.** Built-ins work without MCP. Install ripgrep in the sandbox for faster search or Tree-sitter grammars for JS/TS navigation. MCP is disabled by default and only exposes explicitly bound tools. Configure trusted executables only. Stdio servers run as the host user outside the sandbox. See [navigation and MCP setup](docs/worker-navigation.md).
- **Offline comparison.** Both versions passed 12 scripted replays. Across four tasks, tool calls fell from 10 to 8 while serialized input grew from 44,156 to 105,658 bytes. The [benchmark](docs/worker-tool-comparison.md) did not measure live model success, tokens, or cost.

## Architecture

```mermaid
flowchart LR
    Input[Dashboard and integrations] --> Router[Authorization and routing]
    Router --> State[(SQLite or PostgreSQL)]
    State --> Workers[Worker pool]
    Workers --> Execution[Worktree or OpenSandbox]
    Execution --> Review[Artifacts for human review]
```

See the [architecture guide](docs/architecture/CURRENT_ARCHITECTURE.md) for permissions, subscriptions, and recovery.

## Development

Use Python and Node.js to run the checks.

```sh
python -m pip install ".[dev]"
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

PostgreSQL integration tests require a dedicated database ending in `_test`. Setup instructions are in `tests/test_repository_contract.py`.

## Layout

| Directory | Contents |
| --- | --- |
| `super_agent/` | Application services, executors, adapters, and storage |
| [`super_agent/tools/`](super_agent/tools/) | Tool registry, dispatch, permissions, built-ins, code navigation, and MCP |
| `web/` | Browser dashboard |
| `tests/` | Python regression and dashboard contract tests |
| `scripts/` | Backup, migration, and integration verification |
| `docs/` | Setup, architecture, and design decisions |
| `docker/` | Example coding-agent container image |

## License

[MIT](LICENSE) © 2026 jack-people.
