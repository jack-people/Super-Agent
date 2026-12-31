from .roles import ROLES
from dataclasses import dataclass, field
import math
import re
from .domain.errors import UserError
from .domain.mandates import KNOWN_PERMISSIONS

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KNOWN_CHANNELS = ("local_sink", "github", "feishu", "feishu_app", "webhook", "webhook_template", "github_stub", "feishu_stub")
_KNOWN_GITHUB_POLL_EVENTS = ("issues", "comments", "ci", "pulls")
_KNOWN_EVALUATOR_PROVIDERS = ("openai_compatible", "anthropic", "gemini")
_KNOWN_SANDBOX_NETWORK_POLICIES = ("deny_all", "allow_llm_only", "unrestricted")
DIRECT_MODEL_SANDBOX_START_POLICIES = ("eager", "parallel", "lazy")


def post_approval_model(config):
    """Return the model allowed after the initial planner approval.

    A v2 execution book reserves ``planner_model`` for the initial analysis.
    All subsequent worker/verifier calls must use a separate non-Pro model.
    """
    planner = str(getattr(config, "planner_model", "") or "").strip()
    model = (str(getattr(config, "verifier_model", "") or "").strip()
             or str(getattr(config, "executor_model", "") or "").strip()
             or str(getattr(config, "evaluator_model", "") or "").strip())
    if not planner:
        return model
    if planner and not model:
        raise UserError("approved execution requires a post-approval model")
    if planner and (model.casefold() == planner.casefold()
                    or re.search(r"(^|[-_/])pro($|[-_/])", model.casefold())):
        raise UserError("planner_model is reserved for initial planning; approved execution must use Flash")
    return model


