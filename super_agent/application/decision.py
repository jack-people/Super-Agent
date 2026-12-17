"""Translate semantic proposals into bounded actions; no model can select a worktree."""
import json
from pathlib import Path
import re
from dataclasses import dataclass

from . import work_items
from .intent import followup_action, local_intent

DISPATCH = {"accepted", "continued", "reopened", "inspect"}
MIN_CONFIDENCE = 0.75
CONDITIONS = {"已验收": "accepted", "已失败": "failed", "已阻断": "blocked", "待验收": "ready_for_review"}


@dataclass(frozen=True)
class Action:
    decision: str
    intent: str | None
    text: str = ""
    condition: str = ""
    question: str = ""


def compound(event):
    text = followup_action(event["text"])
    condition = ""
    if re.search(r"[，,。；;？?]\s*(?:如果|若)", event["text"]):
        match = re.fullmatch(r"(?:任务)?(已验收|已失败|已阻断|待验收)[，,]\s*(?:就|则)?(.+)", text, re.S)
        if not match:
            return Action("clarify", None, question="无法从任务状态验证这个条件，请确认是否执行后续操作。")
        condition, text = CONDITIONS[match[1]], match[2]
    intent, subject = local_intent(dict(event, text=text))
    if intent == "resume" and subject:
        return Action("clarify", None, question="请确认要续接的任务与查询目标是否一致。")
    decision = {"work": "accepted", "fresh": "accepted", "inspect": "inspect", "resume": "reopened"}
    return Action(decision.get(intent, "clarify"), intent, text, condition)


def decide(event, intent, evaluated):
    decision = evaluated.decision
    if decision == "rejected":
        return Action(decision, intent)
    action = compound(event) if intent == "mixed" else Action(decision, intent)
    if action.decision not in DISPATCH:
        return action
    if evaluated.confidence < MIN_CONFIDENCE or intent == "question":
        return Action("clarify" if event["addressed"] else "ignored", intent,
                      question="请确认只需要说明，还是希望我实际检查或修改项目。")
    if (event.get("read_only") and event["kind"] != "ci") or action.intent == "inspect":
        return Action("inspect", "inspect", action.text, action.condition)
    if intent != "mixed" and re.search(r"(?:如果|若).{1,80}(?:就|则)", event["text"]):
        return Action("clarify", intent, question="请先确认条件是否满足，再决定是否启动任务。")
    if action.intent == "fresh":
        return Action("accepted", "fresh", action.text, action.condition)
    return action


def _resolve_work(db, event, thread, decision, intent, clarification, resume_source):
    """Bind updates to an eligible Ticket. A missing target never creates work."""
    latest = None
    if thread or resume_source:
        scope = "t.id=?" if resume_source else "tk.thread_id=?"
        latest = db.execute(
            "SELECT t.id,t.status,t.result,t.cancel_requested,tk.thread_id "
            "FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE " + scope +
            " AND t.repository=? AND t.actor=? ORDER BY tk.created_at DESC,tk.id DESC LIMIT 1",
            (resume_source or thread["id"], event["repository"], event["actor"]),
        ).fetchone()
    if latest and latest["status"] in ("pausing", "paused"):
        return "clarify", None, "任务已请求暂停，请先恢复任务再补充需求。", None
    active = latest and latest["status"] in ("queued", "running") and not latest["cancel_requested"]
    if active and (decision == "continued" or intent in ("resume", "update")):
        if thread and latest["thread_id"] == thread["id"]:
            return "continued", latest["id"], "", None
        return "clarify", None, "该任务仍在运行或排队。请回到原任务话题继续。", None
    if active:
        return "clarify", None, "当前话题已有运行中或排队中的任务。请明确补充现有任务，或在新话题发送新的开发指令。", None
    if intent == "resume" or (decision == "reopened" and intent not in ("work", "update")
                              and not event.get("review_changes_requested")):
        try:
            result = json.loads(latest["result"] or "{}") if latest else {}
        except (TypeError, ValueError):
            result = {}
        if isinstance(result, dict):
            worktree = result.get("worktree")
            recoverable = bool(result.get("snapshot_id") or result.get("changed_files")
                               and isinstance(worktree, str) and Path(worktree).is_dir())
            if latest and latest["status"] in ("ready_for_review", "blocked", "failed", "accepted") and not latest["cancel_requested"] and recoverable:
                return "reopened", None, "", latest["id"]
        return "clarify", None, "没有找到可恢复的任务产物。若要沿用原需求从头开发，请回复「按原需求重新开始」。", None
    if decision == "reopened" and latest and not active and not latest["cancel_requested"]:
        return "reopened", None, "", None
    if decision in ("continued", "reopened") or intent == "update":
        return "clarify", None, "没有找到可接收这条更新的任务。请回到原任务话题并说明要继续的内容。", None
    return decision, None, clarification, None


