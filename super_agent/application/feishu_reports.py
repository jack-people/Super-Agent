"""Resolve a Feishu answer against a delivered, still-open dashboard report."""
from dataclasses import dataclass
import json
import re

from ..adapters.feishu import FEISHU_THREAD_RE, FeishuAppClient
from . import requirements


_VERSION = re.compile(r"^(?:回复\s*)?(V\d+-[a-f0-9]{10})(?:[\s：:]+|$)", re.I)
_PROJECT = re.compile(r"^回复\s*【([^】\r\n]+)】[\s：:]*")
_NUMBERED = re.compile(r"^1[、．)）:：]|^1\.(?!\d)")
STALE = "未找到对应的待答报告，或报告已更新。请引用最新的待答卡片，@ 应用机器人并作答。"


@dataclass(frozen=True)
class Target:
    thread_id: str
    thread_key: str
    project_id: str
    owner: str
    event_id: str
    label: str
    project_name: str
    message_id: str


def _open(db, config, chat):
    # Match the actual notification, not the last active project or the newest task.
    rows = db.execute(
        "SELECT d.thread_id,t.external_key,d.project_id,d.actor,d.latest_event_id,v.plan_json,"
        "p.display_name,o.payload AS sent,od.payload_json AS delivered "
        "FROM draft_index d JOIN threads t ON t.id=d.thread_id "
        "JOIN thread_bindings b ON b.thread_id=t.id AND b.owner=d.actor AND b.project_id=d.project_id "
        "JOIN projects p ON p.id=d.project_id AND p.status='active' AND p.repository=? "
        "JOIN project_access a ON a.project_id=p.id AND a.principal=d.actor AND a.source='manual' "
        "JOIN evaluations v ON v.trigger_id=d.latest_event_id AND v.thread_id=t.id "
        "JOIN outbound_deliveries od ON od.id=(SELECT x.id FROM outbound_deliveries x "
        " WHERE x.thread_id=d.thread_id AND x.channel='feishu' AND x.milestone='clarify' "
        " AND x.status='delivered' ORDER BY x.created_at DESC,x.id DESC LIMIT 1) "
        "JOIN outbox o ON o.id=od.outbox_id "
        "WHERE d.source='manual' AND d.actor=? AND d.status='draft' AND t.status='awaiting_clarification' "
        "AND b.source='manual' AND b.scope_status='bound' AND d.latest_event_id="
        "(SELECT x.event_id FROM thread_events x WHERE x.thread_id=t.id ORDER BY x.seq DESC LIMIT 1)",
        (config.repository, config.dashboard_actor),
    ).fetchall()
    for row in rows:
        if not row["sent"]:
            continue
        sent = json.loads(row["sent"])
        evaluation = json.loads(row["plan_json"])
        state = evaluation.get("requirements") or {}
        plan = state.get("plan") or {}
        if (sent.get("question") != evaluation.get("clarification_prompt")
                or sent.get("repository") != config.repository or sent.get("thread_id") != row["thread_id"]
                or state.get("status") != "draft" or not plan.get("questions") or not requirements.consistent(plan)):
            continue
        # Before per-delivery metadata was recorded, only a single trusted chat is unambiguous.
        if sent.get("report_chat"):
            if sent["report_chat"] != chat or sent.get("report_event") != row["latest_event_id"]:
                continue
        elif tuple(config.feishu_allowed_chats) != (chat,):
            continue
        delivery = json.loads(row["delivered"])
        yield Target(row["thread_id"], row["external_key"], row["project_id"], row["actor"],
                     row["latest_event_id"], requirements.label(plan), row["display_name"],
                     delivery.get("feishu_message_id", ""))


def notification(db, config, project_id, owner, event_id, state):
    if (not project_id or not config.feishu_report_replies or owner != config.dashboard_actor
            or not state or state.get("status") != "draft"):
        return {}
    project = db.execute("SELECT display_name FROM projects WHERE id=?", (project_id,)).fetchone()
    if not project:
        return {}
    return {"report_chat": next(iter(config.feishu_report_replies.values())), "report_event": event_id,
            "report_project": project["display_name"], "report_label": requirements.label(state["plan"]),
            "report_questions": bool(state["plan"]["questions"])}


def resolve(store, config, event):
    """Return a pinned target, a clarification for the sender, or None for native routing."""
    if (event["source"] != "feishu" or not config.feishu_enabled or "feishu" not in config.outbound_channels
            or config.workspace_mode != "isolated" or config.dashboard_source != "manual"
            or not config.dashboard_actor or not event["addressed"] or event["kind"] not in ("issue", "comment")
            or any(event.get(k) for k in ("project_id", "target_task_id", "choice_id", "untrusted_fork", "read_only"))
            or event["repository"] != config.repository or event["actor"] not in config.allowed_actors):
        return None
    origin = FEISHU_THREAD_RE.fullmatch(event.get("thread_key", ""))
    if not origin or config.feishu_report_replies.get(event["actor"]) != origin[1]:
        return None
    text = event["text"].strip()
    explicit = _VERSION.match(text)
    project = _PROJECT.match(text)
    parent = event.get("feishu_parent_id") or origin[2]
    quoted = parent != event["external_id"]
    if not (explicit or project or quoted or _NUMBERED.match(text)):
        return None
    with store.tx(write=False) as db:
        if db.execute("SELECT 1 FROM threads WHERE external_key=?", (origin[0],)).fetchone():
            return None  # A native Feishu topic already has its own context.
        if db.execute("SELECT 1 FROM events WHERE source='feishu' AND external_id=?",
                      (event["external_id"],)).fetchone():
            return None  # Preserve the router's exact-payload idempotency check.
        candidates = list(_open(db, config, origin[1]))
    prefix = explicit or project
    if prefix and not text[prefix.end():].strip():
        return "请在项目名或报告版本号后填写答案。"
    label = "V" + explicit[1][1:].lower() if explicit else ""
    name = project[1].strip() if project else ""
    if project and not name:
        return "请填写完整项目名。"
    if quoted:
        pinned = [t for t in candidates if t.message_id == parent]
        if pinned:
            if len(pinned) != 1:
                return "该卡片对应多份报告，请在控制台核对。"
            target = pinned[0]
            if (label and target.label != label) or (name and target.project_name != name):
                return "引用的卡片与填写的项目或版本不同，请核对后重试。"
            return target
        # Only legacy webhook deliveries without a receipt ID need a remote read.
        candidates = [t for t in candidates if not t.message_id]
        if not candidates:
            return STALE
        referenced = FeishuAppClient().quoted_report(origin[1], parent)
        if not referenced:
            return "无法核实引用的卡片。请单独 @ 应用机器人发送「回复【项目名】答案」，或在控制台回答。"
        if label and referenced != label:
            return "引用的卡片与填写的版本号不同，请核对后重试。"
        label = referenced
    if label:
        candidates = [t for t in candidates if t.label == label]
    if name:
        candidates = [t for t in candidates if t.project_name == name]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        return STALE
    if name:
        return "该项目有多份报告待答，请引用对应的应用机器人卡片，或在控制台逐一回答。"
    return "有多份报告等待补充，请引用对应的应用机器人卡片，或单独 @ 应用机器人发送「回复【项目名】答案」。"


def current(db, config, event, target):
    chat = config.feishu_report_replies.get(event["actor"])
    return bool(chat and target in _open(db, config, chat))
