"""Local, opt-in role library. Tasks reference immutable definitions, never editable settings."""
import hashlib
import json
from pathlib import Path
import re

from . import model_management as models, skill_library
from .adapters import codex_cli, cli_registry
from .domain.errors import ModelSettingsConflict, UserError
from .domain.mandates import effective_permission_ceiling


DEFAULT_TASK_TOKENS = 250000
READ_TOOLS = {"list_files", "read_file", "search_text", "get_diff", "repo_map", "list_symbols", "find_symbol"}
WRITE_TOOLS = {"write_file", "edit_file"}


def remote_tools(config):
    """Expose trusted read policies, never server commands, environment or arguments."""
    if not config.mcp_enabled:
        return {}
    result = {}
    grants = set(effective_permission_ceiling(config))
    for namespace, server in config.mcp_servers.items():
        if not server.get("enabled"):
            continue
        for name in server["allowed_tools"]:
            policy = server["tools"][name]
            permissions = {"mcp.access", *policy["permissions"]}
            if permissions <= {"workspace.read", "mcp.access", "network.access"}:
                key = f"mcp_{namespace}_{name}"
                result[key] = dict(label=f"{namespace} · {name}", version=_digest([server, name]),
                                   available=not config.executor_review_enabled and permissions <= grants)
    return result


def _extras(role):
    mounts = role.get("skills", [])
    if not isinstance(mounts, list) or len(mounts) > 12:
        raise UserError("每个角色最多挂载 12 个技能。")
    ids = set()
    for item in mounts:
        if (not isinstance(item, dict) or set(item) != {"id", "mode"}
                or not isinstance(item["id"], str) or not re.fullmatch("[a-z][a-z0-9_-]{0,47}", item["id"])
                or item["mode"] not in ("auto", "always", "manual") or item["id"] in ids):
            raise UserError("请检查技能、加载方式及重复挂载。")
        ids.add(item["id"])
    for field in ("tools", "mcp"):
        keys = role.get(field, [])
        if (not isinstance(keys, list) or len(keys) > 64 or not all(isinstance(k, str) for k in keys)
                or len(set(keys)) != len(keys)):
            raise UserError("工具列表无效。")
    allowed = READ_TOOLS | (WRITE_TOOLS if role["permission"] == "write" else set())
    if set(role.get("tools", [])) - allowed or any(not re.fullmatch(r"mcp_[\w-]{1,60}", k)
                                                  for k in role.get("mcp", [])):
        raise UserError("工具超出角色权限。")
    if role.get("output", "") != "" and not _valid(role["output"], 2000):
        raise UserError("输出要求最多 2000 字。")


def _examples():
    agents = [
        ("product", "需求分析师", "read", "梳理目标、边界和验收要点，列出交给下游的具体事项。"),
        ("architect", "架构师", "read", "阅读项目，说明涉及的模块、接口和实现步骤，标出兼容性风险。"),
        ("developer", "开发工程师", "write", "依据已批准的需求完成实现，说明改动和验证方法。"),
        ("frontend", "前端工程师", "write", "负责界面和交互，兼顾窄屏、键盘操作及异常状态。"),
        ("backend", "后端工程师", "write", "负责服务端实现，检查输入校验、权限和数据兼容。"),
        ("tester", "测试工程师", "read", "核对需求覆盖和边界情况，给出可复现的测试步骤及待验证项。"),
        ("reviewer", "代码评审员", "review", "只读检查实现是否符合已批准需求。发现阻塞问题时给出具体位置和返修要求。"),
    ]
    return {
        "agents": [dict(id=key, name=name, permission=access, instructions=prompt,
                        provider="inherit", model="") for key, name, access, prompt in agents],
        "flows": [
            dict(id="develop", name="开发与评审", max_repairs=1,
                 nodes=[{"agent": "developer"}, {"agent": "reviewer"}]),
            dict(id="confirm", name="先确认方案再开发", max_repairs=1,
                 nodes=[{"agent": "architect"}, {"confirm": "确认实施方案"},
                        {"agent": "developer"}, {"agent": "reviewer"}]),
        ],
    }


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(data):
    return hashlib.sha256(_encode(data)).hexdigest()


