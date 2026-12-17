"""Deterministic target localization and stage-aware recovery resolution (zero disk/model I/O)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import uuid

from ..domain.clock import now
from . import work_items

_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.I)


@dataclass(frozen=True)
class RecoveryDecision:
    outcome: str  # resolved | choose | clarify | progress | noop | denied
    reason_code: str
    target_kind: str = ""  # task | draft | project | none
    project_id: str | None = None
    work_id: str | None = None
    task_id: str | None = None
    draft_id: str | None = None
    stage: str = ""
    revision: int = 0
    allowed_action: str = "clarify"
    requires_selection: bool = False
    candidates: tuple[dict, ...] = ()
    clarification_prompt: str = ""
    final_answer: str = ""
    extra_text: str = ""
    evidence_refs: tuple[str, ...] = ()

    def to_public_dict(self) -> dict:
        out = {
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "project_id": self.project_id,
            "work_id": self.work_id,
            "task_id": self.task_id,
            "stage": self.stage,
            "requires_selection": self.requires_selection,
        }
        if self.candidates:
            out["candidates"] = list(self.candidates[:5])
        return out


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def create_recovery_choices(
    db,
    *,
    principal: str,
    source: str,
    thread_id: str | None,
    project_id: str | None,
    candidates: list[dict],
    expected_revision: int = 1,
    ttl_seconds: int = 600,
) -> list[dict]:
    """Persist short-lived opaque choice_id entries for multi-target or cross-thread selection."""
    stamp = now()
    expires = _iso_after(ttl_seconds)
    result = []
    for item in candidates[:5]:
        cid = uuid.uuid4().hex[:16]
        target_id = item.get("id") or item.get("task_id") or item.get("draft_id") or ""
        target_kind = item.get("target_kind") or "task"
        item_proj = item.get("project_id") or project_id
        db.execute(
            "INSERT INTO recovery_choices(choice_id,principal,source,thread_id,project_id,target_kind,target_id,"
            "expected_revision,expires_at,consumed_event_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,NULL,?)",
            (cid, principal, source, thread_id, item_proj, target_kind, target_id, expected_revision, expires, stamp),
        )
        result.append({
            "choice_id": cid,
            "title": str(item.get("title") or item.get("goal") or "")[:80],
            "stage": str(item.get("status") or item.get("stage") or ""),
            "target_id": target_id,
        })
    return result


def lookup_recovery_choice(
    db,
    choice_id: str,
    *,
    principal: str,
    source: str,
    event_id: str,
    current_project_id: str | None = None,
) -> tuple[dict | None, str]:
    """Validate an opaque choice_id without mutating it; returns (row, error_code)."""
    row = db.execute("SELECT * FROM recovery_choices WHERE choice_id=?", (choice_id,)).fetchone()
    if not row:
        return None, "choice_not_found"
    if row["principal"] != principal or row["source"] != source:
        return None, "choice_forbidden"
    if current_project_id and row["project_id"] and row["project_id"] != current_project_id:
        return None, "choice_project_mismatch"
    if row["project_id"]:
        has_access = db.execute(
            "SELECT 1 FROM project_access a JOIN projects p ON p.id=a.project_id "
            "WHERE a.project_id=? AND a.principal=? AND a.source=? AND p.status='active'",
            (row["project_id"], principal, source),
        ).fetchone()
        if not has_access:
            return None, "choice_access_revoked"
    if row["consumed_event_id"] and row["consumed_event_id"] != event_id:
        return None, "choice_already_consumed"
    if row["expires_at"] < now():
        return None, "choice_expired"
    return dict(row), ""


def consume_recovery_choice(db, choice_id: str, event_id: str) -> bool:
    """Mark a recovery choice as consumed by event_id (idempotent for same event_id)."""
    cur = db.execute(
        "UPDATE recovery_choices SET consumed_event_id=? "
        "WHERE choice_id=? AND (consumed_event_id IS NULL OR consumed_event_id=?)",
        (event_id, choice_id, event_id),
    )
    return cur.rowcount > 0


def _task_stage_decision(task: dict, *, extra_text: str = "", cross_thread: bool = False, named_resume: bool = False) -> RecoveryDecision:
    status = task.get("status") or ""
    tid = task.get("id")
    wid = task.get("work_id")
    pid = task.get("project_id")
    if cross_thread:
        return RecoveryDecision(
            outcome="choose",
            reason_code="cross_thread_confirmation_required",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage=status,
            allowed_action="confirm_link",
            requires_selection=True,
            clarification_prompt=f"发现原对话中的任务「{str(task.get('title') or tid)[:40]}」（{tid}，状态：{status}），请确认关联或提供任务 ID 后继续。",
            extra_text=extra_text,
        )
    if task.get("cancel_requested") or status == "cancelled":
        return RecoveryDecision(
            outcome="resolved",
            reason_code="task_cancelled",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage="cancelled",
            allowed_action="clarify",
            clarification_prompt=f"任务 {tid} 已取消，不能自动恢复执行。如需重新开发请明确发起新需求。",
        )
    if status in ("queued", "running"):
        return RecoveryDecision(
            outcome="progress",
            reason_code="task_in_progress",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage=status,
            allowed_action="progress",
            final_answer=f"任务 {tid} 当前状态为 {status}，正在排队或执行中，未重复派单。",
            extra_text=extra_text,
        )
    if status == "pausing":
        return RecoveryDecision(
            outcome="progress",
            reason_code="task_pausing",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage="pausing",
            allowed_action="progress",
            final_answer=f"任务 {tid} 正在暂停中，请等待当前步骤保存完成。",
        )
    if status == "paused":
        return RecoveryDecision(
            outcome="resolved",
            reason_code="task_paused",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage="paused",
            allowed_action="clarify",
            clarification_prompt=f"任务 {tid} 已暂停。请发送「恢复任务」以从原检查点继续，避免裸「继续」误启动。",
        )
    if status in ("blocked", "failed") and not extra_text:
        if named_resume:
            return RecoveryDecision(
                outcome="resolved",
                reason_code="task_named_resume",
                target_kind="task",
                project_id=pid,
                work_id=wid,
                task_id=tid,
                stage=status,
                allowed_action="resume",
            )
        return RecoveryDecision(
            outcome="resolved",
            reason_code="task_blocked_or_failed",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage=status,
            allowed_action="clarify",
            clarification_prompt=f"任务 {tid} 当前状态为 {status}。请核对阻塞原因或产物可恢复性后再确认恢复或重新开始。",
        )
    if status in ("ready_for_review", "accepted") and not extra_text:
        return RecoveryDecision(
            outcome="resolved",
            reason_code="task_awaiting_review_or_accepted",
            target_kind="task",
            project_id=pid,
            work_id=wid,
            task_id=tid,
            stage=status,
            allowed_action="clarify",
            clarification_prompt=f"任务 {tid} 当前状态为 {status}。请说明是要复核交付物，还是补充新的修改要求。",
        )
    return RecoveryDecision(
        outcome="resolved",
        reason_code="task_ready_for_revision" if extra_text else "task_resolved",
        target_kind="task",
        project_id=pid,
        work_id=wid,
        task_id=tid,
        stage=status,
        allowed_action="revise" if extra_text else "resume",
        extra_text=extra_text,
    )


def resolve_recovery(
    db,
    event: dict,
    thread: dict | None,
    intent: str | None,
    argument: str | None,
    *,
    gated: bool = False,
    previous_draft: dict | None = None,
    extra_text: str = "",
) -> RecoveryDecision:
    """Resolve recovery target and allowed action deterministically from DB state only."""
    project_id = event.get("project_id")
    if not project_id and thread:
        tb = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?", (thread["id"],)).fetchone()
        project_id = tb["project_id"] if tb else None

    # Step 2: explicit choice_id / target_task_id / explicit 32-hex task ID.
    choice_id = event.get("choice_id")
    if choice_id:
        choice, err = lookup_recovery_choice(
            db, choice_id, principal=event["actor"], source=event["source"],
            event_id=event["source"] + ":" + event["external_id"], current_project_id=project_id,
        )
        if not choice:
            return RecoveryDecision(
                outcome="clarify", reason_code=err, target_kind="none", project_id=project_id,
                clarification_prompt="该选择已失效、过期或无权访问，请重新确认目标任务。",
            )
        rows = work_items.candidates(db, event, thread, choice["target_id"], include_inspections=True, project_id=choice["project_id"])
        if len(rows) != 1:
            return RecoveryDecision(
                outcome="clarify", reason_code="choice_target_missing", project_id=choice["project_id"],
                clarification_prompt="所选任务已不可用，请重新选择。",
            )
        return _task_stage_decision(rows[0], extra_text=extra_text)

    explicit_id = event.get("target_task_id") or (argument if argument and _ID_RE.fullmatch(argument) else "")
    if explicit_id:
        rows = work_items.candidates(db, event, thread, explicit_id, include_inspections=True, project_id=project_id)
        if len(rows) != 1:
            return RecoveryDecision(
                outcome="clarify", reason_code="explicit_target_not_found", target_kind="none",
                project_id=project_id,
                clarification_prompt="未找到指定编号的可访问任务，请确认任务编号或项目范围。",
            )
        return _task_stage_decision(rows[0], extra_text=extra_text)

    # Step 3: active draft in current thread.
    if gated and previous_draft and previous_draft.get("status") == "draft":
        return RecoveryDecision(
            outcome="resolved",
            reason_code="active_draft_in_thread",
            target_kind="draft",
            project_id=project_id,
            stage="draft",
            allowed_action="reshow_draft" if not argument else "update_draft",
        )

    # Step 4: candidates in current thread (or named subject across authorized scope).
    subject = (argument or "").strip()
    if thread or subject:
        rows = (
            work_items.planning_targets(db, event, thread, subject)
            if (thread and not subject)
            else work_items.candidates(db, event, thread, subject, include_inspections=True, project_id=project_id)
        )
        local_rows = [r for r in rows if thread and r["thread_id"] == thread["id"]] if thread and not subject else rows
        if len(local_rows) == 1:
            return _task_stage_decision(local_rows[0], extra_text=extra_text, named_resume=bool(subject))
        if len(local_rows) > 1:
            return RecoveryDecision(
                outcome="choose",
                reason_code="multiple_targets_in_thread",
                target_kind="task",
                project_id=project_id,
                stage="multiple",
                requires_selection=True,
                candidates=tuple(local_rows[:5]),
                clarification_prompt=work_items.choices(local_rows),
            )

    # Step 5: thread missing or empty, but authorized project_id is present -> check project-scoped tasks.
    if project_id:
        proj_rows = db.execute(
            "SELECT t.id,t.title,t.status,t.cancel_requested,k.thread_id,l.work_id,w.goal,t.actor,t.project_id "
            "FROM tasks t JOIN tickets k ON k.id=t.id JOIN work_tickets l ON l.ticket_id=t.id "
            "JOIN work_items w ON w.id=l.work_id "
            "WHERE t.project_id=? AND t.repository=? AND t.actor=? "
            "ORDER BY t.created_at DESC, t.id DESC LIMIT 20",
            (project_id, event["repository"], event["actor"]),
        ).fetchall()
        seen_works: dict[str, dict] = {}
        for r in proj_rows:
            seen_works.setdefault(r["work_id"], dict(r))
        deduped = list(seen_works.values())
        if len(deduped) == 1:
            return _task_stage_decision(deduped[0], extra_text=extra_text, cross_thread=True)
        if len(deduped) > 1:
            return RecoveryDecision(
                outcome="choose",
                reason_code="multiple_targets_in_project",
                target_kind="task",
                project_id=project_id,
                stage="multiple",
                requires_selection=True,
                candidates=tuple(deduped[:5]),
                clarification_prompt=work_items.choices(deduped),
            )

    # Step 6 & 7: no project and no explicit target, or no candidates found.
    return RecoveryDecision(
        outcome="clarify",
        reason_code="no_target",
        target_kind="none",
        project_id=project_id,
        allowed_action="clarify",
        clarification_prompt="要继续哪项任务？请提供任务名称或编号，也可以回到原对话继续。",
    )