@dataclass(frozen=True)
class Config:
    repository: str = "example/demo"
    allowed_actors: tuple[str, ...] = ("local-user",)
    workers: int = 2
    auto_accept: bool = False
    local_dashboard_access: bool = False
    proactive_kinds: tuple[str, ...] = ("issue",)
    max_attempts: int = 3
    step_delay: float = 0.6
    task_timeout: float | None = 30.0
    executor_mode: str = "simulation"
    executor_command: tuple[str, ...] = ()
    workspace_root: str = ""
    executor_model: str = ""
    # Initial planning only. Empty keeps the legacy v1 requirements flow; a non-empty
    # value enables the v2 execution book and an isolated planner client.
    planner_model: str = ""
    executor_effort: str = ""
    executor_sandbox: bool = True
    executor_env_passthrough: tuple[str, ...] = ()
    executor_resume_session: bool = True
    executor_stream_json: bool = False
    # V0.6 Direct-model executor (host-side tool-calling loop, tools run in OpenSandbox)
    evaluator_thinking: bool | None = None
    executor_thinking: bool | None = None
    executor_task_tokens: int = 0
    executor_task_usd: float = 0
    executor_daily_usd: float = 0
    executor_input_usd_per_million: float = 0
    executor_output_usd_per_million: float = 0
    executor_repeat_limit: int = 3
    executor_stall_limit: int = 4
    executor_max_steps: int = 24
    executor_step_repair_calls: int = 6
    executor_max_tokens: int = 4096
    executor_llm_timeout: float | None = 120.0
    # S2 start policy for the direct_model main sandbox: eager | parallel | lazy.
    direct_model_sandbox_start: str = "eager"
    # S4: opt-in automatic replacement of a confirmed-invalid sandbox, at most once per round.
    direct_model_sandbox_replace_enabled: bool = False
    direct_model_sandbox_max_replacements: int = 1
    executor_endpoint: str = ""
    executor_api_key_env: str = ""
    executor_review_enabled: bool = False
    router_permissions: tuple[str, ...] | None = None
    worker_permissions: tuple[str, ...] | None = None
    verifier_permissions: tuple[str, ...] = ("workspace.read",)
    verifier_model: str = ""
    verifier_max_revisions: int = 0
    watchdog_interval: float = 2.0
    heartbeat_timeout: float = 20.0
    # V0.3 Mandate boundaries
    mandate_permissions: tuple[str, ...] = ()
    mandate_ttl_seconds: int = 0
    # V0.3 Slow Path / Router LLM evaluation scaffolding
    evaluator_mode: str = "rules"
    evaluator_provider: str = "openai_compatible"
    evaluator_model: str = ""
    evaluator_endpoint: str = ""
    evaluator_api_key_env: str = "SUPER_AGENT_LLM_API_KEY"
    evaluator_timeout: float = 15.0
    evaluator_max_tokens: int = 1024
    evaluator_json_mode: bool = True
    evaluator_fallback_to_rules: bool = True
    # V0.3 Continuous Thread / Subscription follow-up waves
    max_followup_waves: int = 2
    # V0.3 Restrained Proactive Outbox channels
    outbound_channels: tuple[str, ...] = ("local_sink",)
    outbox_max_attempts: int = 3
    outbox_retry_base_seconds: float = 5.0
    outbound_request_timeout: float = 10.0
    # V0.3 GitHub Inbound Poller & REST API settings
    github_polling_enabled: bool = False
    github_poll_interval: float = 30.0
    github_api_base: str = "https://api.github.com"
    github_token_env: str = "SUPER_AGENT_GITHUB_TOKEN"
    github_poll_events: tuple[str, ...] = ("issues", "comments", "ci")
    github_request_timeout: float = 10.0
    # Optional Feishu application bot, using the official WebSocket SDK.
    feishu_enabled: bool = False
    feishu_allowed_chats: tuple[str, ...] = ()
    feishu_bot_open_id: str = ""
    # A webhook targets one group. Entries grant reply-to-report access only.
    feishu_report_replies: dict[str, str] = field(default_factory=dict)
    # V0.3 Semantic & progress Watchdog
    progress_timeout: float = 0.0
    loop_repeat_threshold: int = 8
    repeated_failure_threshold: int = 2
    # V0.6 Semantic Watchdog & In-Flight Nudge
    watchdog_max_nudges: int = 1
    watchdog_nudge_cooldown: float = 15.0
    watchdog_semantic_enabled: bool = True
    watchdog_semantic_interval: float = 30.0
    # Phase 4: bounded recovery backoff for transient failures
    recovery_retry_base_seconds: float = 5.0
    recovery_retry_max_seconds: float = 60.0
    # Phase 6: real dependency health probes used by recovery, startup and the API
    dependency_probe_timeout_seconds: float = 2.5
    dependency_probe_cache_seconds: float = 5.0
    # Phase 6: chain-of-recall over stored references, injected into Router project memory
    chain_recall_enabled: bool = True
    chain_recall_token_budget: int = 600
    chain_recall_max_depth: int = 3
    chain_recall_max_nodes: int = 10
    # Phase 6: concurrent Slow-Path batching (independent semantic events, one model call)
    batching_enabled: bool = True
    batching_wait_ms: float = 25.0
    batching_max_batch: int = 4
    batching_max_context_tokens: int = 6400
    # V0.4 Cross-Thread Global Project Memory
    memory_enabled: bool = True
    memory_max_items: int = 3
    memory_markdown_max_chars: int = 3000
    memory_thread_summary_threshold: int = 8
    # Asynchronous memory extraction. Disabled by default; shadow mode never
    # publishes model decisions to the durable memory table.
    memory_background_enabled: bool = False
    memory_background_mode: str = "shadow"
    memory_background_source: str = "journal"
    memory_background_project_id: str = ""
    memory_background_interval_seconds: float = 5.0
    memory_background_max_workers: int = 1
    memory_background_max_tasks_per_tick: int = 4
    memory_background_owner_id: str = ""
    # Fourth-stage controlled auto publication. Empty scopes means all scopes;
    # production rollout should keep this limited to explicitly approved scopes.
    memory_auto_publish_enabled: bool = False
    memory_auto_publish_max_items: int = 1
    memory_auto_publish_scopes: tuple[str, ...] = ("resident",)
    # V0.4.1 Section 3.3 Context Organization & Token Budgeting
    router_context_token_budget: int = 3200
    worker_context_token_budget: int = 6000
    context_spill_threshold_chars: int = 2400
    semantic_thread_summary_enabled: bool = True
    # Just-in-time context management (experimental, OFF by default).
    context_management_enabled: bool = False
    context_target_tokens: int = 0  # Auto. A positive value caps the usable input.
    context_soft_limit_tokens: int = 12000
    context_reserve_tokens: int = 4096
    context_recent_turns: int = 3
    context_index_max_tokens: int = 1500
    context_tool_preview_chars: int = 3000
    context_max_pinned_tokens: int = 4000
    context_provider_window_tokens: int = 0
    # Trusted task configuration: executable check IDs that cannot be waived by the model.
    context_required_checks: tuple[str, ...] = ()
    # T07/T08 management-cost controls (compact schemas / state view when JIT is on).
    context_compact_tool_schemas: bool = True
    context_compact_state: bool = True
    context_lease_seconds: float = 7200.0
    # S3/S5/S6: durable session log, execution-right takeover and shared-node references.
    context_session_log_enabled: bool = False
    context_shadow_rebuild_enabled: bool = False
    context_restore_enabled: bool = False
    context_session_retention_seconds: float = 86400.0
    context_takeover_enabled: bool = False
    cross_node_enabled: bool = False
    shared_state_dir: str = ""
    shared_storage_id: str = ""
    # V0.5 Section 5 Separation of Compute, State, and Environment
    runtime_role: str = "all"
    artifact_store_dir: str = ""
    cross_process_event_poll_interval: float = 0.5
    # V0.4 OpenSandbox Container Isolation
    opensandbox_domain: str = "http://127.0.0.1:8080"
    opensandbox_api_key_env: str = "OPEN_SANDBOX_API_KEY"
    opensandbox_image: str = "python:3.12-slim"
    opensandbox_network_policy: str = "deny_all"
    opensandbox_timeout_seconds: int | None = 300
    verifier_prewarm: bool = True
    github_identities: dict[str, str] | None = None

    mcp_enabled: bool = False
    mcp_servers: dict = field(default_factory=dict, repr=False, hash=False)
    # Workspace isolation & project scope
    workspace_mode: str = "isolated"
    managed_workspace_root: str = ""
    registered_projects: tuple[dict, ...] = ()
    channel_project_mappings: dict[str, str] = field(default_factory=dict)
    dashboard_actor: str = ""
    dashboard_source: str = "manual"
    timeline_body_access: bool = True
    timeline_export_access: bool = False
    journal_export_enabled: bool = False
    journal_export_destination: str = "local"
    consumer_jobs: tuple[str, ...] = ("memory", "export", "cleanup", "monitor", "reconcile")
    consumer_lease_seconds: int = 30
    consumer_batch_size: int = 50
    api_v1_port: int | None = None
    postgres_pool_min_size: int = 1
    postgres_pool_max_size: int = 8
    postgres_pool_max_waiting: int = 32
    postgres_pool_timeout_seconds: float = 5.0
    postgres_pool_close_timeout_seconds: float = 5.0
    postgres_statement_timeout_ms: int = 30000
    postgres_lock_timeout_ms: int = 3000
    postgres_ha_system_id: str = ""
    postgres_ha_standby: str = ""
    postgres_ha_max_lag_bytes: int = 16 * 1024 * 1024
    postgres_budget_ledger_id: str = ""
    memory_shadow_daily_calls: int = 100
    memory_shadow_daily_tokens: int = 1_000_000
    # Per-process admission. Queue limits are enforced under a database lock.
    http_submit_per_minute: int = 120
    http_read_per_minute: int = 1200
    http_control_per_minute: int = 120
    http_max_concurrent: int = 12
    http_max_per_client: int = 8
    http_max_per_project: int = 8
    http_max_streams: int = 32
    http_streams_per_client: int = 8
    http_streams_per_project: int = 8
    inbox_max_pending: int = 1000
    inbox_routing_concurrency: int = 4
    postgres_queue_notifications: bool = True
    api_offline_max_pending: int = 64
    job_lease_seconds: int = 30
    inbox_project_max_pending: int = 200
    inbox_client_max_pending: int = 100
    monitor_interval_seconds: int = 5
    monitor_queue_age_seconds: int = 60
    monitor_worker_stale_seconds: int = 90
    monitor_disk_min_mb: int = 128
    monitor_error_percent: int = 10
    monitor_latency_ms: int = 3000
    model_failure_threshold: int = 5
    model_cooldown_seconds: int = 60
    worker_cpus_per_slot: int = 0
    worker_pool_reserve: int = 0
    worker_repo_limit: int = 4
    worker_worktree_gc: bool = True
    worker_worktree_grace_seconds: int = 5
    delivery_storage: dict[str, dict[str, int]] = field(default_factory=dict)

    def __post_init__(self):
        from uuid import UUID
        try:
            if not isinstance(self.postgres_budget_ledger_id, str) or (
                    self.postgres_budget_ledger_id and str(UUID(self.postgres_budget_ledger_id)) != self.postgres_budget_ledger_id):
                raise ValueError
        except ValueError:
            raise UserError("postgres_budget_ledger_id must be a canonical UUID or empty") from None
        if self.postgres_ha_system_id != "" or self.postgres_ha_standby != "":
            if (not isinstance(self.postgres_ha_system_id, str)
                    or not re.fullmatch(r"[1-9][0-9]{0,19}", self.postgres_ha_system_id)
                    or not isinstance(self.postgres_ha_standby, str)
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", self.postgres_ha_standby)
                    or not self.postgres_budget_ledger_id):
                raise UserError("PostgreSQL HA requires a system ID, named physical standby and PostgreSQL ledger")
        for name in ("http_submit_per_minute", "http_read_per_minute", "http_control_per_minute",
                     "http_max_concurrent", "http_max_per_client", "http_max_per_project",
                     "http_max_streams", "http_streams_per_client", "http_streams_per_project",
                     "inbox_max_pending", "inbox_project_max_pending", "inbox_client_max_pending",
                     "monitor_queue_age_seconds", "monitor_worker_stale_seconds", "monitor_disk_min_mb",
                     "monitor_latency_ms", "model_failure_threshold", "model_cooldown_seconds"):
            if type(getattr(self, name)) is not int or not 1 <= getattr(self, name) <= 10**7:
                raise UserError(f"{name} must be a positive integer up to 10000000")
        if type(self.inbox_routing_concurrency) is not int or not 1 <= self.inbox_routing_concurrency <= 16:
            raise UserError("inbox_routing_concurrency must be an integer from 1 to 16")
        if type(self.postgres_queue_notifications) is not bool:
            raise UserError("postgres_queue_notifications must be a boolean")
        if (not isinstance(self.consumer_jobs, (list, tuple))
                or any(job not in ("memory", "export", "cleanup", "monitor", "reconcile", "rsi") for job in self.consumer_jobs)
                or len(set(self.consumer_jobs)) != len(self.consumer_jobs)):
            raise UserError("invalid or repeated consumer job")
        object.__setattr__(self, "consumer_jobs", tuple(self.consumer_jobs))
        if (type(self.journal_export_enabled) is not bool or not isinstance(self.journal_export_destination, str)
                or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", self.journal_export_destination)
                or (self.journal_export_enabled and self.timeline_export_access is not True)):
            raise UserError("journal export requires metadata export access and a local destination name")
        for name, low, high in (("job_lease_seconds", 3, 3600), ("consumer_lease_seconds", 3, 3600),
                                ("consumer_batch_size", 1, 500),
                                ("api_offline_max_pending", 0, 10**7), ("monitor_interval_seconds", 1, 300), ("monitor_error_percent", 1, 100),
                                ("memory_shadow_daily_calls", 1, 2**31 - 1),
                                ("memory_shadow_daily_tokens", 1, 2**53 - 1),
                                ("postgres_pool_min_size", 0, 1024), ("postgres_pool_max_size", 1, 1024),
                                ("postgres_ha_max_lag_bytes", 0, 2**63 - 1),
                                ("postgres_pool_max_waiting", 1, 65536), ("postgres_statement_timeout_ms", 1, 2147483647),
                                ("postgres_lock_timeout_ms", 1, 2147483647)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise UserError(f"{name} must be an integer between {low} and {high}")
        if self.postgres_pool_min_size > self.postgres_pool_max_size:
            raise UserError("postgres_pool_min_size cannot exceed postgres_pool_max_size")
        for name in ("postgres_pool_timeout_seconds", "postgres_pool_close_timeout_seconds"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= 300:
                raise UserError(f"{name} must be positive and at most 300 seconds")
        if type(self.local_dashboard_access) is not bool:
            raise UserError("local_dashboard_access must be boolean")
        from .tools.mcp.config import validate_servers
        validate_servers(self.mcp_enabled, self.mcp_servers)
        if type(self.feishu_enabled) is not bool:
            raise UserError("feishu_enabled must be boolean")
        if not isinstance(self.feishu_allowed_chats, (list, tuple)) or any(
            not isinstance(chat, str) or not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,120}", chat)
            for chat in self.feishu_allowed_chats
        ):
            raise UserError("feishu_allowed_chats must contain Feishu chat IDs")
        object.__setattr__(self, "feishu_allowed_chats", tuple(self.feishu_allowed_chats))
        if not isinstance(self.feishu_bot_open_id, str) or (
            self.feishu_bot_open_id and not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,120}", self.feishu_bot_open_id)
        ):
            raise UserError("feishu_bot_open_id must be a Feishu open_id")
        feishu_actors = self.allowed_actors if isinstance(self.allowed_actors, (list, tuple)) else ()
        has_feishu_user = any(
            isinstance(actor, str) and re.fullmatch(r"feishu:ou_[A-Za-z0-9_-]{1,120}", actor)
            for actor in feishu_actors
        )
        if self.feishu_enabled and (not self.feishu_allowed_chats or not has_feishu_user):
            raise UserError("Feishu requires allowed chats and allowed_actors entries in the form feishu:ou_xxx")
        if self.feishu_enabled and (
            not isinstance(self.outbound_channels, (list, tuple))
            or not any(channel in self.outbound_channels for channel in ("feishu", "feishu_app"))
        ):
            raise UserError("feishu_enabled requires a feishu or feishu_app outbound channel")
        if not isinstance(self.repository, str) or len(self.repository.split("/")) != 2 or any(not s or not all(c.isalnum() or c in "-_." for c in s) for s in self.repository.split("/")):
            raise UserError("repository must be owner/repo")
        if not isinstance(self.allowed_actors, (list, tuple)) or not self.allowed_actors or any(not isinstance(a, str) or not a.strip() or len(a) > 200 for a in self.allowed_actors):
            raise UserError("allowed_actors must be a list of non-empty names (at most 200 characters)")
        object.__setattr__(self, "allowed_actors", tuple(self.allowed_actors))
        if (not isinstance(self.feishu_report_replies, dict)
                or any(not isinstance(actor, str) or not actor.startswith("feishu:ou_")
                       or actor not in self.allowed_actors or chat not in self.feishu_allowed_chats
                       for actor, chat in self.feishu_report_replies.items())
                or len(set(self.feishu_report_replies.values())) > 1):
            raise UserError("feishu_report_replies must map allowed Feishu users to the webhook's one allowed chat")
        if self.api_v1_port is not None and (
                type(self.api_v1_port) is not int or not 0 <= self.api_v1_port <= 65535
                or self.workspace_mode != "isolated"):
            raise UserError("api_v1_port requires an isolated workspace and a port from 0 to 65535")
        if self.allowed_actors[0].strip().startswith("v1:") or (
                isinstance(self.dashboard_actor, str) and self.dashboard_actor.strip().startswith("v1:")):
            raise UserError("The default and dashboard actors must not be service clients")
        if (not isinstance(self.dashboard_actor, str)
                or (self.dashboard_actor and self.dashboard_actor not in self.allowed_actors)
                or self.dashboard_source not in ("manual", "github", "feishu")):
            raise UserError("dashboard_actor and dashboard_source must identify a trusted principal")
        if type(self.timeline_body_access) is not bool or type(self.timeline_export_access) is not bool:
            raise UserError("timeline access flags must be boolean")
        if self.github_identities is not None:
            if not isinstance(self.github_identities, dict) or any(
                not isinstance(user, str) or not isinstance(login, str)
                or not user.startswith("feishu:ou_") or user not in self.allowed_actors
                or login not in self.allowed_actors or not re.fullmatch(r"[A-Za-z0-9-]+", login)
                for user, login in self.github_identities.items()
            ):
                raise UserError("github_identities must map allowed Feishu actors to allowed GitHub logins")
        if type(self.workers) is not int or not 1 <= self.workers <= 8:
            raise UserError("workers must be between 1 and 8")
        if type(self.worker_cpus_per_slot) is not int or not 0 <= self.worker_cpus_per_slot <= 1024:
            raise UserError("worker_cpus_per_slot must be an integer between 0 and 1024")
        if type(self.worker_pool_reserve) is not int or not 0 <= self.worker_pool_reserve < self.postgres_pool_max_size:
            raise UserError("worker_pool_reserve must leave at least one PostgreSQL connection")
        if type(self.worker_repo_limit) is not int or not 0 <= self.worker_repo_limit <= 1024:
            raise UserError("worker_repo_limit must be an integer between 0 and 1024")
        if not isinstance(self.delivery_storage, dict):
            raise UserError("delivery_storage must map project IDs to policies")
        for project, policy in self.delivery_storage.items():
            if (not isinstance(project, str) or not re.fullmatch("[a-f0-9]{32}", project)
                    or not isinstance(policy, dict) or "quota_bytes" not in policy
                    or policy.keys() - {"quota_bytes", "retain_seconds", "keep_latest", "export_quota_bytes"}
                    or any(type(v) is not int for v in policy.values())
                    or not 1 <= policy["quota_bytes"] <= 2**60
                    or not 1 <= policy.get("export_quota_bytes", 1) <= 2**60
                    or not 0 <= policy.get("retain_seconds", 0) <= 315360000
                    or not 0 <= policy.get("keep_latest", 1) <= 1000000):
                raise UserError("invalid delivery storage policy")
        if self.delivery_storage and self.runtime_role != "all":
            from pathlib import Path
            if not isinstance(self.artifact_store_dir, str) or not Path(self.artifact_store_dir).is_absolute():
                raise UserError("independent services require one absolute shared artifact_store_dir for delivery_storage")
        if type(self.worker_worktree_gc) is not bool:
            raise UserError("worker_worktree_gc must be boolean")
        if type(self.worker_worktree_grace_seconds) is not int or not 0 <= self.worker_worktree_grace_seconds <= 2592000:
            raise UserError("worker_worktree_grace_seconds must be between 0 and 2592000")
        if type(self.auto_accept) is not bool:
            raise UserError("auto_accept must be boolean")
        if not isinstance(self.proactive_kinds, (list, tuple)) or any(k not in ("issue", "comment", "ci") for k in self.proactive_kinds):
            raise UserError("proactive_kinds must be a list of supported event kinds")
        object.__setattr__(self, "proactive_kinds", tuple(self.proactive_kinds))
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 10:
            raise UserError("max_attempts must be between 1 and 10")
        if isinstance(self.step_delay, bool) or not isinstance(self.step_delay, (int, float)) or not 0 <= self.step_delay <= 5:
            raise UserError("step_delay must be between 0 and 5 seconds")
        if self.task_timeout is not None and (
            type(self.task_timeout) not in (int, float) or not 1 <= self.task_timeout <= 3600
        ):
            raise UserError("task_timeout must be null or between 1 and 3600 seconds")
        if self.executor_mode not in ("simulation", "local_process", "agy_cli", "opensandbox", "direct_model"):
            raise UserError("executor_mode must be simulation, local_process, agy_cli, opensandbox, or direct_model")
        if not isinstance(self.executor_command, (list, tuple)) or any(not isinstance(x, str) or not x or len(x) > 2000 or "\x00" in x for x in self.executor_command) or len(self.executor_command) > 40:
            raise UserError("executor_command must be a list of at most 40 bounded non-empty strings")
        object.__setattr__(self, "executor_command", tuple(self.executor_command))
        if self.workspace_root and not isinstance(self.workspace_root, str):
            raise UserError("workspace_root must be a path string")
        if self.executor_mode == "local_process" and (not self.executor_command or not self.workspace_root.strip()):
            raise UserError("local_process requires executor_command and workspace_root; it remains opt-in")
        if self.executor_mode == "agy_cli" and not self.workspace_root.strip():
            raise UserError("agy_cli requires workspace_root; it remains opt-in")
        if self.executor_mode == "opensandbox" and (not self.executor_command or not self.workspace_root.strip()):
            raise UserError("opensandbox requires executor_command and workspace_root; it remains opt-in")
        if not isinstance(self.executor_endpoint, str) or (self.executor_endpoint and (
            not self.executor_endpoint.startswith(("http://", "https://")) or
            len(self.executor_endpoint) > 500 or "\x00" in self.executor_endpoint
        )):
            raise UserError("executor_endpoint must be empty or an HTTP(S) URL")
        if not isinstance(self.executor_api_key_env, str) or (self.executor_api_key_env and (
            not _ENV_NAME_RE.fullmatch(self.executor_api_key_env) or len(self.executor_api_key_env) > 128
            or not self.executor_endpoint
        )):
            raise UserError("executor_api_key_env requires a valid variable name and executor_endpoint")
        if type(self.executor_review_enabled) is not bool:
            raise UserError("executor_review_enabled must be boolean")
        if not isinstance(self.planner_model, str) or len(self.planner_model) > 120 or "\x00" in self.planner_model:
            raise UserError("planner_model must be a string of at most 120 characters")
        if self.planner_model.strip():
            missing = []
            if self.executor_mode != "direct_model":
                missing.append("executor_mode=direct_model")
            if not self.executor_review_enabled:
                missing.append("executor_review_enabled=true")
            if not self.context_management_enabled:
                missing.append("context_management_enabled=true")
            if self.evaluator_mode != "model_gateway":
                missing.append("evaluator_mode=model_gateway")
            if not isinstance(self.evaluator_endpoint, str) or not self.evaluator_endpoint.strip():
                missing.append("evaluator_endpoint")
            if not isinstance(self.evaluator_model, str) or not self.evaluator_model.strip():
                missing.append("evaluator_model")
            if missing:
                raise UserError("planner_model requires " + ", ".join(missing))
            # Keep the Pro planner out of every post-approval path, including
            # the worker executor and independent verifier.
            post_approval_model(self)
            executor_name = self.executor_model.strip()
            if (executor_name.casefold() == self.planner_model.strip().casefold()
                    or re.search(r"(^|[-_/])pro($|[-_/])", executor_name.casefold())):
                raise UserError("executor_model must be Flash after planner approval")
        if self.executor_mode == "direct_model" and self.executor_review_enabled and (self.evaluator_mode != "model_gateway"
                or not self.evaluator_endpoint.strip() or not self.evaluator_model.strip()):
            raise UserError("executor_review_enabled requires a configured model_gateway evaluator")
        if self.workspace_mode not in ("isolated", "legacy"):
            raise UserError("workspace_mode must be isolated or legacy")
        if not isinstance(self.managed_workspace_root, str) or "\x00" in self.managed_workspace_root:
            raise UserError("managed_workspace_root must be a valid path string")
        if not isinstance(self.registered_projects, (list, tuple)) or any(not isinstance(item, dict) for item in self.registered_projects):
            raise UserError("registered_projects must be a list of project mappings")
        object.__setattr__(self, "registered_projects", tuple(dict(item) for item in self.registered_projects))
        if not isinstance(self.channel_project_mappings, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in self.channel_project_mappings.items()
        ):
            raise UserError("channel_project_mappings must map channel/repository keys to project IDs")
        if self.executor_mode == "direct_model":
            if self.workspace_mode == "legacy" and not self.workspace_root.strip():
                raise UserError("direct_model in legacy mode requires workspace_root")
            if not self.executor_endpoint and self.evaluator_provider != "openai_compatible":
                raise UserError("direct_model supports evaluator_provider=openai_compatible only")
            if not self.executor_endpoint and not self.evaluator_endpoint.strip():
                raise UserError("direct_model requires evaluator_endpoint for the worker model API")
            if not (self.executor_model.strip() or self.evaluator_model.strip()):
                raise UserError("direct_model requires executor_model or evaluator_model")
        for key in ("evaluator_thinking", "executor_thinking"):
            if getattr(self, key) is not None and type(getattr(self, key)) is not bool:
                raise UserError(f"{key} must be boolean or null")
        for key in ("executor_task_tokens", "executor_repeat_limit", "executor_stall_limit"):
            if type(getattr(self, key)) is not int or getattr(self, key) < 0:
                raise UserError(f"{key} must be a nonnegative integer")
        for key in ("executor_task_usd", "executor_daily_usd", "executor_input_usd_per_million",
                    "executor_output_usd_per_million"):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise UserError(f"{key} must be a finite nonnegative number")
        if (self.executor_task_usd or self.executor_daily_usd) and not (
            self.executor_input_usd_per_million and self.executor_output_usd_per_million
        ):
            raise UserError("Worker USD budgets require positive input and output prices")
        if type(self.executor_max_steps) is not int or not 1 <= self.executor_max_steps <= 100:
            raise UserError("executor_max_steps must be between 1 and 100")
        if type(self.executor_step_repair_calls) is not int or not 0 <= self.executor_step_repair_calls <= 24:
            raise UserError("executor_step_repair_calls must be between 0 and 24")
        if type(self.executor_max_tokens) is not int or not 256 <= self.executor_max_tokens <= 32768:
            raise UserError("executor_max_tokens must be between 256 and 32768")
        if self.executor_llm_timeout is not None and (
            type(self.executor_llm_timeout) not in (int, float) or not 5 <= self.executor_llm_timeout <= 600
        ):
            raise UserError("executor_llm_timeout must be null or between 5 and 600 seconds")
        if not isinstance(self.executor_model, str) or len(self.executor_model) > 120 or "\x00" in self.executor_model:
            raise UserError("executor_model must be a string of at most 120 characters")
        if not isinstance(self.direct_model_sandbox_start, str) or self.direct_model_sandbox_start not in DIRECT_MODEL_SANDBOX_START_POLICIES:
            raise UserError("direct_model_sandbox_start must be eager, parallel, or lazy")
        if type(self.direct_model_sandbox_replace_enabled) is not bool:
            raise UserError("direct_model_sandbox_replace_enabled must be boolean")
        if type(self.direct_model_sandbox_max_replacements) is not int or not 1 <= self.direct_model_sandbox_max_replacements <= 3:
            raise UserError("direct_model_sandbox_max_replacements must be an integer between 1 and 3")
        if not isinstance(self.executor_effort, str) or self.executor_effort not in ("", "low", "medium", "high", "xhigh", "max"):
            raise UserError("executor_effort must be empty or one of low, medium, high, xhigh, max")
        if type(self.executor_sandbox) is not bool:
            raise UserError("executor_sandbox must be boolean")
        if (
            not isinstance(self.executor_env_passthrough, (list, tuple))
            or len(self.executor_env_passthrough) > 32
            or any(not isinstance(k, str) or not _ENV_NAME_RE.match(k) or len(k) > 128 for k in self.executor_env_passthrough)
        ):
            raise UserError("executor_env_passthrough must be a list of at most 32 valid environment variable names")
        object.__setattr__(self, "executor_env_passthrough", tuple(self.executor_env_passthrough))
        if type(self.executor_resume_session) is not bool:
            raise UserError("executor_resume_session must be boolean")
        if type(self.executor_stream_json) is not bool:
            raise UserError("executor_stream_json must be boolean")
        if isinstance(self.watchdog_interval, bool) or not isinstance(self.watchdog_interval, (int, float)) or not 0.5 <= self.watchdog_interval <= 60:
            raise UserError("watchdog_interval must be between 0.5 and 60 seconds")
        if isinstance(self.heartbeat_timeout, bool) or not isinstance(self.heartbeat_timeout, (int, float)) or not 2 <= self.heartbeat_timeout <= 3600:
            raise UserError("heartbeat_timeout must be between 2 and 3600 seconds")

        # Validate V0.3 Mandate options
        for role in ("router", "worker", "verifier"):
            key = role + "_permissions"
            grants = getattr(self, key)
            if grants is None and role != "verifier":
                continue
            allowed = (KNOWN_PERMISSIONS - {"simulation.execute"} if role == "worker"
                       else {"workspace.read", "checks.run"})
            if not isinstance(grants, (list, tuple)) or any(
                not isinstance(p, str) or p not in allowed for p in grants
            ):
                raise UserError(f"Invalid permissions for {role}")
            if "workspace.read" not in grants and (role != "router" or grants):
                raise UserError(f"{key} requires workspace.read")
            object.__setattr__(self, key, tuple(dict.fromkeys(grants)))
        if not isinstance(self.verifier_model, str) or len(self.verifier_model) > 120 or "\x00" in self.verifier_model:
            raise UserError("Invalid verifier_model")
        if type(self.verifier_max_revisions) is not int or not 0 <= self.verifier_max_revisions <= 5:
            raise UserError("verifier_max_revisions must be between 0 and 5")
        if not isinstance(self.mandate_permissions, (list, tuple)) or any(not isinstance(p, str) or p not in KNOWN_PERMISSIONS for p in self.mandate_permissions):
            raise UserError("mandate_permissions must be a list of known permission identifiers")
        object.__setattr__(self, "mandate_permissions", tuple(dict.fromkeys(self.mandate_permissions)))
        if self.mandate_permissions:
            if self.executor_mode == "simulation" and "simulation.execute" not in self.mandate_permissions:
                raise UserError("simulation mode mandate_permissions must include simulation.execute")
            if self.executor_mode != "simulation" and "workspace.read" not in self.mandate_permissions:
                raise UserError("real executor mandate_permissions must include workspace.read")
        if type(self.mandate_ttl_seconds) is not int or not 0 <= self.mandate_ttl_seconds <= 604800:
            raise UserError("mandate_ttl_seconds must be an integer between 0 and 604800")

        # Validate V0.3 Evaluator options
        if self.evaluator_mode not in ("rules", "model_gateway"):
            raise UserError("evaluator_mode must be rules or model_gateway")
        if self.evaluator_provider not in _KNOWN_EVALUATOR_PROVIDERS:
            raise UserError("evaluator_provider must be openai_compatible, anthropic, or gemini")
        if not isinstance(self.evaluator_model, str) or len(self.evaluator_model) > 120 or "\x00" in self.evaluator_model:
            raise UserError("evaluator_model must be a string of at most 120 characters")
        if not isinstance(self.evaluator_endpoint, str) or len(self.evaluator_endpoint) > 500 or "\x00" in self.evaluator_endpoint:
            raise UserError("evaluator_endpoint must be a URL string of at most 500 characters")
        if not isinstance(self.evaluator_api_key_env, str) or not _ENV_NAME_RE.match(self.evaluator_api_key_env) or len(self.evaluator_api_key_env) > 128:
            raise UserError("evaluator_api_key_env must be a valid environment variable name")
        if type(self.evaluator_timeout) not in (int, float) or not 1 <= self.evaluator_timeout <= 3600:
            raise UserError("evaluator_timeout must be between 1 and 3600 seconds")
        if type(self.evaluator_max_tokens) is not int or not 128 <= self.evaluator_max_tokens <= 8192:
            raise UserError("evaluator_max_tokens must be between 128 and 8192")
        if type(self.evaluator_json_mode) is not bool:
            raise UserError("evaluator_json_mode must be boolean")
        if type(self.evaluator_fallback_to_rules) is not bool:
            raise UserError("evaluator_fallback_to_rules must be boolean")

        # Validate V0.3 Continuous / Outbox / Watchdog options
        if type(self.max_followup_waves) is not int or not 0 <= self.max_followup_waves <= 5:
            raise UserError("max_followup_waves must be between 0 and 5")
        if not isinstance(self.outbound_channels, (list, tuple)) or any(not isinstance(c, str) or c not in _KNOWN_CHANNELS for c in self.outbound_channels):
            raise UserError("outbound_channels must be a list of known channel names")
        object.__setattr__(self, "outbound_channels", tuple(dict.fromkeys(self.outbound_channels)))
        if type(self.outbox_max_attempts) is not int or not 1 <= self.outbox_max_attempts <= 10:
            raise UserError("outbox_max_attempts must be between 1 and 10")
        if isinstance(self.outbox_retry_base_seconds, bool) or not isinstance(self.outbox_retry_base_seconds, (int, float)) or math.isnan(self.outbox_retry_base_seconds) or not 0.1 <= self.outbox_retry_base_seconds <= 3600:
            raise UserError("outbox_retry_base_seconds must be between 0.1 and 3600 seconds")
        if isinstance(self.outbound_request_timeout, bool) or not isinstance(self.outbound_request_timeout, (int, float)) or math.isnan(self.outbound_request_timeout) or not 1 <= self.outbound_request_timeout <= 60:
            raise UserError("outbound_request_timeout must be between 1 and 60 seconds")
        if type(self.github_polling_enabled) is not bool:
            raise UserError("github_polling_enabled must be boolean")
        if isinstance(self.github_poll_interval, bool) or not isinstance(self.github_poll_interval, (int, float)) or math.isnan(self.github_poll_interval) or not 2 <= self.github_poll_interval <= 3600:
            raise UserError("github_poll_interval must be between 2 and 3600 seconds")
        if not isinstance(self.github_api_base, str) or not self.github_api_base.startswith(("http://", "https://")) or len(self.github_api_base) > 300:
            raise UserError("github_api_base must be an http(s) URL of at most 300 characters")
        if not isinstance(self.github_token_env, str) or not _ENV_NAME_RE.match(self.github_token_env) or len(self.github_token_env) > 128:
            raise UserError("github_token_env must be a valid environment variable name")
        if not isinstance(self.github_poll_events, (list, tuple)) or any(not isinstance(e, str) or e not in _KNOWN_GITHUB_POLL_EVENTS for e in self.github_poll_events):
            raise UserError("github_poll_events must be a list of issues, comments, ci, or pulls")
        object.__setattr__(self, "github_poll_events", tuple(dict.fromkeys(self.github_poll_events)))
        if isinstance(self.github_request_timeout, bool) or not isinstance(self.github_request_timeout, (int, float)) or math.isnan(self.github_request_timeout) or not 1 <= self.github_request_timeout <= 60:
            raise UserError("github_request_timeout must be between 1 and 60 seconds")
        if isinstance(self.progress_timeout, bool) or not isinstance(self.progress_timeout, (int, float)) or math.isnan(self.progress_timeout) or not (self.progress_timeout == 0 or 1 <= self.progress_timeout <= 3600):
            raise UserError("progress_timeout must be 0 (disabled) or between 1 and 3600 seconds")
        if type(self.loop_repeat_threshold) is not int or not 3 <= self.loop_repeat_threshold <= 100:
            raise UserError("loop_repeat_threshold must be between 3 and 100")
        if type(self.repeated_failure_threshold) is not int or not 2 <= self.repeated_failure_threshold <= 10:
            raise UserError("repeated_failure_threshold must be between 2 and 10")
        if type(self.watchdog_max_nudges) is not int or not 0 <= self.watchdog_max_nudges <= 5:
            raise UserError("watchdog_max_nudges must be between 0 and 5")
        if isinstance(self.watchdog_nudge_cooldown, bool) or not isinstance(self.watchdog_nudge_cooldown, (int, float)) or math.isnan(self.watchdog_nudge_cooldown) or not 0.5 <= self.watchdog_nudge_cooldown <= 600.0:
            raise UserError("watchdog_nudge_cooldown must be between 0.5 and 600.0 seconds")
        if type(self.watchdog_semantic_enabled) is not bool:
            raise UserError("watchdog_semantic_enabled must be boolean")
        if isinstance(self.watchdog_semantic_interval, bool) or not isinstance(self.watchdog_semantic_interval, (int, float)) or math.isnan(self.watchdog_semantic_interval) or not 1.0 <= self.watchdog_semantic_interval <= 600.0:
            raise UserError("watchdog_semantic_interval must be between 1.0 and 600.0 seconds")
        if isinstance(self.recovery_retry_base_seconds, bool) or not isinstance(self.recovery_retry_base_seconds, (int, float)) or math.isnan(self.recovery_retry_base_seconds) or not 0.1 <= self.recovery_retry_base_seconds <= 3600:
            raise UserError("recovery_retry_base_seconds must be between 0.1 and 3600 seconds")
        if isinstance(self.recovery_retry_max_seconds, bool) or not isinstance(self.recovery_retry_max_seconds, (int, float)) or math.isnan(self.recovery_retry_max_seconds) or not 1.0 <= self.recovery_retry_max_seconds <= 86400:
            raise UserError("recovery_retry_max_seconds must be between 1 and 86400 seconds")
        if self.recovery_retry_max_seconds < self.recovery_retry_base_seconds:
            raise UserError("recovery_retry_max_seconds must be >= recovery_retry_base_seconds")
        if isinstance(self.dependency_probe_timeout_seconds, bool) or not isinstance(self.dependency_probe_timeout_seconds, (int, float)) or math.isnan(self.dependency_probe_timeout_seconds) or not 0.5 <= self.dependency_probe_timeout_seconds <= 30.0:
            raise UserError("dependency_probe_timeout_seconds must be between 0.5 and 30 seconds")
        if isinstance(self.dependency_probe_cache_seconds, bool) or not isinstance(self.dependency_probe_cache_seconds, (int, float)) or math.isnan(self.dependency_probe_cache_seconds) or not 0.0 <= self.dependency_probe_cache_seconds <= 60.0:
            raise UserError("dependency_probe_cache_seconds must be between 0 and 60 seconds")
        if type(self.chain_recall_enabled) is not bool:
            raise UserError("chain_recall_enabled must be a boolean")
        for name, low, high in (("chain_recall_token_budget", 0, 4000), ("chain_recall_max_depth", 0, 6), ("chain_recall_max_nodes", 0, 40)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise UserError(f"{name} must be an integer between {low} and {high}")
        if type(self.batching_enabled) is not bool:
            raise UserError("batching_enabled must be a boolean")
        if isinstance(self.batching_wait_ms, bool) or not isinstance(self.batching_wait_ms, (int, float)) or math.isnan(self.batching_wait_ms) or not 0.0 <= self.batching_wait_ms <= 1000.0:
            raise UserError("batching_wait_ms must be between 0 and 1000 milliseconds")
        if type(self.batching_max_batch) is not int or not 1 <= self.batching_max_batch <= 16:
            raise UserError("batching_max_batch must be between 1 and 16")
        if type(self.batching_max_context_tokens) is not int or not 1000 <= self.batching_max_context_tokens <= 64000:
            raise UserError("batching_max_context_tokens must be between 1000 and 64000")
        if type(self.memory_enabled) is not bool:
            raise UserError("memory_enabled must be boolean")
        if type(self.memory_max_items) is not int or not 0 <= self.memory_max_items <= 20:
            raise UserError("memory_max_items must be between 0 and 20")
        if type(self.memory_markdown_max_chars) is not int or not 200 <= self.memory_markdown_max_chars <= 20000:
            raise UserError("memory_markdown_max_chars must be between 200 and 20000")
        if type(self.memory_thread_summary_threshold) is not int or not 4 <= self.memory_thread_summary_threshold <= 100:
            raise UserError("memory_thread_summary_threshold must be between 4 and 100")
        if type(self.memory_background_enabled) is not bool:
            raise UserError("memory_background_enabled must be boolean")
        if self.memory_background_mode not in ("shadow", "active"):
            raise UserError("memory_background_mode must be shadow or active")
        if self.memory_background_source not in ("journal", "context"):
            raise UserError("memory_background_source must be journal or context")
        if (not isinstance(self.memory_background_project_id, str)
                or self.memory_background_project_id.strip() != self.memory_background_project_id
                or len(self.memory_background_project_id) > 128 or "\x00" in self.memory_background_project_id):
            raise UserError("invalid memory_background_project_id")
        if self.memory_background_project_id and self.memory_background_source != "journal":
            raise UserError("a project-limited memory worker requires the journal source")
        if isinstance(self.memory_background_interval_seconds, bool) or not isinstance(self.memory_background_interval_seconds, (int, float)) or not math.isfinite(self.memory_background_interval_seconds) or not 0.5 <= self.memory_background_interval_seconds <= 3600:
            raise UserError("memory_background_interval_seconds must be between 0.5 and 3600")
        if type(self.memory_background_max_workers) is not int or not 1 <= self.memory_background_max_workers <= 2:
            raise UserError("memory_background_max_workers must be between 1 and 2")
        if type(self.memory_background_max_tasks_per_tick) is not int or not 1 <= self.memory_background_max_tasks_per_tick <= 100:
            raise UserError("memory_background_max_tasks_per_tick must be between 1 and 100")
        if not isinstance(self.memory_background_owner_id, str) or len(self.memory_background_owner_id) > 200:
            raise UserError("memory_background_owner_id must be a string of at most 200 characters")
        if self.memory_background_enabled and self.memory_background_mode == "active" and not self.memory_background_owner_id.strip():
            raise UserError("active memory background requires memory_background_owner_id")
        if type(self.memory_auto_publish_enabled) is not bool:
            raise UserError("memory_auto_publish_enabled must be boolean")
        if type(self.memory_auto_publish_max_items) is not int or not 1 <= self.memory_auto_publish_max_items <= 10:
            raise UserError("memory_auto_publish_max_items must be between 1 and 10")
        if not isinstance(self.memory_auto_publish_scopes, (list, tuple)) or any(
            str(scope) not in {"task", "project", "resident", "preference"}
            for scope in self.memory_auto_publish_scopes
        ):
            raise UserError("memory_auto_publish_scopes contains an unknown scope")
        object.__setattr__(self, "memory_auto_publish_scopes", tuple(dict.fromkeys(self.memory_auto_publish_scopes)))
        if type(self.router_context_token_budget) is not int or not 512 <= self.router_context_token_budget <= 64000:
            raise UserError("router_context_token_budget must be between 512 and 64000")
        if type(self.worker_context_token_budget) is not int or not 1024 <= self.worker_context_token_budget <= 128000:
            raise UserError("worker_context_token_budget must be between 1024 and 128000")
        if type(self.context_spill_threshold_chars) is not int or not 400 <= self.context_spill_threshold_chars <= 50000:
            raise UserError("context_spill_threshold_chars must be between 400 and 50000")
        if type(self.semantic_thread_summary_enabled) is not bool:
            raise UserError("semantic_thread_summary_enabled must be boolean")
        if type(self.context_management_enabled) is not bool:
            raise UserError("context_management_enabled must be boolean")
        for name, low, high in (
            ("context_target_tokens", 0, 2**31 - 1),
            ("context_soft_limit_tokens", 512, 128000),
            ("context_reserve_tokens", 256, 32768),
            ("context_recent_turns", 1, 20),
            ("context_index_max_tokens", 128, 16000),
            ("context_tool_preview_chars", 200, 50000),
            ("context_max_pinned_tokens", 512, 32000),
            ("context_provider_window_tokens", 0, 2**31 - 1),
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise UserError(f"{name} must be an integer between {low} and {high}")
        if 0 < self.context_target_tokens < 1024:
            raise UserError("context_target_tokens must be zero or at least 1024")
        for name in ("context_compact_tool_schemas", "context_compact_state"):
            if type(getattr(self, name)) is not bool:
                raise UserError(f"{name} must be boolean")
        lease = self.context_lease_seconds
        if type(lease) not in (int, float) or isinstance(lease, bool) or not math.isfinite(lease) \
                or not 0 < lease <= 86400:
            raise UserError("context_lease_seconds must be a number in (0, 86400]")
        for name in ("context_session_log_enabled", "context_shadow_rebuild_enabled",
                     "context_restore_enabled", "context_takeover_enabled", "cross_node_enabled"):
            if type(getattr(self, name)) is not bool:
                raise UserError(f"{name} must be boolean")
        if self.context_restore_enabled and not (
                self.context_management_enabled and self.context_session_log_enabled):
            raise UserError(
                "context_restore_enabled requires context_management_enabled and "
                "context_session_log_enabled")
        retention = self.context_session_retention_seconds
        if type(retention) not in (int, float) or isinstance(retention, bool) or not math.isfinite(retention) \
                or not 0 < retention <= 30 * 86400:
            raise UserError("context_session_retention_seconds must be a number in (0, 2592000]")
        if not isinstance(self.shared_state_dir, str):
            raise UserError("shared_state_dir must be a string")
        if not isinstance(self.shared_storage_id, str) or (
                self.shared_storage_id and not re.fullmatch("[0-9a-f]{32}", self.shared_storage_id)):
            raise UserError("shared_storage_id must be a lowercase storage ID")
        required_checks = self.context_required_checks
        if isinstance(required_checks, str) or not isinstance(required_checks, (tuple, list)):
            raise UserError("context_required_checks must be a list of check profile IDs")
        for item in required_checks:
            if not isinstance(item, str) or not item.strip() or len(item) > 80:
                raise UserError("context_required_checks entries must be non-empty strings of at most 80 characters")
        if self.runtime_role not in ROLES:
            raise UserError("runtime_role must be one of " + ", ".join(ROLES))
        if self.runtime_role == "api" and self.workspace_mode != "isolated":
            raise UserError("standalone API requires an isolated workspace")
        if self.runtime_role == "coordinator" and self.feishu_enabled:
            raise UserError("Feishu requires the loopback dashboard. Use control-plane or all.")
        if not isinstance(self.artifact_store_dir, str) or len(self.artifact_store_dir) > 500 or "\x00" in self.artifact_store_dir:
            raise UserError("artifact_store_dir must be a path string of at most 500 characters")
        if isinstance(self.cross_process_event_poll_interval, bool) or not isinstance(self.cross_process_event_poll_interval, (int, float)) or math.isnan(self.cross_process_event_poll_interval) or not 0.05 <= self.cross_process_event_poll_interval <= 30.0:
            raise UserError("cross_process_event_poll_interval must be between 0.05 and 30.0 seconds")
        if not isinstance(self.opensandbox_domain, str) or not self.opensandbox_domain.startswith(("http://", "https://")) or len(self.opensandbox_domain) > 300:
            raise UserError("opensandbox_domain must be an http(s) URL of at most 300 characters")
        if not isinstance(self.opensandbox_api_key_env, str) or not _ENV_NAME_RE.match(self.opensandbox_api_key_env) or len(self.opensandbox_api_key_env) > 128:
            raise UserError("opensandbox_api_key_env must be a valid environment variable name")
        if not isinstance(self.opensandbox_image, str) or not self.opensandbox_image.strip() or len(self.opensandbox_image) > 200:
            raise UserError("opensandbox_image must be a non-empty image string of at most 200 characters")
        if self.opensandbox_network_policy not in _KNOWN_SANDBOX_NETWORK_POLICIES:
            raise UserError("opensandbox_network_policy must be deny_all, allow_llm_only, or unrestricted")
        if type(self.verifier_prewarm) is not bool:
            raise UserError("verifier_prewarm must be a boolean")
        if self.opensandbox_timeout_seconds is not None and (
            type(self.opensandbox_timeout_seconds) is not int or not 10 <= self.opensandbox_timeout_seconds <= 3600
        ):
            raise UserError("opensandbox_timeout_seconds must be null or between 10 and 3600")
