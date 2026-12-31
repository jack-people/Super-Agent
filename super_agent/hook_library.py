"""Versioned local event rules. Only fixed predicates and actions are valid."""
from contextlib import contextmanager, closing
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .agent_flows import _digest, _label, catalog as roles
from .domain.clock import now
from .domain.errors import ModelSettingsConflict, UserError
from .plugin_library import PRIVATE, TEMPLATES, index, version

EVENTS = {"PreToolUse": [""], "PostToolUse": ["", "success", "failure", "timeout"],
          "ticket.status_changed": ["blocked", "failed", "ready_for_review"],
          "thread.clarification_needed": [""]}
CHANNELS = ("feishu", "webhook")
FIELDS = {"name", "project", "role", "event", "tool", "status", "action", "plugin"}


def path(root):
    return Path(root) / "agent-hooks.sqlite"


@contextmanager
def database(root, write=False):
    with closing(sqlite3.connect(path(root), timeout=2)) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS rules(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS history(seq INTEGER PRIMARY KEY, uid TEXT UNIQUE,
                    project TEXT, rule TEXT, version TEXT, stamp TEXT, event TEXT, tool TEXT,
                    result TEXT, duration INTEGER, action TEXT, outcome TEXT);
                CREATE INDEX IF NOT EXISTS history_scope ON history(project,rule,seq);
                CREATE TABLE IF NOT EXISTS guards(task TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
        with db:
            yield db


def _rows(db):
    return {r["id"]: json.loads(r["data"]) for r in db.execute("SELECT * FROM rules")}


def rules(root):
    if not root or not path(root).is_file():
        return {}
    with database(root) as db:
        return _rows(db)


def current(row):
    return row["versions"][row["version"]]


def plugin_active(root, rule):
    if not rule["plugin"]:
        return True
    item = index(root).get(rule["plugin"])
    return bool(item and item["enabled"] and item.get("instance") == rule.get("instance"))


def snapshot(root, projects):
    data = rules(root)
    visible = []
    for row in data.values():
        spec = current(row)
        if spec["project"] in projects:
            visible.append(dict(spec, id=row["id"], enabled=row["enabled"], version=row["version"],
                                active=row["enabled"] and plugin_active(root, spec),
                                versions=list(row["versions"])))
    if visible:
        with database(root) as db:
            for item in visible:
                last = db.execute("SELECT stamp,outcome FROM history WHERE project=? AND rule=? "
                                  "ORDER BY seq DESC LIMIT 1", (item["project"], item["id"])).fetchone()
                item["last"] = dict(last) if last else None
    return dict(items=visible, revision=_digest(data), templates=TEMPLATES, events=EVENTS)


def validate(root, cfg, spec, projects):
    if (not isinstance(spec, dict) or spec.keys() - FIELDS
            or not all(isinstance(v, str) for v in spec.values())):
        raise UserError("Hook 字段无效。")
    spec = {key: spec.get(key, "") for key in FIELDS}
    event, action = spec["event"], spec["action"]
    if (spec["project"] not in projects or not _label(spec["name"]) or PRIVATE.search(spec["name"])
            or spec["status"] not in EVENTS.get(event, ())):
        raise UserError("请检查 Hook 名称、项目和事件条件。")
    actions = {"record", "alert"}
    if event in ("PreToolUse", "PostToolUse"):
        if event == "PreToolUse":
            actions = {"record", "deny"}
        if spec["tool"]:
            from .tools.registry import create_tool_registry
            from .agent_flows import remote_tools
            if not create_tool_registry().get_tool(spec["tool"]) and spec["tool"] not in remote_tools(cfg):
                raise UserError("工具未登记。")
        if spec["role"] and spec["role"] not in {a["id"] for a in roles(root)["agents"]}:
            raise UserError("目标角色不存在。")
    else:
        if spec["role"] or spec["tool"]:
            raise UserError("任务事件不支持角色或工具条件。")
        actions.update(set(CHANNELS).intersection(cfg.outbound_channels))
    if action not in actions:
        raise UserError("动作不可用，请检查事件类型及已授权渠道。")
    if spec["plugin"]:
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", spec["plugin"]):
            raise UserError("插件标识无效。")
        row = index(root).get(spec["plugin"])
        if not row or not row["enabled"] or not spec["role"]:
            raise UserError("请启用插件并选择角色。")
        item = version(root, row["current"])
        if not any(all(spec[k] == v for k, v in TEMPLATES[t["template_id"]].items() if k != "name")
                   for t in item["hooks"]):
            raise UserError("插件未声明此模板。")
        spec["instance"] = row["instance"]
    return spec


def matches(rule, event, tool, status, role=""):
    return (rule["event"] == event and (not rule["tool"] or rule["tool"] == tool)
            and (not rule["role"] or rule["role"] == role)
            and (not rule["status"] or rule["status"] == status
                 or rule["status"] == "failure" and status == "timeout"))


def manage(root, cfg, data, projects):
    if not isinstance(data, dict) or data.keys() - {"action", "id", "revision", "rule", "version", "sample"}:
        raise UserError("Hook 操作无效。")
    action, key = data.get("action"), data.get("id", "")
    if not isinstance(key, str) or action not in ("trial", "save", "enable", "disable", "rollback", "delete"):
        raise UserError("未知 Hook 操作。")
    if action in ("trial", "save"):
        spec = validate(root, cfg, data.get("rule"), projects)
        if action == "trial":
            sample = data.get("sample", {})
            if (not isinstance(sample, dict) or sample.keys() - {"event", "status", "tool", "role", "project"}
                    or not all(isinstance(v, str) for v in sample.values())):
                raise UserError("请提供模拟事件。")
            probe = {**spec, **sample}
            hit = spec["project"] == probe["project"] and matches(
                spec, probe["event"], probe["tool"], probe["status"], probe["role"])
            return dict(matched=hit, action=spec["action"] if hit else "",
                        reason="项目、事件及条件匹配" if hit else "项目、事件或筛选条件不匹配")
    with database(root, True) as db:
        rows = _rows(db)
        if data.get("revision") != _digest(rows):
            raise ModelSettingsConflict("规则已变化，请刷新后再试。")
        row = rows.get(key)
        if key and (not row or current(row)["project"] not in projects):
            raise UserError("规则不存在或不可访问。")
        if action == "save":
            if not key:
                if len(rows) >= 256:
                    raise UserError("最多创建 256 条规则。")
                key = uuid4().hex
                row = dict(id=key, enabled=False, versions={})
            elif any(current(row).get(k) != spec.get(k) for k in ("project", "plugin", "instance")):
                raise UserError("修改项目或来源请复制为新规则。")
            digest = _digest(spec)
            if len(row["versions"]) >= 128 and digest not in row["versions"]:
                raise UserError("已达到规则历史版本上限。")
            row["versions"][digest] = spec
            row.update(version=digest, enabled=False)
        elif not row:
            raise UserError("请选择规则。")
        elif action == "delete":
            db.execute("DELETE FROM rules WHERE id=?", (key,))
            row = None
        elif action == "rollback":
            digest = data.get("version")
            if not isinstance(digest, str) or digest not in row["versions"]:
                raise UserError("规则版本不存在。")
            row.update(version=digest, enabled=False)
        else:
            if action == "enable":
                spec = current(row)
                if validate(root, cfg, {k: spec[k] for k in FIELDS}, projects) != spec:
                    raise UserError("规则依赖已变更。")
            row["enabled"] = action == "enable"
        if row:
            row["since"] = now()
            db.execute("INSERT OR REPLACE INTO rules VALUES(?,?)", (key, json.dumps(row)))
    return snapshot(root, projects)


def history(root, projects, query):
    try:
        key = query.get("id", [""])[0]
        before = int(query.get("before", [2**63-1])[0])
        if not 0 < before < 2**63:
            raise ValueError()
    except (IndexError, ValueError, TypeError):
        raise UserError("无效的记录游标。") from None
    if not projects or not path(root).is_file():
        return {"items": []}
    with database(root) as db:
        marks = ",".join("?" for _ in projects)
        args = [*projects, before, key, key]
        rows = db.execute(f"SELECT seq,rule,version,stamp,event,tool,result,duration,action,outcome "
                          f"FROM history WHERE project IN ({marks}) AND seq<? AND (?='' OR rule=?) "
                          "ORDER BY seq DESC LIMIT 50", args)
        return dict(items=[dict(r) for r in rows])