def _valid(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() and "\0" not in value


def _label(value):
    return _valid(value, 48) and value == value.strip() and value.isprintable()


def _validate(data):
    for key, limit in (("agents", 48), ("flows", 32)):
        rows = data.get(key)
        if not isinstance(rows, list) or len(rows) > limit:
            raise UserError(f"{key} 数量不能超过 {limit}。")
        ids, names = set(), set()
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch("[a-z][a-z0-9_-]{0,47}", row["id"])
                    or not _label(row.get("name"))):
                raise UserError("请填写有效的标识和名称，名称最多 48 个字符。")
            if row["id"] in ids or row["name"].casefold() in names:
                raise UserError("同类名称和标识不能重复。")
            ids.add(row["id"])
            names.add(row["name"].casefold())
    agents = {row["id"]: row for row in data["agents"]}
    for role in agents.values():
        if (set(role) - {"skills", "tools", "mcp", "plugins", "output"} != {
                "id", "name", "permission", "instructions", "provider", "model"}
                or role["permission"] not in ("read", "write", "review")
                or not _valid(role["instructions"], 4000)
                or not isinstance(role["provider"], str)
                or not re.fullmatch("inherit|deepseek|codex|custom-[0-9a-f]{32}", role["provider"])
                or (role["model"] != "" and (role["provider"] not in ("deepseek", "codex")
                                            or not models.library.valid_model(role["model"])))):
            raise UserError("请检查角色权限、职责（1–4000 字）和模型 ID。")
        _extras(role)
        if "plugins" in role:
            from .plugin_library import bindings
            bindings(role)
    for flow in data["flows"]:
        if (set(flow) != {"id", "name", "nodes", "max_repairs"}
                or type(flow["max_repairs"]) is not int or not 0 <= flow["max_repairs"] <= 2
                or not isinstance(flow["nodes"], list) or not 1 <= len(flow["nodes"]) <= 16):
            raise UserError("每个流程需要 1–16 步，最多自动返修 2 次。")
        writer = False
        for index, step in enumerate(flow["nodes"]):
            if isinstance(step, dict) and set(step) == {"confirm"} and _label(step["confirm"]):
                if not index or "confirm" in flow["nodes"][index - 1]:
                    raise UserError("人工确认需要放在角色之后。")
                continue
            if (not isinstance(step, dict) or set(step) != {"agent"}
                    or not isinstance(step["agent"], str) or step["agent"] not in agents):
                raise UserError(f"「{flow['name']}」有无效的角色，请先解除引用再删除。")
            permission = agents[step["agent"]]["permission"]
            if permission == "review" and not writer:
                raise UserError("返修评审前至少需要一个可编辑的角色。")
            writer |= permission == "write"


def catalog(directory):
    path = Path(directory) / "agent-flows.json"
    try:
        data = json.loads(path.read_bytes()) if path.exists() else _examples()
        if not isinstance(data, dict) or set(data) != {"agents", "flows"}:
            raise ValueError()
        _validate(data)
        return dict(data, revision=_digest(data))
    except (OSError, ValueError) as exc:
        raise UserError("无法读取工作流设置，原文件已保留。") from exc


def _choice(ctx, agent, default):
    provider, name = agent["provider"], agent["model"]
    if provider == "inherit":
        return default
    if not name:
        return ctx.choose("executor", provider)
    models._check_separation(ctx.config, ctx.roles, ctx.profiles, name)
    return {"provider": provider, "model": name}


def save(directory, config, data):
    if not isinstance(data, dict) or set(data) != {"agents", "flows", "revision"}:
        raise UserError("请提供角色、流程和设置版本。")
    _validate(data)
    with models._writer(directory):
        current = catalog(directory)
        if current["revision"] != data["revision"]:
            raise ModelSettingsConflict("工作流已在其他页面修改，请重新加载。")
        ctx = models.ModelSession(directory, config)
        for agent in data["agents"]:
            if agent not in current["agents"]:
                resolved = resolve_agent(ctx, agent, None, "", pin=False)
                if resolved.get("inactive_plugins"):
                    previous = next((r for r in current["agents"] if r["id"] == agent["id"]), {})
                    if any(ref not in previous.get("plugins", []) for ref in agent["plugins"]
                           if ref["id"] in resolved["inactive_plugins"]):
                        raise UserError("请启用插件后再新增或修改绑定。")
        models._atomic_write(Path(directory) / "agent-flows.json",
                             _encode({key: data[key] for key in ("agents", "flows")}))
        return catalog(directory)


def available(config):
    if config.executor_mode != "direct_model" or config.cross_node_enabled:
        raise UserError("自定义工作流需要单机 direct_model 执行模式。")


def resolve_agent(ctx, agent, default, request, *, pin):
    node = dict(name=agent["name"], permission=agent["permission"], instructions=agent["instructions"],
                choice=_choice(ctx, agent, default))
    node["role_id"] = agent["id"]
    if agent.get("plugins"):
        from .plugin_library import resolve
        agent, node["plugins"], node["inactive_plugins"] = resolve(ctx.directory, ctx.config, agent)
    for key in ("tools", "output"):
        if key in agent:
            node[key] = agent[key]
    if agent.get("mcp"):
        policies = remote_tools(ctx.config)
        if set(agent["mcp"]) - policies.keys():
            raise UserError("角色引用的 MCP 工具已不可用，请重新选择。")
        node["mcp"] = {k: policies[k]["version"] for k in agent["mcp"]}
    if agent.get("skills"):
        node["skills"] = skill_library.bind(ctx.directory, agent["skills"], request, pin=pin)
    return node


