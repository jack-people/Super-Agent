# Configuration templates

Start from one executor template. Copy it to `config.local.json` at the project root only if that file does not already exist. Edit the target repository, workspace and allowed users before enabling execution. For real executors, replace the blank or example `workspace_root` with the absolute path of a Git checkout you control. Keep credentials in the environment.

| Template | Purpose |
| --- | --- |
| [default.example.json](default.example.json) | Simulation for a first run |
| [executors/direct-model.json](executors/direct-model.json) | Model tools in OpenSandbox |
| [executors/agy.json](executors/agy.json) | Antigravity CLI. Set the first item of `executor_command` to the absolute executable path if needed |
| [executors/opensandbox.json](executors/opensandbox.json) | Sandbox with a placeholder command. Supply your own command |
| [executors/deepseek-opensandbox.json](executors/deepseek-opensandbox.json) | DeepSeek evaluator with a separate sandbox command to configure |
| [executors/aider.json](executors/aider.json) | Aider in a prepared image |
| [integrations/feishu.json](integrations/feishu.json) | Feishu channel settings |
| [integrations/github.json](integrations/github.json) | GitHub polling and delivery settings |

Merge only the channel fields you need into your existing configuration. Both integration examples use simulation. Override the file explicitly with `python -m super_agent --config config/default.example.json` for an isolated configuration choice.

## Answer dashboard reports in Feishu

For isolated projects with direct model review, a group webhook (`feishu`) can deliver a dashboard report and an application bot can receive answers. Set `dashboard_actor` to the dashboard owner, keep `dashboard_source` as `manual`, and enable Feishu intake. To opt in, add `"feishu_report_replies": {"feishu:ou_example": "oc_example"}` to local settings and restart. Replace both placeholders with an allowed sender and the allowed group that receives the webhook. All entries must name the same group.

