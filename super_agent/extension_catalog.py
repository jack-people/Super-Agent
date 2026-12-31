"""Read-only, allowlisted dashboard projections shared by both HTTP adapters."""
from importlib.util import find_spec
import os
from pathlib import Path

from . import agent_flows, hook_library, plugin_library, skill_library
from .application.timeline import Viewer
from .domain.errors import UserError
from .web_api import queries


def _projects(app):
    viewer = Viewer.from_config(app.engine.config)
    if not viewer.actor or app.engine.config.cross_node_enabled:
        return {}
    rows = queries.list_projects(app, {"actor": [viewer.actor], "source": [viewer.channel],
                                       "repository": [viewer.repository]})
    allowed = {r["id"]: r["display_name"] or r["id"] for r in rows
               if r["owner"] == viewer.actor and r["status"] == "active"}
    if len(app.engine.config.allowed_actors) == 1:
        allowed[""] = "未绑定项目的任务"
    return allowed


def _pending(app):
    if not getattr(app, "advanced", None):
        return set()
    try:
        return {r["key"] for r in app.advanced.edit(app, None)["fields"] if r["differs"]}
    except (OSError, ValueError, UserError):
        return set()


def _app_rows(app, github, local):
    cfg = app.engine.config
    pending = _pending(app) if local else set()
    channels = set(cfg.outbound_channels)
    bot = all(os.environ.get(k, "").strip() for k in ("SUPER_AGENT_FEISHU_APP_ID", "SUPER_AGENT_FEISHU_APP_SECRET"))
    token = bool(os.environ.get(cfg.github_token_env, "").strip())
    last, failed = {}, {}
    if local and len(cfg.allowed_actors) == 1:
        with app.store.tx(write=False) as db:
            for row in db.execute("SELECT channel,MAX(delivered_at) AS stamp,"
                                  "MAX(CASE WHEN status='dead_letter' THEN created_at END) AS failed "
                                  "FROM outbound_deliveries WHERE status IN ('delivered','dead_letter') GROUP BY channel"):
                last[row["channel"]] = row["stamp"]
                failed[row["channel"]] = row["failed"]

    def feature(name, enabled, ready, key, channel="", hint=""):
        state = "未开启" if not enabled else "缺少依赖或凭据" if not ready else "已配置，未验证"
        if enabled and ready and last.get(channel):
            state = "最近投递 " + last[channel]
        if enabled and failed.get(channel) and failed[channel] > (last.get(channel) or ""):
            state += " · 最近投递异常，请查看运行概览"
        if key in pending:
            state += " · 待重启"
        return dict(name=name, status=state, hint=hint, key=key)

    return [
        dict(id="feishu", name="飞书", description="接收任务、回复话题、发送通知与补充需求",
             features=[
                 feature("机器人收件", cfg.feishu_enabled, bot and find_spec("lark_oapi") is not None,
                         "feishu_enabled", hint=f"检查飞书依赖、应用凭据和授权。已授权会话 {len(cfg.feishu_allowed_chats)} 个"),
                 feature("原话题回复", "feishu_app" in channels, bot, "outbound_channels", "feishu_app",
                         "配置 feishu_app 渠道及应用凭据"),
                 feature("群通知", "feishu" in channels, bool(os.environ.get("SUPER_AGENT_FEISHU_WEBHOOK_URL")),
                         "outbound_channels", "feishu", "配置 feishu 渠道及群 Webhook"),
                 feature("报告补答", bool(cfg.feishu_report_replies), cfg.feishu_enabled and "feishu" in channels and bot,
                         "feishu_report_replies", hint="需同时启用收件和群通知，核对账号与通知群的映射")]),
        dict(id="github", name="GitHub", description="接收仓库事件、轮询更新、回写通知",
             features=[feature("Webhook 收件", github, github, "",
                               hint="由管理员配置入站签名密钥及 GitHub Webhook"),
                       feature("轮询", cfg.github_polling_enabled, token, "github_polling_enabled",
                               hint="核对轮询事件和服务端访问凭据"),
                       feature("通知", "github" in channels, token, "outbound_channels", "github",
                               "配置 github 渠道与仓库授权")])]


