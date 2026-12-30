"""Shared dashboard queries, including scope checks used by both HTTP transports."""
from ..domain.errors import UserError
from ..application.progress import report
from ..infrastructure.traffic import bind_project


def scope_actor(app, query: dict) -> str | None:
    """Stage E: an actor string alone never proves identity. Only accept
    a query actor that belongs to the configured trusted actor set."""
    actor = (query.get("actor") or [""])[0].strip()
    allowed = [a for a in getattr(app.engine.config, "allowed_actors", ()) if not a.startswith("v1:")]
    if actor.startswith("v1:"):
        return None
    if actor and actor in allowed:
        return actor
    if len(allowed) == 1:
        return allowed[0]
    return None


def list_projects(app, query: dict) -> list[dict]:
    from ..application.timeline import Viewer
    viewer = Viewer.from_config(app.engine.config)
    actor = scope_actor(app, query)
    if actor is None:
        return []
    source = (query.get("source") or [None])[0]
    repository = (query.get("repository") or [None])[0]
    try:
        projects = app.projects.list_projects(
            actor, source=source, repository=repository
        )
    except Exception:
        return []
    fields = ("id", "repository", "owner", "kind", "display_name",
              "binding_version", "status", "created_at", "updated_at")
    return [dict({key: row[key] for key in fields if key in row},
                 can_delete=source == viewer.channel == "manual" and row["owner"] == actor == viewer.actor
                 and row["repository"] == viewer.repository and row["status"] in ("active", "blocked")
                 and row["access_role"] == "owner") for row in projects]


def recovery_candidates(app, query: dict) -> list[dict]:
    """Read-only, scope-filtered recoverable tasks. At most 5 safe fields."""
    actor = scope_actor(app, query)
    if actor is None:
        return []
    project_id = (query.get("project_id") or [None])[0]
    source = (query.get("source") or [None])[0]
    repository = (query.get("repository") or [None])[0]
    if project_id:
        row = app.projects.get_project(project_id, actor, source=source)
        if row is None:
            return []
    sql = (
        "SELECT t.id AS task_id, t.title, t.status, t.updated_at, t.project_id "
        "FROM tasks t WHERE t.actor=? AND t.status IN "
        "('paused','pausing','blocked','failed','ready_for_review','accepted','queued','running') "
    )
    params: list = [actor]
    if project_id:
        sql += " AND t.project_id=?"
        params.append(project_id)
    if repository:
        sql += " AND t.repository=?"
        params.append(repository)
    sql += " ORDER BY t.updated_at DESC LIMIT 5"
    try:
        with app.store.tx(write=False) as db:
            rows = db.execute(sql, tuple(params)).fetchall()
    except Exception:
        return []
    return [
        {
            "choice_id": "",
            "title": str(r["title"] or "")[:80],
            "stage": r["status"],
            "task_id": r["task_id"],
            "project_id": r["project_id"],
        }
        for r in rows
    ]


def lookup_choice(app, choice_id: str, query: dict) -> dict | None:
    actor = scope_actor(app, query)
    if actor is None or not choice_id or len(choice_id) > 128:
        return None
    from ..application.recovery import lookup_recovery_choice
    project_id = (query.get("project_id") or [None])[0]
    with app.store.tx(write=False) as db:
        row, err = lookup_recovery_choice(
            db, choice_id, principal=actor,
            source=(query.get("source") or ["manual"])[0],
            event_id="lookup:" + choice_id, current_project_id=project_id,
        )
    if err or row is None:
        return {"outcome": "denied", "reason_code": err or "choice_not_found"}
    return {
        "outcome": "resolved",
        "project_id": row.get("project_id"),
        "target_kind": row.get("target_kind"),
        "target_id": row.get("target_id"),
        "choice_id": choice_id,
    }