def check(ctx, flow, revision):
    """Check an editor draft against saved roles without pinning or executing anything."""
    data = catalog(ctx.directory)
    if data["revision"] != revision:
        raise ModelSettingsConflict("角色或流程已在其他页面修改，请重新加载。")
    _validate({"agents": data["agents"], "flows": [flow]})
    roles = {row["id"]: row for row in data["agents"]}
    steps, warnings = [], []
    try:
        available(ctx.config)
    except UserError as exc:
        warnings.append(str(exc))
    default = ctx.choose("executor")
    grants = effective_permission_ceiling(ctx.config)
    policies = remote_tools(ctx.config)
    sizes = {}
    cli_available = None
    for i, item in enumerate(flow["nodes"], 1):
        if "confirm" in item:
            steps.append(dict(name=item["confirm"], permission="confirm"))
            continue
        role = roles[item["agent"]]
        prefix = f"第 {i} 步「{role['name']}」"
        try:
            node = resolve_agent(ctx, role, default, "", pin=False)
            if node.get("inactive_plugins"):
                warnings.append(prefix + " 已停用插件：" + "、".join(node["inactive_plugins"]))
            preload = 0
            for skill in node.get("skills", []):
                digest = skill["version"]
                if digest not in sizes:
                    sizes[digest] = len(skill_library.version(ctx.directory, digest)["instructions"])
                if skill["active"]:
                    preload += sizes[digest]
            skill_library.check_preload(preload)
        except UserError as exc:
            raise UserError(f"{prefix}：{exc}") from exc
        provider = node["choice"]["provider"]
        if provider == "codex" or ctx.profiles.get(provider, {}).get("kind") == "codex":
            if cli_available is None:
                cli_available = bool(codex_cli.executable())
            if not cli_available:
                warnings.append(prefix + " 未检测到 Codex CLI。")
        elif ctx.profiles.get(provider, {}).get("kind") == "cli":
            adapter = ctx.profiles[provider]["adapter_id"]
            if not cli_registry.command(adapter):
                warnings.append(prefix + f" 服务端未检测到 {adapter} CLI。")
        if any(not policies[key]["available"] for key in node.get("mcp", {})):
            warnings.append(prefix + " 的部分 MCP 工具在当前权限下不可用。")
        if role["permission"] == "write" and ("workspace.write" not in grants or
                                              not WRITE_TOOLS.intersection(node.get("tools", WRITE_TOOLS))):
            warnings.append(prefix + " 在当前设置下无法写入文件。")
        steps.append(dict(name=node["name"], permission=node["permission"], choice=node["choice"],
                          skills=len(node.get("skills", []))))
    return dict(steps=steps, warnings=warnings)


def freeze(ctx, flow_id, default, request=""):
    available(ctx.config)
    data = catalog(ctx.directory)
    roles = {row["id"]: row for row in data["agents"]}
    if flow_id.startswith("agent:"):
        # The colon cannot occur in a saved template ID. Use the normal approval snapshot.
        agent = roles.get(flow_id.removeprefix("agent:"))
        if not agent:
            raise UserError("所选角色不存在，请刷新后重新选择。")
        if agent["permission"] == "review":
            raise UserError("返修评审不能单独运行，请选择含可编辑角色的工作流。")
        selected = dict(id=flow_id, name=agent["name"], max_repairs=0, nodes=[{"agent": agent["id"]}])
    else:
        selected = next((f for f in data["flows"] if f["id"] == flow_id), None)
        if not selected:
            raise UserError("所选工作流不存在，请刷新后重新选择。")
    nodes = []
    for item in selected["nodes"]:
        if "confirm" in item:
            nodes.append(dict(name=item["confirm"], permission="confirm"))
        else:
            agent = roles[item["agent"]]
            nodes.append(resolve_agent(ctx, agent, default, request, pin=True))
    flow = dict(selected, nodes=nodes)
    version = _digest(flow)
    path = Path(ctx.directory) / "flow-versions" / (version + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    models._atomic_write(path, _encode(flow))
    public = []
    for node in nodes:
        summary = {k: node[k] for k in ("name", "permission", "choice") if k in node}
        if node.get("skills"):
            summary["skills"] = [{k: s[k] for k in ("name", "version", "mode")} for s in node["skills"]]
        if node.get("plugins"):
            summary["plugins"] = node["plugins"]
        public.append(summary)
    return dict(flow, version=version, nodes=public)


def frozen(directory, ref):
    version = ref["version"]
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise UserError("工作流版本无效。")
    try:
        data = json.loads((Path(directory) / "flow-versions" / (version + ".json")).read_bytes())
        if _digest(data) == version:
            return data
    except (OSError, ValueError):
        pass
    raise UserError("工作流快照丢失或已变更，已停止执行。")
