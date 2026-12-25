"""Restrictive web controls and per-ticket instruction delivery.

The caller owns the admission transaction. Only narrowing operations may run
ahead of the topic head. A normal follow-up always has a single write target.
"""
import json
import re

from ..domain.clock import now
from ..domain.errors import UserError
from .intent import local_intent
from .ticket_manager import TicketManager

_READ_ONLY = re.compile(
    r"(?:^|[，,。！!；;：:\s])(?:请|现在|这次|本次|先|暂时|接下来|当前任务)*"
    r"(?:只读(?:模式)?|只分析|(?:不要|不再|别|不许|不|禁止)(?:修改|改动|改|写入|写)(?:任何)?(?:代码|文件|项目)?"
    r"|read[ -]?only|do not (?:write|modify|change)|no more (?:changes|writes))(?=$|[，,。！!；;：:\s])", re.I)
_REVOKE = re.compile(r"(?:请)?(?:撤权|撤销(?:当前任务的?)?(?:授权|权限|写权限|写入权限)|revoke permissions?)", re.I)
_PREFERENCE = re.compile(r"以后|今后|从现在开始|记住|长期偏好|更正.{0,8}偏好|from now on|always\b|remember\b", re.I)


def restriction(event):
    if not event["addressed"] or event["kind"] == "ci" or event.get("choice_id"):
        return None, None
    intent, argument = local_intent(event)
    text = event["text"].strip().rstrip("。！!")
    if intent in ("cancel", "pause"):
        if event["text"].strip().endswith(("?", "？")):
            return "hold", argument
        return intent, argument
    if _REVOKE.fullmatch(text):
        return "revoke", None
    if _READ_ONLY.search(text) or (event.get("read_only") and (intent == "update" or event.get("target_task_id"))):
        return "readonly", None
    return None, None


def deliveries(db, rid):
    return [dict(row) for row in db.execute(
        "SELECT task_id,version,revision,kind,delivered_at,applied_at,state_revision FROM task_directives "
        "WHERE receipt_id=? ORDER BY task_id", (rid,)).fetchall()]


def register(db, task, source, kind, receipt=None, *, applied=False):
    # Writers serialize on the ticket (controls) or subscription / topic
    # (routing). A unique version is also enforced across those paths.
    version = db.execute("SELECT COALESCE(MAX(version),0)+1 AS n FROM task_directives WHERE task_id=?",
                         (task["id"],)).fetchone()["n"]
    stamp = now()
    thread_id = db.execute("SELECT thread_id FROM tickets WHERE id=?", (task["id"],)).fetchone()["thread_id"]
    key = None if applied else f"{task['id']}:inbox:{thread_id}:{source}"
    db.execute("INSERT INTO task_directives(task_id,source_id,revision,version,kind,receipt_id,"
               "assignment_id,delivered_at,applied_at,instruction_key) VALUES(?,?,1,?,?,?,?,?,?,?)",
               (task["id"], source, version, kind, receipt, task["current_assignment_id"],
                stamp, stamp if applied else None, key))
    return version


def restrict(db, engine, row, event):
    kind, named = restriction(event)
    if not kind:
        return
    target = event.get("target_task_id") or named
    tid = row["thread_id"]
    if named and target != named:
        raise UserError("任务编号不一致。")
    if target and event.get("thread_key") and not tid:
        raise UserError("找不到可操作的目标任务。")
    if not (target or tid):
        return
    if event.get("expected_revision") is not None:
        rev = db.execute("SELECT revision FROM thread_bindings WHERE thread_id=?", (tid,)).fetchone()
        if not rev or rev["revision"] != event["expected_revision"]:
            raise UserError("会话状态已更新，请刷新后重试。")
    matches = db.execute(
        "SELECT t.id FROM tasks t JOIN tickets k ON k.id=t.id JOIN events e ON e.id=t.event_id "
        "WHERE t.actor=? AND t.repository=? AND COALESCE(t.project_id,'')=? AND e.source='manual' "
        "AND t.cancel_requested=0 AND t.status IN ('queued','running','pausing','paused') "
        "AND (?='' OR k.thread_id=?) AND (?='' OR t.id=?) ORDER BY t.id",
        (event["actor"], event["repository"], event.get("project_id") or "",
         tid or "", tid or "", target or "", target or "")).fetchall()
    if target and not matches:
        raise UserError("找不到可操作的目标任务。")
    if len(matches) > 1:
        # Never broadcast a cancellation or the user's message. Hold just
        # the contested work until the owner selects a ticket.
        kind = "hold"
    manager = TicketManager(engine.store, engine.config)
    for match in matches:
        task_id = match["id"]
        engine.store.lock_task(db, task_id)
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task["cancel_requested"] or task["status"] not in ("queued", "running", "pausing", "paused"):
            continue
        if kind in ("readonly", "revoke"):
            for mandate in db.execute("SELECT id,permissions_json FROM mandates WHERE ticket_id=?",
                                       (task_id,)).fetchall():
                grants = [p for p in json.loads(mandate["permissions_json"])
                          if kind == "readonly" and p in ("workspace.read", "simulation.execute")]
                db.execute("UPDATE mandates SET permissions_json=? WHERE id=?", (json.dumps(grants), mandate["id"]))
        if kind == "cancel":
            manager.request_cancel(db, engine.store, task_id)
        elif kind != "readonly" or engine.config.executor_mode not in ("direct_model", "simulation"):
            manager.control(task_id, "pause", transaction=db)
        engine.store.lock_thread_key(db, "directive:" + task_id)
        version = register(db, task, row["receipt_id"], kind, row["receipt_id"], applied=True)
        engine.store.log(db, task_id, f"User control {kind} applied at version {version}.", "warning")


def response(items):
    return {
        "pause": "已请求暂停，正在执行的操作将按实际结果核对。",
        "cancel": "已提交取消请求，不再启动新操作。",
        "readonly": "已限制为只读，已开始的操作仍需核对结果。",
        "revoke": "已撤销授权并请求暂停，需要重新授权才能执行。",
        "hold": "操作或目标尚不明确，已请求暂停相关任务。请确认任务编号及操作。",
    }[items[0]["kind"]]


def is_preference(event):
    return bool(event["source"] == "manual" and event["addressed"] and _PREFERENCE.search(event["text"]))


def deliver(db, store, task_id, event, event_id, receipt_id, *, observation=False):
    store.lock_thread_key(db, "directive:" + task_id)
    task = db.execute("SELECT id,current_assignment_id FROM tasks WHERE id=?", (task_id,)).fetchone()
    kind = "observation" if observation else "update"
    if is_preference(event):
        kind = "preference"
    register(db, task, event_id, kind, receipt_id)
