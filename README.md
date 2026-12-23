# Super-Agent

[![CI](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Super-Agent is a local Python runtime for engineering tasks. Use the chat dashboard to follow up while a task is running, run tasks in parallel, and review changes in isolated workspaces.

[Quick start](#quick-start) · [Just-in-time context](#just-in-time-context-management) · [Real execution](#real-execution) · [中文指南](docs/quickstart.zh-CN.md) · [Known limitations](Pending.md)

## Quick start

With Python 3.10 or later, run this command from the repository root.

```sh
python -m super_agent --config config/default.example.json
```

Open the **Dashboard login link** printed in the terminal. Keep the link private. Using the default `local-user` account, send these messages in the same conversation.

> Investigate why disabled accounts can still sign in.
>
> Start with a read-only review. List the files you would check.

Watch how the follow-up stays with the original task. **The example runs in simulation.** It needs no API key and does not read your repository, change files, or run tests. Press `Ctrl+C` to stop the service.

[Install on Windows, Linux, or macOS, or run with Docker →](docs/installation.md)

## How a task works

1. **Submit a request.** The router checks the repository and user permissions. One worker owns each task. Separate tasks can run in parallel.
2. **Follow up in the same thread.** The worker receives the updated requirements within its existing permissions. SQLite or PostgreSQL stores task state across restarts.
3. **Review the result.** With a real executor, inspect the changes and check results. Ask for revisions in the original thread.

## Just-in-time context management

**Each piece of information has its own lifecycle.** Structured task state keeps the goal, constraints, and next action in view. A worker investigating a login failure might keep the full log while tracing the error, retain a summary once it finds the cause, then archive the log after the fix. If the bug returns, the worker can retrieve the original by reference.

The runtime removes duplicates first. If input still reaches **80% of the budget**, the same worker decides what to keep, summarize, or archive based on the task at hand. This feature is experimental and off by default. Set `"context_management_enabled": true` in a `direct_model` configuration to try it.

[Information lifecycle (中文)](docs/即时上下文.md#信息生命周期) · [Design, examples, and offline tests (中文) →](docs/即时上下文.md)

## Real execution

Choose an [executor template](config/README.md). Copy it to `config.local.json` or merge it into your existing file. Set `repository`, `allowed_actors`, and the absolute path to your Git checkout in `workspace_root`. Keep credentials in environment variables.

| Goal | Executor |
| --- | --- |
| Let a model call built-in tools in a sandbox | [direct_model](config/executors/direct-model.json) requires a tool-calling model API and OpenSandbox |
| Run a coding command in a container | [opensandbox](config/executors/opensandbox.json) |
| Use an installed Antigravity CLI | [agy_cli](config/executors/agy.json) |
| Run a trusted command directly on the host | `local_process` runs without container isolation |

Start `python -m super_agent --config config.local.json` and check the active mode in the terminal. A saved mode in an existing state directory takes precedence. On a trusted single-user machine, setting `local_dashboard_access` to `true` allows dashboard access without a session on a loopback-only listener. Other local processes can also control tasks. Do not forward the port.

## Worker tools

In `direct_model` mode the host holds the API credentials. The model can use `find_symbol` to locate a function, `read_file` to inspect it, `edit_file` to change it, and `get_diff` to review the patch. The [dispatcher](super_agent/tools/dispatcher.py) checks permissions on each call.

Preset checks require `checks.run` and `workspace.read`. Custom commands require both `commands.run` and `workspace.write`. The default permission ceiling excludes `commands.run`. See the [configuration guide](config/README.md) before enabling it.

## Documentation

| Topic | Guides |
| --- | --- |
| Deployment | [Installation, Docker, and PostgreSQL](docs/installation.md) · [Cross-node takeover](docs/cross-node-deployment.md) · [GitHub and Feishu settings](config/README.md) |
| Internals | [Architecture](docs/architecture/CURRENT_ARCHITECTURE.md) · [Routing](docs/router-work-items.md) · [Tool registry](super_agent/tools/builtin/__init__.py) |
| Extensions | [Code navigation and MCP](docs/worker-navigation.md) · [Offline tool comparison](docs/worker-tool-comparison.md) |
| Development | [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changes](CHANGELOG.md) |

<details>
<summary>Run the tests</summary>

```sh
python -m pip install ".[dev]"
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

PostgreSQL tests require a dedicated database ending in `_test`. See [test setup](tests/test_repository_contract.py).

</details>

[MIT](LICENSE) © 2026 jack-people.
