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

## Direct model execution

Set an absolute workspace_root in a local copy of the template. Start with an explicit configuration file to select real execution. The host calls the model. The sandbox runs the tools. Keep executor_env_passthrough empty for model credentials. Only grant workspace.write to tasks trusted to execute commands in the sandbox. The current direct executor exposes both write_file and run_command under that grant.

The Flash example sets evaluator_thinking to false and executor_thinking to true. Omit these fields or use null to leave the provider default unchanged. These switches target DeepSeek-compatible chat completions. Tool turns retain provider reasoning in the active conversation only.

The example limits each task to 200000 cumulative input and output tokens (executor_task_tokens) and USD 0.10 (executor_task_usd). All direct workers using the same local state directory share executor_daily_usd of USD 1.00 per host calendar day. Router calls and other hosts with separate state directories are outside this ledger. Set a limit to zero to disable it.

Each attempt reserves the UTF-8 request size plus a margin and the maximum response length before sending. Provider usage replaces the reservation. Missing usage, interrupted requests and failed retries retain their reservations. Estimates use executor_input_usd_per_million and executor_output_usd_per_million for every token, without cache discounts. Update both for the chosen model and pricing. These are conservative estimates, not provider billing controls. The local worker-budget.sqlite ledger persists across retries and restarts.

executor_repeat_limit stops identical consecutive rounds of tools and results. executor_stall_limit stops consecutive rounds where all tools fail. Zero disables either detector. Stops preserve partial changes and report blocked with a reason and usage estimates. Review the work before continuing.
