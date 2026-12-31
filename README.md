# Super-Agent

[![CI](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/jack-people/Super-Agent/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Super-Agent is a self-hosted platform for software teams to work with AI agents.** Our long-term goal is an intelligent organization where people and agents share responsibility for outcomes.

Describe a goal and its acceptance criteria in the dashboard or Feishu. Agents can design, implement, and review changes within the permissions you grant. Return to the same thread to refine the request, inspect diffs and test evidence, or ask for revisions.

Today you can ask the team to fix a blank preview and verify it in the dashboard. We want you to be able to ask it to improve the first-attempt preview success rate over time. That still requires coordinating priorities across tasks, testing the combined changes, and measuring results after release. See the [product gap assessment (in Chinese)](docs/%E6%99%BA%E8%83%BD%E7%BB%84%E7%BB%87%E4%BA%A7%E5%93%81%E5%B7%AE%E8%B7%9D%E8%AF%84%E4%BC%B0.md).

[Quick start](#quick-start) · [How a task works](#how-a-task-works) · [Real execution](#real-execution) · [Context and memory](#context-and-memory) · [Delivery and recovery](#delivery-and-recovery) · [Deployment](#deployment) · [Chinese guide](docs/quickstart.zh-CN.md)

## Dashboard tour

[Watch the demo (MP4)](docs/media/workbench.mp4) · [Workspace](docs/media/workspace.png) · [Review a diff](docs/media/diff.png) · [Feature management](docs/media/advanced.png)

[![Select a project, inspect deliverables and review a configuration change](docs/media/tour.gif)](docs/media/workbench.mp4)

*The dashboard is in Chinese. This guide translates the controls into English.*

Choose a project in the sidebar. Press `Alt N` to start a chat or `Ctrl K` / `⌘ K` to find a previous task. Review files, diffs, previews and test results before accepting a delivery. The pulse icon opens the service overview.

If a request fails or is blocked, select **View error details** next to the message.

- To find similar issues across chats, open **Log Center** in the sidebar and select **Issues only**. Filter by time range, project, task ID, or issue type. Under **Model calls**, check whether the provider returned an error or Super-Agent blocked the request before sending it.
- Select **Call details** on a model or tool entry to inspect the redacted input and response for each attempt, including model output, tool arguments, and results. Select **View related requests** to compare calls and routing decisions.
- In the chat, open **Interaction history** to see the timeline for the current task or the entire thread.

To remove a project, open its **…** menu in the sidebar, choose **Delete project**, and check the name before confirming. The dashboard account for the `manual` channel must own the project. Resolve pending messages, background jobs, and queued, running, or paused tasks first.

Removing a project hides it from all users. Local files, history, and deliverables stay intact. Reopening the same folder creates a new project.

These 29 screenshots and the recording use a locally running, isolated dashboard with sample projects, tasks, model entries, a simulated folder picker and offline sandbox test records. The diff uses a temporary Git repository. Configuration writes affect only the demo instance.

<details>
<summary>Workspace and projects · 10</summary>

| New chat | Light theme |
| --- | --- |
| [![New chat](docs/media/workspace.png)](docs/media/workspace.png) | [![Light theme](docs/media/light.png)](docs/media/light.png) |

| Project menu | Open a local workspace |
| --- | --- |
| [![Project menu](docs/media/project-menu.png)](docs/media/project-menu.png) | [![Open a local workspace](docs/media/project.png)](docs/media/project.png) |

| Project options | Confirm project removal |
| --- | --- |
| [![Project options](docs/media/project-options.png)](docs/media/project-options.png) | [![Confirm project removal](docs/media/delete-project.png)](docs/media/delete-project.png) |

| Active tasks | Needs attention |
| --- | --- |
| [![Active tasks](docs/media/running.png)](docs/media/running.png) | [![Needs attention](docs/media/waiting.png)](docs/media/waiting.png) |

| Task ready for review | Progress query |
| --- | --- |
| [![Task ready for review](docs/media/conversation.png)](docs/media/conversation.png) | [![Progress query](docs/media/answer.png)](docs/media/answer.png) |

</details>

<details>
<summary>Delivery and history · 7</summary>

| Delivery files | Code changes |
| --- | --- |
| [![Delivery files](docs/media/files.png)](docs/media/files.png) | [![Code changes](docs/media/diff.png)](docs/media/diff.png) |

| Isolated preview | Test history |
| --- | --- |
| [![Isolated preview](docs/media/preview.png)](docs/media/preview.png) | [![Test history](docs/media/checks.png)](docs/media/checks.png) |

| Task timeline | Thread timeline |
| --- | --- |
| [![Task timeline](docs/media/timeline.png)](docs/media/timeline.png) | [![Thread timeline](docs/media/thread.png)](docs/media/thread.png) |


**Log Center and routing decisions**

[![Log Center and routing decisions](docs/media/routing.png)](docs/media/routing.png)

</details>

<details>
<summary>System settings · 6</summary>

| General | Appearance |
| --- | --- |
| [![General](docs/media/general.png)](docs/media/general.png) | [![Appearance](docs/media/appearance.png)](docs/media/appearance.png) |

| Token usage | Models and roles |
| --- | --- |
| [![Token usage](docs/media/tokens.png)](docs/media/tokens.png) | [![Models and roles](docs/media/models.png)](docs/media/models.png) |

| Add a model | Service overview |
| --- | --- |
| [![Add a model](docs/media/provider.png)](docs/media/provider.png) | [![Service overview](docs/media/activity.png)](docs/media/activity.png) |

</details>

<details>
<summary>Feature management · 4</summary>

| Identity and permissions | Configuration catalog |
| --- | --- |
| [![Identity and permissions](docs/media/access.png)](docs/media/access.png) | [![Configuration catalog](docs/media/advanced.png)](docs/media/advanced.png) |

| Rate limits | Review changes |
| --- | --- |
| [![Rate limits](docs/media/limits.png)](docs/media/limits.png) | [![Review changes](docs/media/changes.png)](docs/media/changes.png) |

</details>

<details>
<summary>Mobile layout · 2</summary>

| Mobile chat | Mobile settings |
| --- | --- |
| [![Mobile chat](docs/media/mobile.png)](docs/media/mobile.png) | [![Mobile settings](docs/media/mobile-settings.png)](docs/media/mobile-settings.png) |

</details>

### Configure the service

In the lower-left corner, open **System settings → Feature management**. Search all 196 `Config` fields by name or key across 13 categories. Reset individual fields, undo edits and review the changes before saving.

1. Any regular user with direct access to the local dashboard can edit these settings. No additional token is required. With `local_dashboard_access` enabled, anyone who can connect directly on this machine can change startup settings, including permissions, commands and network policies.
2. Bind to `127.0.0.1` and use `config.local.json` or another `*.local.json` file. Templates are protected. Without a configuration file the first save creates `config.local.json`.
3. **17 settings apply immediately** in the current process, covering HTTP limits, inbox capacity, selected alert thresholds and model circuit breakers. The other 179 fields are editable online and load on restart. Restart other processes separately. CLI flags and saved executor, model and token overrides can take precedence.
4. Database URLs, launch flags and secret values stay in the deployment environment. Commands, service endpoints, MCP definitions and registered projects are write-only replacements. Reload and review if the file revision has changed. Display preferences apply only to the current page.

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

On a single-node `direct_model` deployment, start a new task in the dashboard, choose the [workflow that asks you to approve the design before coding](docs/agent-workflows.md#%E5%85%88%E8%AF%95%E7%94%A8%E4%B8%80%E6%9D%A1%E6%B5%81%E7%A8%8B), and try this request.

> My multi-file website works locally, but the dashboard preview is blank. Reproduce the issue and explain the cause. Keep the isolation policy intact. After the fix, verify that styles load and buttons work in the dashboard preview.

The architect proposes a design and waits for you to approve it or request changes. The developer implements the approved changes. A reviewer inspects the code with read-only access before delivery checks run. Expand a step to see what each role handed off. You can also assign [skills and plugins](docs/extensions.md) to roles.

Roles work in sequence within this workflow. Separate [workers](docs/worker-scaling.md) can run independent tasks in parallel in isolated Git workspaces. Accepting a delivery confirms that snapshot. Merging and deploying are separate decisions.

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

**Shared dashboards use one operating identity.** With multiple allowed users, set `dashboard_actor` to an authorized user and `dashboard_source` to the intended channel, such as `manual`. A mismatch can cause a `404` for timelines, streams, and downloads. Timeline body access is enabled by default. Set `"timeline_body_access": false` to disable it. Metadata export remains off by default. Only enable `local_dashboard_access` on a trusted single-user machine. Other local processes can control tasks and read redacted details of individual calls. Keep the port private.

## Context and memory

- **Task context** tracks goals, constraints, progress, and next actions. With experimental [context management](docs/%E5%8D%B3%E6%97%B6%E4%B8%8A%E4%B8%8B%E6%96%87.md) enabled, the worker decides what to keep, summarize, or archive when deduplicated input reaches 80% of the effective budget. Set `"context_management_enabled": true` in `direct_model` to opt in.
- **Long-term memory** uses eligible evidence from the [interaction journal](docs/journal-memory.md). Recalled memories and model repetitions do not count as fresh evidence. Background extraction is off by default. Its initial shadow mode tracks progress separately and can incur model charges. Publishing and automatic approval require explicit configuration.
- **Model selection** shows planning, execution, and verification by default. Expand Auxiliary models for chat, memory, and monitoring. In Expert settings, [assign a model to an individual operation](docs/model-roles.md) or restore its default.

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