def _servers(app, local):
    cfg = app.engine.config
    policies = agent_flows.remote_tools(cfg)
    roles = agent_flows.catalog(app.budget_dir)["agents"]
    pending = _pending(app) if local else set()
    rows = []
    for namespace, spec in cfg.mcp_servers.items():
        enabled = bool(spec.get("enabled"))
        reason = ""
        if not cfg.mcp_enabled:
            reason = "MCP 总开关关闭"
        elif not enabled:
            reason = "服务已停用"
        elif not find_spec("mcp") or not find_spec("jsonschema"):
            reason = "缺少 MCP 依赖"
        elif local and not Path(spec["command"]).is_file():
            reason = "服务程序不可用"
        elif local and any(not os.environ.get(k) for k in spec.get("env_names", ())):
            reason = "服务环境配置不完整"
        elif cfg.executor_review_enabled:
            reason = "独立执行评审已开启"
        elif cfg.cross_node_enabled or cfg.executor_mode != "direct_model":
            reason = "角色工具需要单机 direct_model 模式"
        tools = []
        # Disabled definitions have not passed executable or tool validation.
        for name in spec["allowed_tools"] if enabled else ():
            key = f"mcp_{namespace}_{name}"
            policy = policies.get(key)
            note = reason or ("仅支持只读工具" if not policy else "" if policy["available"] else "缺少任务授权或 mcp.access")
            used = [r["name"] for r in roles if key in r.get("mcp", [])
                    or any(key in p["policies"] for p in r.get("plugins", []))]
            tools.append(dict(id=key, name=name, reason=note, used_by=used,
                              permissions=["mcp.access", *spec["tools"][name]["permissions"]]))
        rows.append(dict(id=namespace, name=namespace, enabled=enabled, tools=tools, reason=reason,
                         description=f"本地 stdio · {sum(not t['reason'] for t in tools)} / {len(tools)} 个工具可选"))
    return dict(items=rows, enabled=cfg.mcp_enabled, pending=bool({"mcp_enabled", "mcp_servers"} & pending))


def catalog(app, local, github):
    cfg, root = app.engine.config, app.budget_dir
    projects = _projects(app) if local else {}
    response = dict(local=local and not cfg.cross_node_enabled, projects=projects, errors={}, channels=[
        k for k in hook_library.CHANNELS if k in cfg.outbound_channels])
    sections = {
        "plugins": lambda: plugin_library.catalog(root, cfg),
        "apps": lambda: dict(items=_app_rows(app, github, local)),
        "mcp": lambda: _servers(app, local),
        "skills": lambda: dict(items=skill_library.catalog(root)["skills"]),
        "hooks": lambda: hook_library.snapshot(root, projects) if projects else dict(items=[]),
    }
    for name, read in sections.items():
        try:
            response[name] = read()
        except Exception:
            response["errors"][name] = "此分类暂时不可用，请检查本机配置后刷新。"
            response[name] = {"items": []}
    return response


def handle(app, name, *, local, github=False, data=None, query=None):
    if name == "extensions":
        return 200, catalog(app, local, github)
    if not local:
        return 403, {"error": "仅已授权的本机控制台可用。"}
    root = app.budget_dir
    cfg = app.engine.config
    if name == "extensions/check":
        if (not isinstance(data, dict) or set(data) != {"type", "id"} or data["type"] not in ("apps", "mcp")
                or not isinstance(data["id"], str)):
            raise UserError("请选择已登记的应用或服务。")
        items = _app_rows(app, github, True) if data["type"] == "apps" else _servers(app, True)["items"]
        for item in items:
            if item["id"] == data["id"]:
                return 200, item
        raise UserError("未登记的应用或服务。")
    if cfg.cross_node_enabled:
        return 403, {"error": "插件与 Hooks 管理仅支持单机模式。"}
    if name == "plugins":
        return 200, plugin_library.manage(root, cfg, data)
    projects = _projects(app)
    if not projects:
        return 403, {"error": "请先指定控制台身份。"}
    if name == "hooks/history":
        return 200, hook_library.history(root, projects, query or {})
    if name == "hooks":
        return 200, hook_library.manage(root, cfg, data, projects)
    raise UserError("扩展操作无效。")
