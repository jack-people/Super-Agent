# Configuration templates

Start from one executor template. Copy it to `config.local.json` at the project root only if that file does not already exist. Edit the target repository, workspace and allowed users before enabling execution. For real executors, replace the blank or example `workspace_root` with the absolute path of a Git checkout you control. Keep credentials in the environment.

| Template | Purpose |
| --- | --- |
| [default.example.json](default.example.json) | Simulation for a first run |
| [executors/agy.json](executors/agy.json) | Antigravity CLI. Set the first item of `executor_command` to the absolute executable path if needed |
| [executors/opensandbox.json](executors/opensandbox.json) | Sandbox with a placeholder command. Supply your own command |
| [executors/deepseek-opensandbox.json](executors/deepseek-opensandbox.json) | DeepSeek evaluator with a separate sandbox command to configure |
| [executors/aider.json](executors/aider.json) | Aider in a prepared image |
| [integrations/feishu.json](integrations/feishu.json) | Feishu channel settings |
| [integrations/github.json](integrations/github.json) | GitHub polling and delivery settings |

Merge only the channel fields you need into your existing configuration. Both integration examples use simulation. Override the file explicitly with `python -m super_agent --config config/default.example.json` for an isolated configuration choice.
