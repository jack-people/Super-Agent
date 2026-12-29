"""HTTP operations shared by FastAPI and the rollback adapter."""
import re

from ..application.timeline import Viewer, check_task
from ..runtime.workspace_snapshot import safe_relative_posix_path
from ..domain.errors import UserError
from ..adapters.github import github_event
from .queries import scope_actor


def project(app, data, query, *, local=False):
    actor = scope_actor(app, query)
    if actor is None:
        raise UserError("a trusted actor is required to create a project")
    if getattr(app.engine.config, "workspace_mode", "isolated") != "isolated":
        raise UserError("project creation is disabled in legacy mode")
    fallback = app.engine.config.repository if local else ""
    repository = str(data.get("repository") or fallback or "").strip()[:200]
    display_name = str(data.get("display_name") or "").strip()
    root_ref = str(data.get("root_ref") or "").strip()
    if local and len(root_ref) > 4096:
        raise UserError("目录路径过长")
    if not repository or "://" in repository or ".." in repository:
        raise UserError("repository must be a controlled logical name")
    if local:
        created = app.projects.register_local_project(repository=repository, owner=actor, source="manual",
                                                      display_name=display_name, root_ref=root_ref)
    else:
        created = app.projects.create_managed_project(
            repository=repository, owner=actor, source="manual", display_name=display_name or repository,
            request_id=str(data.get("request_id") or "").strip()[:120])
    fields = ["id", "repository", "display_name", "status", "binding_version"]
    if local:
        fields.append("kind")
    return {key: created.get(key) for key in fields}


def delete_project(app, data):
    config = app.engine.config
    viewer = Viewer.from_config(config)
    if config.workspace_mode != "isolated" or viewer.channel != "manual" or not viewer.actor:
        raise UserError("请先绑定手动渠道的控制台所有者。")
    if (data.keys() != {"id", "binding_version"} or not isinstance(data["id"], str)
            or not 0 < len(data["id"]) <= 200 or type(data["binding_version"]) is not int):
        raise UserError("请指定项目和绑定版本。")
    return app.projects.archive_project(data["id"], viewer.actor, viewer.repository, data["binding_version"])


def submit(app, data, headers):
    if data.get("source") != "manual":
        raise UserError("manual endpoint only accepts source=manual; GitHub requires signed webhook")
    if headers.get("X-Super-Agent-Async", "").strip().lower() in ("1", "true", "yes"):
        return 202, app.inbox.submit(data)
    return app.inbox.submit_sync(data)


def github(app, data, headers):
    delivery = headers.get("X-GitHub-Delivery", "")
    if not re.fullmatch(r"[!-~]{1,200}", delivery):
        raise UserError("valid X-GitHub-Delivery required")
    kind = headers.get("X-GitHub-Event", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,100}", kind):
        raise UserError("valid X-GitHub-Event required")
    # Validate only fields consumed by the normalizer. GitHub adds unrelated keys freely.
    for key, names in (
        ("repository", ("full_name",)), ("sender", ("login", "type")),
        ("issue", ("title", "body")), ("pull_request", ("title", "body")),
        ("comment", ("body",)), ("review", ("state", "body")),
        ("check_run", ("name", "conclusion", "head_sha")),
        ("workflow_run", ("name", "conclusion", "head_sha", "head_branch", "html_url")),
    ):
        obj = data.get(key)
        if obj is not None and (not isinstance(obj, dict)
                                or any(obj.get(k) is not None and not isinstance(obj[k], str) for k in names)):
            raise UserError("invalid GitHub event fields")
    normalized = github_event(data, delivery, kind)
    return (app.engine.receive(normalized) if normalized else
            {"decision": "ignored", "reason": "unsupported action, event or bot sender"})


def poll(app):
    result = app.github_poller.poll_once()
    # Remote exception strings may include addresses, credentials or payloads.
    return {**result, "errors": ["GitHub poll failed" for _ in result["errors"]]}


def feishu(app, data):
    from ..adapters.feishu import FEISHU_THREAD_RE
    cfg = app.engine.config
    if not cfg.feishu_enabled:
        return 404, {"error": "Feishu input disabled"}
    if data.get("source") != "feishu":
        raise UserError("Feishu endpoint only accepts source=feishu")
    target = FEISHU_THREAD_RE.fullmatch(str(data.get("thread_key") or ""))
    if target is None or target.group(1) not in cfg.feishu_allowed_chats:
        raise UserError("Feishu chat is outside the authorized scope")
    return 200, app.engine.receive(data)


def evaluate(app, data):
    from ..domain.events import validate_event
    cfg = app.engine.config
    sample = validate_event({
        "source": data.get("source", "manual"),
        "external_id": data.get("external_id", "dry-run-probe"),
        "repository": data.get("repository", cfg.repository),
        "actor": data.get("actor", cfg.allowed_actors[0]),
        "kind": data.get("kind", "issue"),
        "text": data.get("text", "Dry-run router evaluation probe"),
        "addressed": data.get("addressed", True),
    })
    ev_dec = app.engine.router.evaluator.evaluate(sample, cfg, thread_context=None)
    return {
        "dry_run": True,
        "decision": ev_dec.decision,
        "reason": ev_dec.reason,
        "model": getattr(ev_dec, "model", ""),
        "confidence": getattr(ev_dec, "confidence", 1.0),
        "requested_permissions": list(getattr(ev_dec, "requested_permissions", ())),
        "clarification_prompt": getattr(ev_dec, "clarification_prompt", ""),
        "final_answer": getattr(ev_dec, "final_answer", ""),
        "structured_plan": getattr(ev_dec, "structured_plan", ""),
    }