Add the app bot to this group, subscribe to `im.message.receive_v1` and allow group mentions and [sending messages as the app](https://open.feishu.cn/document/server-docs/im-v1/message/create) (`im:message:send_as_bot`). With the `feishu` channel enabled, the bot sends pending question cards to the configured group. Reply to a card and mention the app bot. The service matches the quoted message ID to the delivered report, even with multiple projects waiting. No version or message read permission is needed for these cards.

If Feishu refuses the token or the send request, the group webhook can still deliver notifications. A standard webhook response has no message ID. For older cards without an ID the app can try to [read the quoted card](https://open.feishu.cn/document/server-docs/im-v1/message/get). If the app cannot identify the card, mention the app bot in a **new** message.

- If only one report is pending across all projects, start your answer with `1.`, as in `1. Use SQLite.`
- If the project has one pending report, you can also use the project name syntax shown on the webhook card.
- If the project name is ambiguous, use the dashboard or start your answer with the report's version, as in `V2-0123456789 Use SQLite.` Replace the example version with the one on the report.

Only the dashboard owner can approve execution.

## Direct model execution

Set an absolute workspace_root in a local copy of the template. Start with an explicit configuration file to select real execution. The host calls the model. The sandbox runs the tools. Keep executor_env_passthrough empty for model credentials.

Tool permissions are now split. Read tools (`list_files`, `read_file`, `search_text`, `get_diff`) need `workspace.read`. `write_file` needs `workspace.write`; `edit_file` needs `workspace.read` + `workspace.write`. `run_command` needs both `commands.run` and `workspace.write`, because arbitrary commands cannot be enforced read-only. The default ceiling for real executors still grants only `workspace.read`, `workspace.write` and `checks.run`, so an old configuration that omits the new permission silently loses `run_command` instead of keeping the old combined write+command grant. To migrate a trusted development configuration explicitly, add `commands.run` to `mandate_permissions` in `config.local.json`:

```json
"mandate_permissions": ["workspace.read", "workspace.write", "checks.run", "commands.run"]
```

Only grant `commands.run` to tasks trusted to execute arbitrary commands in the sandbox. Without it, direct-model tasks can still inspect files, search, and make local edits with `write_file` / `edit_file`. New high-privilege permissions (`commands.run`, `workspace.delete`, `mcp.access`, `network.access`) are never added implicitly by omitted configuration fields.

The Flash example sets evaluator_thinking to false and executor_thinking to true. Omit these fields or use null to leave the provider default unchanged. These switches target DeepSeek-compatible chat completions. Tool turns retain provider reasoning in the active conversation only.

Direct-model tasks default to unlimited cumulative tokens (`executor_task_tokens: 0`). To set a shared per-task limit, open **System settings → Tokens and usage**, select **Set limit**, enter a positive integer and save. Choose **Unlimited** and save to remove the limit. This setting overrides the configuration file for workers using the same state directory. It persists in `task-token-limit` and takes effect when execution starts, retries or resumes. A running execution keeps its original limit. Changing the limit preserves previously recorded usage and leaves the model context window unchanged.

**Task usage** lists each recent task from the sidebar. Open a task for a breakdown by provider and role. The total includes confirmed inputs and outputs across retries, approved planning drafts and other calls attributable to this task. Shared routing batches and standalone answers without a task ID have no individual task attribution. Unconfirmed requests are shown separately. Older ledger entries may have only a total.

Cost limits are independent. The example sets USD 0.10 per task (`executor_task_usd`) and USD 1.00 per host calendar day (`executor_daily_usd`) for direct workers sharing the same state directory. Set a limit to zero to disable it.

Each attempt reserves the UTF-8 request size plus a margin and the maximum response length before sending. Provider usage replaces the reservation. Missing usage, interrupted requests and failed retries retain their reservations. Estimates use executor_input_usd_per_million and executor_output_usd_per_million for every token, without cache discounts. Update both for the chosen model and pricing. These are conservative estimates, not provider billing controls. The local worker-budget.sqlite ledger persists across retries and restarts.

executor_repeat_limit stops identical consecutive rounds of tools and results. executor_stall_limit stops consecutive rounds where all tools fail. Zero disables either detector. Stops preserve partial changes and report blocked with a reason and usage estimates. Review the work before continuing.

## Model selection

Open **System settings → Model management** to set the default worker and independently configure requirements, routing, router tool planning, context review, step verification, test generation, delivery review, thread summaries, memory extraction and the semantic watchdog. Existing feature switches and approval requirements still apply. The DeepSeek option uses the corresponding configured HTTP connection and credentials. Leave the ID empty to use the configured model. Both providers retain separate model IDs when switching. The settings file in the state directory contains only backend selections and model IDs.

Under **My models**, select **Add model**. Choose an OpenAI-compatible API, an Ollama or LM Studio preset, or the local Codex CLI. Enter the API base URL including the version path (such as `/v1`) and an optional key. Remote endpoints require HTTPS. HTTP is only available on the service host's loopback interface. Fetch IDs from `/models` or enter one manually. Verification sends a short test prompt and can incur a charge. A text reply confirms connectivity only. The worker needs tool calling, and structured roles need JSON output. Set the context window manually if the service omits it.

In direct-model mode, select any enabled model in the composer to override the worker for one manual task. The approved task keeps its selection for queued execution and retries. If a custom connection or model ID changes, reconfirm the task before using it. Changing the worker leaves other roles independent. Context review follows the worker by default.

The state directory stores connection metadata in `model-library.json`. API keys live separately under `~/.super-agent/model-keys/` for the service account. Windows uses DPAPI. On POSIX these are plaintext files with mode 0600. The dashboard never returns stored keys. Changing the URL requires re-entering or clearing the key. Use a trusted dashboard and service host. Assign a role only if its input can be shared with that endpoint. Usage is counted when reported. Custom services do not inherit DeepSeek pricing.

Codex requires a recent native `codex` executable and a working CLI login. The service checks its PATH and, on Windows, the installed Codex desktop Store package. Check `codex login status` on the execution host. The dashboard suggests IDs from the local catalog if available. Actual access depends on the CLI account. Use a trusted local installation and choose only roles whose data you want sent to that account. See [Codex authentication](https://developers.openai.com/codex/auth/) and [non-interactive mode](https://developers.openai.com/codex/noninteractive/).

Each Codex request uses an ephemeral read-only CLI turn with structured output. Codex chooses tool calls. Super-Agent applies the existing permissions, sandbox, checkpoints and verification. Execution and context review share the per-task reservation limit. A CLI turn can use more than its reservation. Other roles contribute to displayed totals without reducing the worker's quota. Codex consumption uses the CLI's usage report and has no DeepSeek dollar estimate.

## Execution book (v2 planning, Flash execution)

`planner_model` is empty by default and keeps the legacy v1 requirements flow. Set it to a
non-empty model name to enable v2 execution books for new tasks. Planning runs once at the
initial stage through an isolated client that reuses the evaluator endpoint and API-key
environment variable; the worker/executor endpoint and key are never sent to the planner.
To approve the execution book, copy the exact confirmation command shown at the end of the book,
including its version label (`V{number}-{digest prefix}`), and send it in the same thread.
After approval, the planner is no longer called for execution, repair, verification, or resume.

Required composition for a non-empty `planner_model` (startup validation names every missing
field): `executor_mode=direct_model`, `executor_review_enabled=true`,
`context_management_enabled=true`, `evaluator_mode=model_gateway`, a configured
`evaluator_endpoint` and `evaluator_model`. Example fragment to merge into a working
direct-model configuration:

```json
{
  "executor_mode": "direct_model",
  "evaluator_mode": "model_gateway",
  "evaluator_endpoint": "https://api.deepseek.com",
  "evaluator_api_key_env": "SUPER_AGENT_LLM_API_KEY",
  "evaluator_model": "deepseek-v4-flash",
  "planner_model": "deepseek-v4-pro",
  "executor_endpoint": "https://api.deepseek.com",
  "executor_api_key_env": "SUPER_AGENT_LLM_API_KEY",
  "executor_model": "deepseek-v4-flash",
  "verifier_model": "deepseek-v4-flash",
  "executor_review_enabled": true,
  "context_management_enabled": true,
  "verifier_permissions": ["workspace.read", "checks.run"],
  "mandate_permissions": ["workspace.read", "workspace.write", "checks.run"]
}
```

`verifier_permissions` must include `checks.run` and the task mandate must also grant
`checks.run` for per-case independent checks to run. Without that intersection, every case is
recorded as `denied` and the step can never complete. Case profiles currently supported by the
host include `inspect` for artifact presence, `python_compile` for changed Python files,
`python_unittest` for independent behavioral tests and `dashboard_dom` for browser cases.
Zero or skipped tests, missing dependencies, timeouts, denied permissions and unsupported
profiles cannot satisfy a case.

### Offline browser verification

Set `opensandbox_image` to `super-agent-web-checks:browser-1`. Both the verifier and the
task need `workspace.read` and `checks.run`. The book must allow checks. Use `method=test`
with `profile=dashboard_dom` and list the HTML entry in the step's artifacts. Specify the
actions, viewport if relevant and observable results. Other images report this profile as
`unsupported` without generating a script.

Each case gets a fresh sandbox with network access denied. Chromium loads delivered HTML,
CSS, JavaScript modules and local assets at `https://project.invalid/<entry>` through
intercepted requests. There is no live backend or external website. A case may explicitly
require a same-origin API fixture. The synchronous Playwright page is available as
`self.page` in one independent unittest. The runner records the viewport and trusted input
events, checks for executed assertions and rejects uncaught page errors. A step can reuse
the verifier's script after a code change. Final review reruns cases on the delivery snapshot.

To run the opt-in integration tests with an existing OpenSandbox instance, set
`SA_TEST_DASHBOARD_DOM=1`, `SA_TEST_DOM_DOMAIN` and, if required, `SA_TEST_DOM_KEY` in the
test process environment. Run `python -m unittest tests.test_dashboard_dom.ChromiumIntegrationTests`.

Rollback: set `planner_model` to `""` (or remove it) to stop creating new v2 tasks. Tasks
already approved under v2 keep their persisted `workflow.plan` and digest in the context
store and continue to be validated against it; an older binary that does not understand
`schema_version: 2` must not take them over. Approved records, checkpoints and workspace
changes are never deleted by rollback.

## Batch 06 and 07 worker tools

The direct executor registers three additional tools. No MCP client or package installation is needed.

* `apply_patch` accepts up to 32 unique relative paths in `changes`. Create uses `content`. Edit and delete require the full file hash from `read_file`. Edits run in order and each old string must match exactly once. Deletion also requires `workspace.delete`. The sandbox validates the batch before writing and rolls back failed writes. If rollback or completion is uncertain, the executor refuses to import that sandbox.
* `run_check` requires `workspace.read` and `checks.run`. It accepts only `python_unittest` (discover under tests/) or `python_compile` (syntax only). Each check uses a disposable copy with no forwarded environment and a deny-all network policy. No custom command grant is needed. Results refer to the checked file manifest, become stale after edits and are reported separately from human acceptance. The model chooses when to request checks.
* `read_artifact` takes an opaque ID, a character offset and an optional limit up to 4000. Output references require the original tool grants and read access. Temporary outputs are local to the active attempt, with an 8 MiB aggregate cap, oldest first eviction and no archive for a single output exceeding the cap. They are closed when the attempt ends. Read, list and search results use a 32-entry task cache with version probes. Writes and arbitrary commands invalidate the cache.

Example patch arguments

```json
{"changes":[{"op":"create","path":"new.py","content":"value = 1\n"},{"op":"edit","path":"app.py","expected_sha256":"<sha256 from read_file>","edits":[{"old_text":"return 1","new_text":"return 2"}]}]}
```
