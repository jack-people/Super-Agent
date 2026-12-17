# Configuration templates

Set `task_timeout` to `null` to remove the task deadline and `opensandbox_timeout_seconds` to `null` to disable automatic expiration of task sandboxes. The executor destroys them on completion or cancellation. Check for leftover sandboxes after a process crash. Tool limits still apply. The evaluator gateway accepts `evaluator_timeout` from 1 to 3600 seconds per request, including routing and delivery review.

For a separate OpenAI-compatible Worker, set `executor_endpoint` and `executor_model` in the direct-model configuration. A separate endpoint uses only `executor_api_key_env` and sends no key when that field is empty. With no separate endpoint the Worker uses the evaluator address and credentials. Set `executor_llm_timeout` to `null` to wait indefinitely for an individual Worker response. Task and sandbox limits still apply.

### Routing, execution and verification

For `direct_model`, enable `executor_review_enabled` with a `model_gateway` evaluator. The following example keeps routing read-only and enables two rounds of corrections.

```json
{
  "router_permissions": ["workspace.read"],
  "worker_permissions": ["workspace.read", "workspace.write", "checks.run"],
  "verifier_permissions": ["workspace.read", "checks.run"],
  "executor_review_enabled": true,
  "verifier_max_revisions": 2
}
```

The router can look up tasks and status. Read access adds historical task artifacts. Only granting both read and checks allows isolated artifact execution. Worker tools follow the task grant and the configured ceiling. An explicit `mandate_permissions` also restricts the role settings.

The router model creates numbered acceptance criteria before execution. The Worker sees the expected outcomes and verification procedures. Absorbed changes to the requirements update the plan version. The verifier defaults to the evaluator model. Set `verifier_model` to select another model on that service. It receives bounded, redacted evidence and can request two more chunks from changed or inspected text files.

With execution permission, separate offline sandboxes compile changed Python files and run applicable unittest discovery. Behavior criteria require references to specific successful cases. Compilation, zero tests, entirely skipped suites and unsupported runtimes cannot establish functional success. Inspection can use text evidence alone. The current built-in runner supports Python only.

Checks and criterion batches finish before one combined report goes back to the Worker. Inspect `acceptance.json` and `review-<wave>-<round>.json` alongside the task report. Each record links the requirement version and snapshot to observations, evidence and corrections.

An explicit rejection returns feedback to the Worker in the same worktree under the original task deadline, permissions and token budget. Each round has its own step limit. `verifier_max_revisions` accepts 0–5 and defaults to 0. Exhausted revisions, service failures, stale evidence and invalid verdicts block delivery. See `review_history` in the task report.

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

## Direct model execution

Set an absolute workspace_root in a local copy of the template. Start with an explicit configuration file to select real execution. The host calls the model. The sandbox runs the tools. Keep executor_env_passthrough empty for model credentials.

Tool permissions are now split. Read tools (`list_files`, `read_file`, `search_text`, `get_diff`) need `workspace.read`. `write_file` needs `workspace.write`; `edit_file` needs `workspace.read` + `workspace.write`. `run_command` needs both `commands.run` and `workspace.write`, because arbitrary commands cannot be enforced read-only. The default ceiling for real executors still grants only `workspace.read`, `workspace.write` and `checks.run`, so an old configuration that omits the new permission silently loses `run_command` instead of keeping the old combined write+command grant. To migrate a trusted development configuration explicitly, add `commands.run` to `mandate_permissions` in `config.local.json`:

```json
"mandate_permissions": ["workspace.read", "workspace.write", "checks.run", "commands.run"]
```

Only grant `commands.run` to tasks trusted to execute arbitrary commands in the sandbox. Without it, direct-model tasks can still inspect files, search, and make local edits with `write_file` / `edit_file`. New high-privilege permissions (`commands.run`, `workspace.delete`, `mcp.access`, `network.access`) are never added implicitly by omitted configuration fields.

The Flash example sets evaluator_thinking to false and executor_thinking to true. Omit these fields or use null to leave the provider default unchanged. These switches target DeepSeek-compatible chat completions. Tool turns retain provider reasoning in the active conversation only.

The example limits each task to 200000 cumulative input and output tokens (executor_task_tokens) and USD 0.10 (executor_task_usd). All direct workers using the same local state directory share executor_daily_usd of USD 1.00 per host calendar day. Router calls and other hosts with separate state directories are outside this ledger. Set a limit to zero to disable it.

Each attempt reserves the UTF-8 request size plus a margin and the maximum response length before sending. Provider usage replaces the reservation. Missing usage, interrupted requests and failed retries retain their reservations. Estimates use executor_input_usd_per_million and executor_output_usd_per_million for every token, without cache discounts. Update both for the chosen model and pricing. These are conservative estimates, not provider billing controls. The local worker-budget.sqlite ledger persists across retries and restarts.

executor_repeat_limit stops identical consecutive rounds of tools and results. executor_stall_limit stops consecutive rounds where all tools fail. Zero disables either detector. Stops preserve partial changes and report blocked with a reason and usage estimates. Review the work before continuing.

## Execution book (v2 planning, Flash execution)

`planner_model` is empty by default and keeps the legacy v1 requirements flow. Set it to a
non-empty model name to enable v2 execution books for new tasks. Planning runs once at the
initial stage through an isolated client that reuses the evaluator endpoint and API-key
environment variable; the worker/executor endpoint and key are never sent to the planner.
After the user confirms `确认需求 V{number}-{digest prefix}`, the planner is never called again
for execution, repair, verification or resume.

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
host: `inspect` (step artifacts exist), `python_compile` (changed Python files compile) and
`python_unittest` (independent Flash verifier generates a unittest per case, preserving the
case ID, actions and expected result, and runs it in a disposable offline sandbox). A
`dashboard_dom` case can be approved in a book but has no adapter, so it is reported as
`unsupported` and never passes. Zero tests, all skipped, missing tests, timeouts, missing
dependencies, denied permissions and unsupported profiles are all recorded as not verified.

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
