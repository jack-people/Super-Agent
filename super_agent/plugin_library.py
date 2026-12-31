"""Local declarative bundles. An installation never grants a tool or runs code."""
import json
from pathlib import Path
import re
from uuid import uuid4

from . import agent_flows as flows, model_management as models, skill_library as skills
from .domain.errors import ModelSettingsConflict, UserError


TEMPLATES = {
    "record-tool-failure": {"name": "记录工具失败", "event": "PostToolUse", "status": "failure",
                            "action": "record", "tool": ""},
    "blocked-alert": {"name": "任务受阻提醒", "event": "ticket.status_changed", "status": "blocked",
                      "action": "alert", "tool": ""},
}
BUILTINS = [
    dict(schema_version=1, id="frontend-check", version="1.0.0", name="前端交付检查",
         description="检查界面交互并补充测试用例",
         skills=[dict(id=k, mode="auto") for k in ("frontend", "testing")],
         related_apps=[], mcp_tools=[], hooks=[dict(template_id="record-tool-failure", scope="role")]),
    dict(schema_version=1, id="feishu-requirements", version="1.0.0", name="飞书需求整理",
         description="用需求梳理技能整理飞书任务中的目标和验收条件", skills=[dict(id="requirements", mode="auto")],
         related_apps=["feishu"], mcp_tools=[], hooks=[]),
]
ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
DIGEST = re.compile("[0-9a-f]{64}")
PRIVATE = re.compile(r"(?i)://|(?:api[_ -]?key|token|secret|password|密码|密钥|凭据)\s*[:=：]|"
                     r"(?:sk-|rk-|gh[pousr]_|github_pat_|bearer\s+)\S{8,}|-----BEGIN|[a-z0-9]{40,}")


def _valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value)