def metrics(app, params):
    if params.get("scope") == ["runtime"]:
        return {"runtime": app.monitor.snapshot()}
    if params.get("scope") == ["database"]:
        # Diagnostic path must work even if every database connection is busy.
        return {"database": app.store.database_metrics()}
    scheduler = getattr(app, "memory_scheduler", None)
    ledger = getattr(app, "ledger", None)
    budget = {"backend": "sqlite"}
    if getattr(ledger, "postgres", False):
        try:
            budget = ledger.metrics()
        except Exception:
            budget = {"backend": "postgresql", "unavailable": True}
    return {**app.rsi.snapshot(), "budget": budget, "memory": app.memory.recall_metrics(),
            "runtime": app.monitor.snapshot(),
            "memory_background": scheduler.status() if scheduler else {"enabled": False, "running": False}}


def status(app, authenticated, webhook_enabled):
    from ..application.timeline import Viewer
    config = app.engine.config
    poller = app.github_poller.status()
    if poller.get("last_error"):
        poller = {**poller, "last_error": "GitHub poll failed"}
    memory_scheduler = getattr(app, "memory_scheduler", None)
    return {
        "mode": config.executor_mode, "runtime_role": getattr(config, "runtime_role", "all"), "database_backend": app.store.backend, "repository": config.repository,
        "executor_modes": list(app.executor_modes),
        "executor_task_tokens": app.get_task_token_limit(),
        "budget_requires_approval": app.budget_requires_approval,
        "model_management": True,
        "dashboard_actor": Viewer.from_config(config).actor if authenticated else "",
        "allowed_actors": [a for a in config.allowed_actors if not a.startswith("v1:")], "workers": config.workers,
        "auto_accept": config.auto_accept, "max_attempts": config.max_attempts,
        "evaluator_mode": config.evaluator_mode, "evaluator_provider": config.evaluator_provider,
        "evaluator_model": config.evaluator_model, "outbound_channels": list(config.outbound_channels),
        "batching": app.engine.batching_status(),
        "github_webhook_enabled": webhook_enabled,
        "github_polling_enabled": bool(config.github_polling_enabled),
        "feishu_enabled": config.feishu_enabled,
        "github_poller": poller,
        "worker_nodes": app.store.list_worker_nodes(),
        "workspace_mode": getattr(config, "workspace_mode", "isolated"),
        "project_selection_enabled": getattr(config, "workspace_mode", "isolated") == "isolated",
        "memory": app.memory.recall_metrics(),
        "memory_background": (memory_scheduler.status() if memory_scheduler else {"enabled": False, "running": False}),
        "authenticated": authenticated,
    }


def sidebar(app, authenticated):
    tasks = app.with_token_usage(app.store.tasks(sidebar=True))
    threads = app.store.threads(sidebar=True)
    if not authenticated:
        for thread in threads:
            thread.pop("project_id", None)
    return {"tasks": tasks, "threads": threads}


def traces(app):
    traces = app.engine.router.traces.snapshot()
    for trace in traces:
        # Receipt delivery is asynchronous and not measured here.
        trace.pop("receipt_ms", None)
    return {"traces": traces[::-1]}


def task_detail(app, task_id):
    with app.store.tx(write=False) as db:
        bundle = app.store.task(task_id)
        bind_project(bundle["task"].get("project_id"))
        bundle["progress"] = report(db, task_id)
    app.with_token_usage([bundle["task"]])
    return bundle


def receipt(app, query, receipt_id=None):
    actors = query.get("actor", [])
    actor = scope_actor(app, query)
    if not actor or (actors and actors != [actor]):
        return None
    scope = {
        "actor": actor,
        "project_id": (query.get("project_id") or [None])[0],
        "thread_key": (query.get("thread_key") or [None])[0],
    }
    if receipt_id is not None:
        return app.inbox.get(receipt_id, **scope)
    source = (query.get("source") or [""])[0]
    external_id = (query.get("external_id") or [""])[0]
    if not source or not external_id:
        raise UserError("source and external_id are required")
    return app.inbox.find(source, external_id, **scope)