def notify(app):
    processed = app.outbox.dispatch_once()
    return {
        "ok": True,
        "processed_outbox": processed,
        "delivered_count": len(app.store.notifications(status="delivered")),
        "pending_count": len(app.store.notifications(status="pending")),
        "dead_letter_count": len(app.store.notifications(status="dead_letter")),
    }


def remember(app, data):
    fields = {key: data.get(key) for key in ("repository", "project_id", "owner_id", "subject_id")}
    fields.update(kind=data.get("kind", "lesson"), tags=data.get("tags", ""), scope=data.get("scope", "project"),
                  memory_key=data.get("memory_key", ""), source_event_seq=data.get("source_event_seq", 0),
                  evidence_refs=data.get("evidence_refs") or [])
    if data.get("decision"):
        return 200, app.memory.commit_decision(
            **fields, title=data.get("title", ""), content=data.get("content", ""), action=data["decision"],
            expected_interaction_id=data.get("expected_interaction_id"))
    return 201, app.memory.propose(
        **fields, title=data.get("title"), content=data.get("content"), source_ticket_id=data.get("source_ticket_id"),
        source_thread_id=data.get("source_thread_id"), approve=bool(data.get("approve", False)))


def start_job(app, thread_id, data):
    raw_cmd = data.get("command") or ()
    if not isinstance(raw_cmd, (list, tuple)):
        raise UserError("command must be a list of strings")
    with app.engine.execution_operation():
        return app.jobs.start_job(
            thread_id,
            label=data.get("label") or "",
            command=raw_cmd,
            cwd=data.get("cwd"),
            timeout=data.get("timeout", 60.0),
            simulated_steps=data.get("simulated_steps"),
            notify_thread=bool(data.get("notify_thread", True)),
            task_id=data.get("task_id"),
        )


def experiment(app, data):
    experiment_id = app.rsi.propose(
        data.get("name"), data.get("hypothesis"),
        data.get("baseline_version", "v0.1"), data.get("variant", {}),
    )
    return {"id": experiment_id, "status": "proposed", "automatic_rollout": False}


def skills(app):
    from ..skill_library import catalog
    from ..agent_flows import remote_tools
    remote = remote_tools(app.engine.config)
    return dict(catalog(app.budget_dir), mcp=[dict(id=k, label=p["label"], available=p["available"])
                                              for k, p in remote.items()])


def flows(app):
    from ..agent_flows import catalog
    return dict(catalog(app.budget_dir), supported=not app.engine.config.cross_node_enabled)


def settings(app, name, data):
    from ..model_management import manage, save_settings
    if name == "skills":
        from ..skill_library import manage as manage_skill
        return manage_skill(app.budget_dir, data)
    if name == "agent-test":
        from ..runtime.agent_test import run
        with app.engine.execution_operation():
            return run(app, data)
    if name == "agent-flows":
        from ..agent_flows import check, save
        if isinstance(data, dict) and data.get("action") == "check":
            from ..model_management import ModelSession
            if set(data) != {"action", "revision", "flow"}:
                raise UserError("请提供要检查的工作流和设置版本。")
            ctx = ModelSession(app.budget_dir, app.engine.config, ledger=app.ledger)
            return check(ctx, data["flow"], data["revision"])
        return save(app.budget_dir, app.engine.config, data)
    if name == "model-library":
        if set(data) - {"revision"} != {"action", "profile"}:
            raise UserError("请提供操作类型和模型信息。")
        return manage(app.budget_dir, app.engine.config, data["action"], data["profile"],
                      revision=data.get("revision"))
    if name == "models":
        if set(data) not in ({"roles"}, {"roles", "revision"}, {"groups", "revision"}):
            raise UserError("请提供各环节选择或带版本的角色设置。")
        return save_settings(app.budget_dir, app.engine.config, **data)
    if name == "tokens":
        if set(data) != {"executor_task_tokens"}:
            raise UserError("请仅提供单任务 Token 上限。")
        return {"executor_task_tokens": app.set_task_token_limit(data["executor_task_tokens"])}
    if name == "executor-mode":
        if set(data) != {"mode"}:
            raise UserError("请仅提供执行模式。")
        return {"mode": app.set_executor_mode(data.get("mode"))}
    raise KeyError(name)


def delivery(app, task_id, data):
    action = data.get("action")
    fields = {
        "recheck": {"previous"},
        "file": {"path"}, "diff": {"path"}, "run": {"path"}, "console": {"path", "stdin"},
        "request": {"session", "method", "path", "body"}, "stop": {"session"},
        "list": set(), "accept": set(), "tests": set(), "zip": set(), "export": set(), "folder": set(), "restore": set(),
    }
    digest = data.get("digest")
    if action == "recheck" and (not isinstance(data.get("previous"), str)
                                or not re.fullmatch(r"(?:[0-9a-f]{32})?", data["previous"])):
        raise UserError("缺少复验记录版本，请刷新后重试。")
    if (not isinstance(action, str) or action not in fields or set(data) - fields[action] - {"action", "digest"}
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise UserError("交付操作或快照标识无效。")
    if action in ("file", "diff", "run", "console"):
        path = data.get("path")
        if (not safe_relative_posix_path(path) or len(path) > 4096 or ":" in path or "\\" in path
                or any(not part or part.startswith(".") for part in path.split("/"))):
            raise UserError("请选择交付清单中的文件。")
    if action in ("request", "stop"):
        session = data.get("session")
        if not isinstance(session, str) or not re.fullmatch("[0-9a-f]{48}", session):
            raise UserError("预览会话标识无效。")
    check_task(app, task_id)
    with app.engine.execution_operation():
        return app.delivery.handle(task_id, data)