def manifest(data):
    if (not isinstance(data, dict) or set(data) - set(BUILTINS[0])
            or type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or not _valid_id(data.get("id")) or PRIVATE.search(data["id"])
            or not flows._label(data.get("name")) or not flows._valid(data.get("description"), 300)
            or PRIVATE.search(data["name"] + " " + data["description"])
            or not isinstance(data.get("version"), str)
            or not re.fullmatch(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", data["version"])):
        raise UserError("清单需要 schema_version 1、英文标识、名称、简介和三段版本号。禁止未知字段或敏感信息。")
    row = {"skills": [], "mcp_tools": [], "related_apps": [], "hooks": [], **data}
    flows._extras(dict(permission="read", skills=row["skills"], mcp=row["mcp_tools"]))
    apps, hooks = row["related_apps"], row["hooks"]
    if (not isinstance(apps, list) or any(k not in ("feishu", "github") for k in apps)
            or len(apps) != len(set(apps)) or not isinstance(hooks, list)
            or hooks not in ([], [{"template_id": "record-tool-failure", "scope": "role"}])
            or not (row["skills"] or row["mcp_tools"] or hooks)
            or any(PRIVATE.search(k) for k in row["mcp_tools"])
            or any(PRIVATE.search(s["id"]) for s in row["skills"])):
        raise UserError("请检查应用、工具或 Hook 模板。插件至少需要一个技能、工具或模板。")
    return row


def index(directory):
    path = Path(directory) / "agent-plugins.json"
    try:
        data = json.loads(path.read_bytes()) if path.exists() else {}
        if not isinstance(data, dict) or any(not _valid_id(k) or not isinstance(v, dict)
                                            or not isinstance(v.get("versions"), dict)
                                            or v.get("current") not in v["versions"]
                                            or type(v.get("enabled")) is not bool for k, v in data.items()):
            raise ValueError()
        return data
    except (ValueError, OSError, TypeError) as exc:
        raise UserError("插件索引损坏，已保留原文件。") from exc


def version(directory, digest):
    if isinstance(digest, str) and DIGEST.fullmatch(digest):
        try:
            item = manifest(json.loads((Path(directory) / "plugin-versions" / (digest + ".json")).read_bytes()))
            if flows._digest(item) == digest:
                return item
        except (OSError, ValueError):
            pass
    raise UserError("插件版本丢失或已变更。")


def dependencies(directory, cfg, item):
    available = skills._index(directory)
    missing = [s["id"] for s in item["skills"] if s["id"] not in available]
    policies = flows.remote_tools(cfg)
    missing += [k for k in item["mcp_tools"] if not policies.get(k, {}).get("available")]
    return missing, {k: policies[k]["version"] for k in item["mcp_tools"] if k in policies}


def bindings(role):
    refs = role.get("plugins", [])
    if not isinstance(refs, list) or len(refs) > 16:
        raise UserError("每个角色最多绑定 16 个插件。")
    seen = set()
    for ref in refs:
        if (not isinstance(ref, dict) or set(ref) != {"id", "version", "policies"}
                or not _valid_id(ref["id"]) or ref["id"] in seen
                or not isinstance(ref["version"], str) or not DIGEST.fullmatch(ref["version"])
                or not isinstance(ref["policies"], dict)
                or any(not re.fullmatch(r"mcp_[\w-]{1,60}", k) or not isinstance(v, str)
                       or not DIGEST.fullmatch(v) for k, v in ref["policies"].items())):
            raise UserError("插件绑定无效或重复。")
        seen.add(ref["id"])
    return refs


def resolve(directory, cfg, role):
    installed = index(directory)
    direct = {m["id"]: m for m in role.get("skills", [])}
    mounts, remote = dict(direct), list(role.get("mcp", []))
    active, inactive = [], []
    for ref in bindings(role):
        key = ref["id"]
        entry = installed.get(key)
        if not entry or ref["version"] not in entry["versions"]:
            raise UserError(f"请重新选择已安装的插件 {key}。")
        if not entry["enabled"]:
            inactive.append(key)
            continue
        item = version(directory, ref["version"])
        missing, policies = dependencies(directory, cfg, item)
        if item["id"] != key or missing or policies != ref["policies"]:
            raise UserError(f"插件 {key} 依赖不可用或策略有变，请重新确认。")
        for m in item["skills"]:
            if m["id"] in direct:
                continue
            if mounts.setdefault(m["id"], m) != m:
                raise UserError("不同插件的技能加载方式冲突，请直接为角色选择该技能和加载方式。")
        remote.extend(item["mcp_tools"])
        active.append(dict(id=key, name=item["name"], version=ref["version"]))
    merged = dict(role, skills=list(mounts.values()), mcp=list(dict.fromkeys(remote)))
    flows._extras(merged)
    return merged, active, inactive


def references(directory, key):
    return [a["name"] for a in flows.catalog(directory)["agents"]
            if any(p["id"] == key for p in a.get("plugins", []))]


def describe(directory, cfg, item):
    missing, policies = dependencies(directory, cfg, item)
    return dict(item, missing=missing, binding=dict(id=item["id"], version=flows._digest(item), policies=policies),
                permissions=sorted({permission for ns, server in cfg.mcp_servers.items() if server.get("enabled")
                                    for key in server["allowed_tools"] if f"mcp_{ns}_{key}" in policies
                                    for permission in ["mcp.access", *server["tools"][key]["permissions"]]}))


def catalog(directory, cfg):
    installed = index(directory)
    rows = []
    agents = flows.catalog(directory)["agents"] if installed else []
    for key, row in installed.items():
        item = describe(directory, cfg, version(directory, row["current"]))
        rows.append(dict(item, enabled=row["enabled"], versions=row["versions"],
                         used_by=[a["name"] for a in agents if any(p["id"] == key for p in a.get("plugins", []))],
                         source=row["source"]))
    return dict(revision=flows._digest(installed), items=rows, directory=BUILTINS)


def manage(directory, cfg, data):
    if not isinstance(data, dict) or set(data) - {"revision", "action", "id", "manifest", "version"}:
        raise UserError("插件操作无效。")
    action = data.get("action")
    key = data.get("id")
    if action in ("preview", "install", "upgrade"):
        item = manifest(data.get("manifest"))
        key = item["id"]
        digest = flows._digest(item)
        if action == "preview":
            return describe(directory, cfg, item)
    if not _valid_id(key):
        raise UserError("插件标识无效。")
    with models._writer(directory):
        rows = index(directory)
        if data.get("revision") != flows._digest(rows):
            raise ModelSettingsConflict("插件目录已变化，请刷新。")
        entry = rows.get(key)
        if action in ("install", "upgrade"):
            if (entry is None) != (action == "install"):
                raise UserError("请核对插件安装状态。")
            if entry is None:
                if len(rows) >= 128:
                    raise UserError("最多安装 128 个插件。")
                entry = rows[key] = dict(enabled=False, versions={}, instance=uuid4().hex)
            if len(entry["versions"]) >= 128:
                raise UserError("已达到插件历史版本上限。")
            if item["version"] in entry["versions"].values():
                raise UserError("此版本已安装，不能覆盖，请更换版本号。")
            if entry.get("enabled") and dependencies(directory, cfg, item)[0]:
                raise UserError("请先补齐新版本的依赖。")
            dest = Path(directory) / "plugin-versions" / (digest + ".json")
            dest.parent.mkdir(exist_ok=True, parents=True)
            models._atomic_write(dest, flows._encode(item))
            entry["versions"][digest] = item["version"]
            entry["current"] = digest
        elif entry is None:
            raise UserError("插件未安装。")
        elif action == "uninstall":
            if references(directory, key):
                raise UserError("请先解除角色引用。")
            del rows[key]
        elif action in ("enable", "disable", "rollback"):
            if action == "rollback":
                digest = data.get("version")
                if not isinstance(digest, str) or digest not in entry["versions"]:
                    raise UserError("没有此历史版本。")
                entry["current"] = digest
            else:
                entry["enabled"] = action == "enable"
            if entry["enabled"] and dependencies(directory, cfg, version(directory, entry["current"]))[0]:
                raise UserError("请先补齐技能及 MCP 依赖。")
        else:
            raise UserError("插件操作无效。")
        if key in rows:
            entry["source"] = "内置" if version(directory, entry["current"]) in BUILTINS else "本地"
        models._atomic_write(Path(directory) / "agent-plugins.json", flows._encode(rows))
        return catalog(directory, cfg)