def resolve_dispatch(db, event, thread, action, subject, matches, work_id, mixed, *, inspected=(), approved_revision=False):
    """Resolve the selected work again under the owner lock, before any task writes."""
    decision = action.decision
    task_id = resume_source = None
    clarification = ""
    resume = action.intent == "resume" or (mixed and action.intent == "work") or (
        decision == "reopened" and action.intent not in ("work", "update")
        and not event.get("review_changes_requested"))
    source = ""
    if (thread and event["source"] == "manual" and event["kind"] == "comment"
            and action.intent in ("work", "update") and decision in ("accepted", "reopened", "continued")):
        if inspected:
            # Recheck the server-observed artifact under the admission lock. Never trust a model path or ID.
            choices = work_items.planning_targets(db, event, thread)
            matches = [r for r in choices if r["id"] in inspected and r["thread_id"] == thread["id"]
                       and r["status"] in ("ready_for_review", "accepted") and not r["cancel_requested"]]
            if len(inspected) != 1 or len(matches) != 1:
                return "clarify", None, "请指定要继续开发的任务。", None, None
            resume = True
        elif decision == "reopened" and not approved_revision:
            resume = True
    if resume or action.intent == "restart" or (decision == "continued" and event["kind"] != "ci"):
        matches = matches or work_items.candidates(db, event, thread, subject)
        if len(matches) != 1:
            if not matches and action.intent == "resume" and not subject:
                decision, clarification = "clarify", "要继续哪项任务？请提供任务名称或编号，也可以回到原对话继续。"
            else:
                decision, clarification = "clarify", work_items.choices(matches)
        else:
            source = matches[0]["id"]
            work_id = matches[0]["work_id"]
            active = db.execute(
                "SELECT t.id FROM work_tickets l JOIN tasks t ON t.id=l.ticket_id "
                "WHERE l.work_id=? AND t.status IN ('queued','running','pausing','paused') AND t.id<>?",
                (work_id, source),
            ).fetchone()
            if active or (action.intent == "restart" and matches[0]["status"] in ("queued", "running", "paused", "pausing")):
                decision, clarification = "clarify", "该任务已有执行中的迭代，请等待完成。"
    if decision != "clarify":
        decision, task_id, clarification, resume_source = _resolve_work(
            db, event, thread, decision, "resume" if resume else action.intent, clarification, source,
        )
    if decision == "reopened" and not work_id and thread:
        prior = db.execute(
            "SELECT l.work_id FROM work_tickets l JOIN tickets k ON k.id=l.ticket_id "
            "JOIN tasks t ON t.id=k.id WHERE k.thread_id=? AND t.actor=? AND t.repository=? "
            "ORDER BY t.created_at DESC,t.id DESC LIMIT 1",
            (thread["id"], event["actor"], event["repository"]),
        ).fetchone()
        work_id = prior["work_id"] if prior else None
    return decision, task_id, clarification, resume_source, work_id
