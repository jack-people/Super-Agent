"""Local, opt-in role library. Tasks reference immutable definitions, never editable settings."""
import hashlib
import json
from pathlib import Path
import re

from . import model_management as models
from .domain.errors import ModelSettingsConflict, UserError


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
        if (set(role) != {"id", "name", "permission", "instructions", "provider", "model"}
                or role["permission"] not in ("read", "write", "review")
                or not _valid(role["instructions"], 4000)
                or not isinstance(role["provider"], str)
                or not re.fullmatch("inherit|deepseek|codex|custom-[0-9a-f]{32}", role["provider"])
                or (role["model"] != "" and (role["provider"] not in ("deepseek", "codex")
                                            or not models.library.valid_model(role["model"])))):
            raise UserError("请检查角色权限、职责（1–4000 字）和模型 ID。")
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
                _choice(ctx, agent, None)
        models._atomic_write(Path(directory) / "agent-flows.json",
                             _encode({key: data[key] for key in ("agents", "flows")}))
        return catalog(directory)


def available(config):
    if config.executor_mode != "direct_model" or config.cross_node_enabled:
        raise UserError("自定义工作流需要单机 direct_model 执行模式。")


def freeze(ctx, flow_id, default):
    available(ctx.config)
    data = catalog(ctx.directory)
    selected = next((f for f in data["flows"] if f["id"] == flow_id), None)
    if not selected:
        raise UserError("所选工作流不存在，请刷新后重新选择。")
    roles = {row["id"]: row for row in data["agents"]}
    nodes = []
    for item in selected["nodes"]:
        if "confirm" in item:
            nodes.append(dict(name=item["confirm"], permission="confirm"))
        else:
            agent = roles[item["agent"]]
            nodes.append(dict(name=agent["name"], permission=agent["permission"],
                              instructions=agent["instructions"], choice=_choice(ctx, agent, default)))
    flow = dict(selected, nodes=nodes)
    version = _digest(flow)
    path = Path(ctx.directory) / "flow-versions" / (version + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    models._atomic_write(path, _encode(flow))
    return dict(flow, version=version, nodes=[{k: v for k, v in n.items() if k != "instructions"}
                                             for n in nodes])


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
