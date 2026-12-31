"""Protection at existing application write boundaries. No HTTP approval override."""
from ..domain.errors import UserError

BUDGET = frozenset({
    "executor_task_tokens", "executor_task_usd", "executor_daily_usd", "memory_shadow_daily_tokens",
    "executor_input_usd_per_million", "executor_output_usd_per_million", "executor_max_tokens",
    "executor_max_steps", "executor_step_repair_calls", "evaluator_max_tokens", "memory_shadow_daily_calls",
})
PERMISSIONS = frozenset({"mandate_permissions", "worker_permissions", "router_permissions", "verifier_permissions"})
# These settings can change the authority, identity or execution boundary itself.
PROTECTED = BUDGET | PERMISSIONS | {
    "postgres_budget_ledger_id", "mandate_ttl_seconds", "allowed_actors", "registered_projects",
    "executor_mode", "executor_command", "executor_env_passthrough", "executor_sandbox",
    "executor_review_enabled", "opensandbox_network_policy", "opensandbox_image", "opensandbox_domain",
    "context_takeover_enabled", "auto_accept", "local_dashboard_access", "mcp_servers", "workspace_mode",
    "workspace_root", "shared_state_dir", "shared_storage_id", "cross_node_enabled", "repository",
    "timeline_body_access", "timeline_export_access", "memory_auto_publish_enabled",
}
DENIED = "高风险变更须通过 P4 独立双人审批和运维核验，不能从设置直接生效。"


def protected_budget(configs):
    # Inspect every configured mode, including real executors temporarily in simulation.
    return any(c.executor_mode != "simulation" or "rsi" in c.consumer_jobs or c.postgres_budget_ledger_id
               or c.cross_node_enabled or c.evaluator_mode != "rules" or c.memory_background_enabled
               for c in configs)


def check_settings(changes, values, defaults, config):
    for name, value in changes.items():
        previous = values.get(name, defaults[name])
        if name in PROTECTED and value != previous:
            raise UserError(DENIED)
        if name == "consumer_jobs" and ("rsi" in config.consumer_jobs or "rsi" in previous) and "rsi" not in value:
            raise UserError("不能通过设置关闭已启用的 RSI 复盘。")
