# Super-Agent

[![CI](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Super-Agent is a self-hosted assistant for engineering tasks. Send a request in the dashboard or Feishu, add constraints while work is in progress, and review the diff, checks, and deliverables in the same thread. Workers can handle separate tasks in parallel using isolated Git workspaces.

[Quick start](#quick-start) · [Real execution](#real-execution) · [Context and memory](#context-and-memory) · [Delivery and recovery](#delivery-and-recovery) · [Deployment](#deployment) · [中文指南](docs/quickstart.zh-CN.md)

## Quick start

Use Python 3.10 or later. From the repository root, preferably in a virtual environment, run the following commands.

```sh
python -m pip install .
python -m super_agent --config config/default.example.json --database-url= --state-dir log/demo --port 0
```

Open the **Dashboard** login link printed in the terminal. Keep the link private. As `local-user`, send these two messages in the same thread.

> Investigate why disabled accounts can still sign in. Start with a read-only review and list the files to inspect.

> Also focus on sessions created before the account was disabled.

Watch the receipts and task status, then refresh the page and reopen the thread. **Simulation** needs no model key and does not inspect your repository, edit files, or run tests. The empty `--database-url=` overrides any PostgreSQL URL in your environment. The demo uses SQLite under `log/demo` and a free port. Press `Ctrl+C` to stop it.

## How a task works

| Stage | What happens |
| --- | --- |
| Submit | The dashboard gets a receipt after the database stores the message. HTTP `202` means accepted. Retrying the same submission with its original idempotency key reuses the receipt. |
| Follow up | The router processes messages in order within a thread. Other threads can progress concurrently. A follow-up does not grant extra permissions. |
| Reconnect | Server-sent events (SSE) resume from a persisted cursor. If the cursor is unavailable, the client receives a fresh snapshot. Access is checked again during streaming. |
| Review | Inspect changes and verification evidence, request revisions, or download the deliverable. The authorized timeline links model calls, tool operations, and results. |

## Real execution

Choose an [executor template](config/README.md) and merge the required fields into `config.local.json`. Set `repository`, `allowed_actors`, and the absolute path to a trusted Git checkout in `workspace_root`. Supply credentials through the environment. Check tool permissions, model pricing, and budget limits before running tasks.

| Executor | Use it to |
| --- | --- |
| [direct_model](config/executors/direct-model.json) | Call a tool-capable model from the host and run its file, search, and check tools in OpenSandbox. |
| [opensandbox](config/executors/opensandbox.json) | Run a coding command in a prepared container image. |
| [agy_cli](config/executors/agy.json) | Use an installed Antigravity CLI. |
| `local_process` | Run trusted commands on the host without container isolation. |

The [tool dispatcher](super_agent/tools/dispatcher.py) checks each call. Preset checks require `checks.run` and `workspace.read`. Custom commands require `commands.run` and `workspace.write`. The default permission ceiling excludes `commands.run`.

### Start an existing configuration

Choose one command. The single-host `all` role runs the dashboard, coordinator, workers, and configured background jobs. No second instance is needed if the service is already running.

| Environment | Command |
| --- | --- |
| Windows with PostgreSQL configured | `.\run.ps1 -Config config.local.json -Role all` |
| Windows with SQLite | `.\run.ps1 -Database sqlite -Config config.local.json -Role all` |
| Python with dependencies running | `python -m super_agent --config config.local.json --role all` |

The Windows launcher loads `.env.local` and `.env` and defaults to PostgreSQL. The Python entry point reads the process environment and uses SQLite when `SUPER_AGENT_DATABASE_URL` is unset. Changing the connection does not migrate data.

Use the printed login link. The dashboard defaults to `http://127.0.0.1:8765/`. Check `/health/ready` and confirm `mode`, `database_backend`, and `runtime_role` in the authenticated `/api/status` response.

**Reading the banner.** On a single host or standalone worker, `mode=` identifies the executor selected at startup. For example, `DIRECT MODEL (OpenSandbox tools, network=deny_all) | mode=direct_model` means the host calls the model and tools run in OpenSandbox. A single host honors a valid saved selection. Check the live status after switching modes. Standalone workers use their own configuration. A control plane shows `configured_mode=` and `Workers: 0` because it starts no local workers.

**Sandbox networking.** With `allow_llm_only`, the current SDK adapter sends a default-allow policy with an empty egress list. Both sandbox modes flag this in the banner. Verify deployment-level controls before relying on restricted egress.

**Shared dashboards use one operating identity.** With multiple allowed users, set `dashboard_actor` to an authorized user and `dashboard_source` to the intended channel, such as `manual`. A mismatch can cause a `404` for timelines, streams, and downloads. Timeline body access and export are separate, disabled permissions. Only enable `local_dashboard_access` on a trusted single-user machine. Other local processes can control tasks. Keep the port private.

## Context and memory

- **Task context** tracks goals, constraints, progress, and next actions. With experimental [context management](docs/即时上下文.md) enabled, the worker decides what to keep, summarize, or archive when deduplicated input reaches 80% of the effective budget. Set `"context_management_enabled": true` in `direct_model` to opt in.
- **Long-term memory** uses eligible evidence from the [interaction journal](docs/journal-memory.md). Recalled memories and model repetitions do not count as fresh evidence. Background extraction is off by default. Its initial shadow mode tracks progress separately and can incur model charges. Publishing and automatic approval require explicit configuration.
- **Model selection** groups 11 operations under Router, Worker, Verifier, and Memory, with separate Planner and Watchdog settings. [Per-operation overrides](docs/model-roles.md) preserve each step’s tool permissions and verification requirements.

## Delivery and recovery

Download a ZIP for the files eligible for export. To keep local edits while revisiting a verified full version, restore it into a new directory. Older snapshots may support only ZIP download or export.

Enable [delivery storage](docs/delivery-storage.md) per project to deduplicate new full snapshots and set separate quotas for archives and exported copies. Before [retiring a worktree](docs/worktree-lifecycle.md), the service checks retention, ownership, integrity, and local changes.

## Deployment

A single host can queue messages and tasks in the database without Redis or a separate message broker. For independent services, prepare PostgreSQL first. Run `control-plane` to keep the dashboard and Feishu, or `coordinator` for headless operation. Scale `api`, `worker`, and `consumer` separately as needed. The optional v1 API uses a separate port, client credentials, and project grants.

| Topic | Guides |
| --- | --- |
| Installation and integrations | [Windows, Linux, macOS, Docker](docs/installation.md) · [GitHub and Feishu](config/README.md) · [FastAPI v1](docs/api-v1.md) · [Dashboard API](docs/internal-http-routes.md) |
| Scheduling and recovery | [Queue ordering](docs/queue-routing.md) · [Service roles](docs/service-roles.md) · [Worker scaling](docs/worker-scaling.md) · [Consumers](docs/background-consumers.md) · [Cross-node takeover](docs/cross-node-deployment.md) |
| Data and spending | [Schema](docs/database-schema.md) · [PostgreSQL failover](docs/postgresql-ha.md) · [Budget ledger](docs/postgresql-budget.md) · [Ledger migration](docs/budget-migration.md) |
| Operations | [Health, alerts, rate limits](docs/service-operations.md) · [Capacity tests](docs/capacity-drill.md) · [Mixed workloads](docs/mixed-capacity.md) |
| Development | [Architecture](docs/architecture/CURRENT_ARCHITECTURE.md) · [Routing](docs/router-work-items.md) · [Code navigation and MCP](docs/worker-navigation.md) · [Tool comparison](docs/worker-tool-comparison.md) |

<details>
<summary>Run the tests</summary>

```sh
python -m pip install ".[dev]"
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

PostgreSQL tests require a dedicated database ending in `_test`. See [test setup](tests/test_repository_contract.py).

</details>

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Known limitations](Pending.md) · [Changes](CHANGELOG.md) · [MIT](LICENSE) © 2026 jack-people.
