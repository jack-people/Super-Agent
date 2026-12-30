"""Ticket lifecycle: cancellation, bounded retry, recovery, Thread anchor writeback, and finalization."""
from ..infrastructure import journal
from ..infrastructure.traffic import bind_project
import json
import uuid
from contextlib import nullcontext
from ..domain.mandates import verify_mandate
from .projects import verify_project_binding
from ..config import Config
from ..domain.clock import now
from ..domain.errors import UserError

from ..ports.repositories import Repository
from .progress_evidence import classify_progress_evidence, evidence_signature


class TicketManager:
    def __init__(self, store: Repository, config: Config):
        self.store, self.config = store, config

    def cancel(self, task_id):
        with self.store.tx() as db:
            row = db.execute("SELECT status,cancel_requested,project_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            bind_project(row["project_id"])
            if row["status"] == "cancelled" or row["cancel_requested"]:
                return {"ok": True}
            if row["status"] not in ("queued", "running", "paused", "pausing"):
                raise UserError("only queued or running tasks can be cancelled")
            if not self.request_cancel(db, self.store, task_id):
                current = db.execute("SELECT cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not current or not current["cancel_requested"]:
                    raise UserError("only queued or running tasks can be cancelled")
        return {"ok": True}

    @staticmethod
    def request_cancel(db, store, task_id):
        stamp = now()
        row = db.execute(
            "UPDATE tasks SET status=CASE WHEN status IN ('queued','paused') THEN 'cancelled' ELSE status END,"
            "current_assignment_id=CASE WHEN status IN ('queued','paused') THEN NULL ELSE current_assignment_id END,"
            "cancel_requested=1,updated_at=? WHERE id=? AND status IN ('queued','running','paused','pausing') "
            "AND cancel_requested=0 RETURNING status", (stamp, task_id),
        ).fetchone()
        if row is None:
            return False
        db.execute("DELETE FROM task_pauses WHERE ticket_id=?", (task_id,))
        if row["status"] == "cancelled":
            db.execute("UPDATE threads SET status='cancelled',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task_id))
            db.execute("UPDATE tickets SET status='cancelled',updated_at=? WHERE id=?", (stamp, task_id))
        store.log(db, task_id, "Human cancellation requested; future execution is blocked.", "warning")
        return True

    def control(self, task_id, action, *, transaction=None, confirmation=None, feedback=None):
        """Pause at a safe boundary. A completed command is never rerun on release."""
        with (nullcontext(transaction) if transaction is not None else self.store.tx()) as db:
            self.store.lock_task(db, task_id)
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise KeyError(task_id)
            if task["repository"] != self.config.repository or task["actor"] not in self.config.allowed_actors:
                raise UserError("任务授权已变更。")
            bind_project(task["project_id"])
            if task["cancel_requested"]:
                raise UserError("已取消或正在取消，无法暂停或恢复。")
            status = task["status"]
            stamp = now()
            if action == "pause":
                if status in ("pausing", "paused"):
                    return {"ok": True, "status": status}
                if status not in ("queued", "running"):
                    raise UserError("只能暂停排队或运行中的任务。")
                state = "paused" if status == "queued" else "pausing"
            elif action == "resume":
                if status != "paused":
                    raise UserError("请等任务进入已暂停状态后再恢复。")
                mandate = db.execute("SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                                     (task_id,)).fetchone()
                check = verify_mandate(dict(mandate) if mandate else None, repository=self.config.repository,
                                       executor_mode=self.config.executor_mode)
                if not check.valid:
                    raise UserError("执行授权失效，无法恢复。")
                proj_ok, _ = verify_project_binding(db, dict(task))
                if not proj_ok:
                    raise UserError("项目绑定或访问权限已变更，无法恢复。")
                hold = db.execute("SELECT * FROM task_pauses WHERE ticket_id=?", (task_id,)).fetchone()
                if hold and hold["outcome"] == "flow_confirmation":
                    checkpoint = json.loads(task["result"] or "{}")
                    expected = checkpoint.get("flow_confirmation")
                    if not expected or confirmation != expected:
                        raise UserError("请在任务详情核对当前步骤并确认继续。")
                    if feedback is not None:
                        if not checkpoint.get("remaining"):
                            raise UserError("已达到返修上限。")
                        if not isinstance(feedback, str) or not feedback.strip() or len(feedback) > 2000:
                            raise UserError("请填写 1–2000 字的返修意见。")
                        checkpoint["feedback"] = feedback.strip()
                        db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(checkpoint), task_id))
                    db.execute("UPDATE task_pauses SET outcome='queued' WHERE ticket_id=?", (task_id,))
                    hold = dict(hold, outcome="queued")
                elif confirmation is not None or feedback is not None:
                    raise UserError("待确认步骤已变化，请刷新任务。")
                if not hold and task["attempt"] >= self.config.max_attempts:
                    raise UserError("执行次数已达上限，请确认后重新发起任务。")
                if hold and hold["outcome"] != "queued":
                    # Resume finalization from the persisted result, without invoking an
                    # executor. This is a trusted management release, not a Worker
                    # completion: only a paused task may be released this way.
                    released = self.finish_managed(
                        task_id, hold["outcome"], task["result"], task["error"],
                        task["workspace"], transaction=db, allowed_states=("paused",),
                    )
                    return {"ok": True, "status": released}
                state = "queued"
            else:
                raise UserError("未知的任务控制指令。")
            # A running assignment keeps ownership through `pausing`: its held
            # completion must still be attributable, and a late worker with a
            # cleared owner must not be able to finish the task.
            owner_expr = "current_assignment_id" if action == "pause" and state == "pausing" else "NULL"
            db.execute(
                f"UPDATE tasks SET status=?,current_assignment_id={owner_expr},updated_at=? WHERE id=?",
                (state, stamp, task_id),
            )
            db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (state, stamp, task_id))
            db.execute("UPDATE threads SET status=?,updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)",
                       ("active" if state == "queued" else state, stamp, task_id))
            operation = ("rework" if feedback is not None else "confirm") if confirmation else action
            self.store.log(db, task_id, f"Human {operation}: {state}.")
            return {"ok": True, "status": state}

    def retry(self, task_id):
        with self.store.tx() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["status"] != "failed":
                raise UserError("only failed tasks can be retried; cancelled tasks require a new request")
            if row["attempt"] >= self.config.max_attempts:
                raise UserError("maximum attempts reached")
            if row["repository"] != self.config.repository or row["actor"] not in self.config.allowed_actors:
                raise UserError("task authorization no longer holds")
            if row["project_id"]:
                from ..infrastructure.projects import active_for_admission
                if not active_for_admission(db, self.store.backend, row["project_id"]):
                    raise UserError("项目已删除，无法重试。")
            if row["actor"].startswith("v1:") and not verify_project_binding(db, dict(row))[0]:
                raise UserError("service authorization no longer holds")
            db.execute("DELETE FROM task_pauses WHERE ticket_id=?", (task_id,))
            db.execute("UPDATE tasks SET status='queued',cancel_requested=0,result=NULL,error=NULL,workspace=NULL,"
                       "current_assignment_id=NULL,updated_at=? WHERE id=?", (now(), task_id))
            stamp = now()
            db.execute("UPDATE tickets SET status='queued',updated_at=? WHERE id=?", (stamp, task_id))
            db.execute("UPDATE threads SET status='active',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task_id))
            self.store.log(db, task_id, "Human requested a new execution attempt.")
        return {"ok": True}

    def recover(self):
        with self.store.tx() as db:
            lock = " FOR UPDATE SKIP LOCKED" if self.store.backend == "postgresql" else ""
            for row in db.execute("SELECT * FROM tasks WHERE status IN ('running','queued','pausing')" + lock).fetchall():
                # Only the watchdog may expire independently running workers on startup.
                if row["repository"] != self.config.repository:
                    continue
                if row["current_assignment_id"] and db.execute(
                        "SELECT 1 FROM assignments WHERE id=? AND lease_until_ms IS NOT NULL",
                        (row["current_assignment_id"],)).fetchone():
                    continue
                if row["cancel_requested"]:
                    state, error = "cancelled", None
                elif row["status"] == "pausing":
                    state, error = "paused", "暂停期间服务中断，未确认的执行结果不会标为成功。"
                    db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq) VALUES(?,?,?) "
                               "ON CONFLICT DO NOTHING", (row["id"], "failed", 0))
                elif row["repository"] != self.config.repository or row["actor"] not in self.config.allowed_actors:
                    state, error = "failed", "authorization changed while offline"
                elif row["attempt"] >= self.config.max_attempts and not db.execute(
                    "SELECT 1 FROM task_pauses WHERE ticket_id=?", (row["id"],)
                ).fetchone():
                    state, error = "failed", "maximum attempts reached during recovery"
                else:
                    state, error = "queued", None
                if row["status"] == "running" or state != "queued":
                    stamp = now()
                    if state == "queued" and row["status"] == "running":
                        # The interrupted assignment's subscription cursor is the
                        # last event that worker durably consumed. Persist it so
                        # the next claim can deliver any follow-up emitted while
                        # that subscription was still active; a fresh
                        # subscription otherwise starts at the thread tail and
                        # silently drops the amendment.
                        cursor_row = db.execute(
                            "SELECT MAX(s.last_event_seq) AS seq FROM subscriptions s "
                            "JOIN assignments a ON a.id=s.assignment_id "
                            "WHERE a.ticket_id=? AND a.status='running'", (row["id"],)
                        ).fetchone()
                        cursor_seq = int((cursor_row["seq"] if cursor_row else 0) or 0)
                        db.execute(
                            "INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) VALUES(?,?,?,?) "
                            "ON CONFLICT(ticket_id) DO NOTHING",
                            (row["id"], "recovery", cursor_seq, 0),
                        )
                    db.execute("UPDATE tasks SET status=?,error=?,current_assignment_id=NULL,updated_at=? WHERE id=?",
                               (state, error, stamp, row["id"]))
                    db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (state, stamp, row["id"]))
                    if state == "paused":
                        db.execute("UPDATE threads SET status=?,updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)",
                                   (state, stamp, row["id"]))
                    db.execute("UPDATE assignments SET status='interrupted',ended_at=?,error='process restarted' WHERE ticket_id=? AND status='running'", (stamp, row["id"]))
                    db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id IN (SELECT id FROM assignments WHERE ticket_id=?)", (row["id"],))
                    db.execute("UPDATE assignment_attempts SET status='interrupted',ended_at=?,error='process restarted' WHERE assignment_id IN (SELECT id FROM assignments WHERE ticket_id=?) AND status='running'", (stamp, row["id"]))
                    self.store.log(db, row["id"], f"Startup recovery: {state}; interrupted attempts are never marked successful.", "warning")
                    if state == "failed":
                        db.execute(
                            "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                            (
                                uuid.uuid4().hex,
                                "ticket.status_changed",
                                row["id"],
                                json.dumps({
                                    "ticket_id": row["id"],
                                    "status": "failed",
                                    "attempt": row["attempt"],
                                    "max_attempts": self.config.max_attempts,
                                    "error": error,
                                    "repository": row["repository"],
                                    "actor": row["actor"],
                                    "title": row["title"],
                                }, ensure_ascii=False),
                                "pending",
                                stamp,
                            ),
                        )

    def _audit_rejected_finish(self, db, task_id, assignment_id, reason, task_status):
        """Record a redacted audit line for a completion that cannot own the task."""
        short = str(assignment_id or "unknown")[:12]
        try:
            self.store.log(
                db, task_id,
                f"Ignored completion from assignment {short} ({reason}); task status remains {task_status}.",
                "warning",
            )
        except Exception:
            pass

    @staticmethod
    def _has_assignment_id(assignment_id) -> bool:
        return assignment_id is not None and bool(str(assignment_id).strip())

    def finish(self, task_id, status, result=None, error=None, workspace=None, *,
               cursor_seq=0, stage=0, assignment_id=None):
        """Ordinary Worker completion, bound to the id returned by claim()."""
        if not self._has_assignment_id(assignment_id):
            return None
        return self._finalize(
            task_id, status, result, error, workspace, cursor_seq=cursor_seq, stage=stage,
            assignment_id=str(assignment_id).strip(), trusted=False,
        )

    def finish_managed(self, task_id, status, result=None, error=None, workspace=None, *,
                       transaction=None, cursor_seq=0, stage=0, allowed_states=None):
        """Explicit trusted completion (pause release / administrative callers).

        Callers must be trusted code and may narrow ``allowed_states``. This
        interface deliberately has no assignment id: executor callbacks must
        use :meth:`finish` with the claimed assignment instead. A management
        caller cannot re-label a historical assignment as the current owner.
        """
        states = tuple(allowed_states) if allowed_states else ("paused", "pausing", "running")
        return self._finalize(
            task_id, status, result, error, workspace, transaction=transaction,
            cursor_seq=cursor_seq, stage=stage, assignment_id=None,
            trusted=True, allowed_states=states,
        )

    def _finalize(self, task_id, status, result=None, error=None, workspace=None, *,
                  transaction=None, cursor_seq=0, stage=0, assignment_id=None,
                  trusted=False, allowed_states=None):
        releasing = transaction is not None
        with (nullcontext(transaction) if releasing else self.store.tx()) as db:
            self.store.lock_task(db, task_id)
            row = db.execute(
                "SELECT t.*,e.decision FROM tasks t JOIN events e ON e.id=t.event_id WHERE t.id=?",
                (task_id,),
            ).fetchone()
            states = tuple(allowed_states) if allowed_states else (
                ("paused",) if releasing else ("running", "pausing")
            )
            if row is None or row["status"] not in states:
                if row is not None and assignment_id:
                    self._audit_rejected_finish(db, task_id, assignment_id, "task_not_active", row["status"])
                return
            current_assignment = str(row["current_assignment_id"] or "") if "current_assignment_id" in row.keys() else ""
            owned = None
            if assignment_id:
                owned = db.execute(
                    "SELECT id,status FROM assignments WHERE id=? AND ticket_id=?",
                    (assignment_id, task_id),
                ).fetchone()
                if owned is None:
                    self._audit_rejected_finish(db, task_id, assignment_id, "unknown_assignment", row["status"])
                    return
            if not trusted:
                # Every active dispatch must be settled by its own claimed id.
                # The check runs under lock_task, in the same transaction that
                # writes the terminal state; no caller-supplied flag, thread
                # marker or exception text can substitute for this identity.
                if not current_assignment or current_assignment != assignment_id:
                    reason = "owner_cleared" if not current_assignment else "stale_assignment"
                    self._audit_rejected_finish(db, task_id, assignment_id, reason, row["status"])
                    return
                if owned["status"] != "running":
                    self._audit_rejected_finish(db, task_id, assignment_id, "assignment_not_running", row["status"])
                    return
                from ..infrastructure import execution_lease
                if not execution_lease.owns(db, self.store, task_id, assignment_id):
                    self._audit_rejected_finish(db, task_id, assignment_id, "execution_lease_lost", row["status"])
                    return
                if execution_lease.current() and workspace and workspace != row["workspace"]:
                    self._audit_rejected_finish(db, task_id, assignment_id, "workspace_mismatch", row["status"])
                    return
                if execution_lease.current() or (self.config.context_management_enabled and (
                        status == "flow_confirmation" or stage == -1)):
                    execution_lease.release_context(db, task_id, assignment_id)
            if row["cancel_requested"]:
                status, result, error = "cancelled", None, None
            elif row["actor"].startswith("v1:") and (
                    row["actor"] not in self.config.allowed_actors or not verify_project_binding(db, dict(row))[0]):
                status, result, error = "failed", None, "client_access_revoked"
            elif status == "flow_confirmation":
                db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) VALUES(?,?,?,?)",
                           (task_id, status, cursor_seq, stage))
                status = "paused"
            elif row["status"] == "pausing":
                # A pending amendment needs a continuation wave from the saved
                # worktree. This branch must precede the final review checks:
                # a pausing task has not completed yet, so its project binding
                # is verified when the held outcome is released.
                if status == "ready_for_review" and db.execute(
                    "SELECT 1 FROM events e JOIN thread_events te ON te.event_id=e.id "
                    "WHERE e.task_id=? AND e.decision='continued' AND te.seq>? LIMIT 1", (task_id, cursor_seq)
                ).fetchone():
                    status = "queued"
                db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) VALUES(?,?,?,?)",
                           (task_id, status, cursor_seq, stage))
                status = "paused"
            elif status == "ready_for_review" and row["decision"] == "inspect":
                status = "inspection_completed"
            elif status in ("ready_for_review", "accepted"):
                proj_ok, proj_reason = verify_project_binding(db, dict(row))
                if not proj_ok:
                    status, result, error = "failed", None, f"Project binding check failed: {proj_reason}"
            stamp = now()
            db.execute("UPDATE tasks SET status=?,result=?,error=?,workspace=?,current_assignment_id=NULL,updated_at=? WHERE id=?",
                       (status, result, error, workspace, stamp, task_id))
            db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (status, stamp, task_id))

            result_obj = {}
            try:
                parsed = json.loads(result) if result else {}
                if isinstance(parsed, dict):
                    result_obj = parsed
            except (ValueError, TypeError):
                result_obj = {}

            worktree = result_obj.get("worktree")
            branch = result_obj.get("branch")
            conv_id = result_obj.get("conversation_id")
            snapshot_id = result_obj.get("snapshot_id")
            snapshot_uri = result_obj.get("snapshot_uri")
            snapshot_sha = result_obj.get("snapshot_sha256")

            if releasing:
                db.execute("DELETE FROM task_pauses WHERE ticket_id=?", (task_id,))
            prior_state = "paused" if releasing else "running"
            if assignment_id:
                # The caller's assignment was verified above; never re-resolve to
                # whichever assignment happens to be newest.
                assignment = {"id": assignment_id}
            else:
                assignment = db.execute(
                    "SELECT id FROM assignments WHERE ticket_id=? AND status=? ORDER BY created_at DESC,id DESC LIMIT 1",
                    (task_id, prior_state)).fetchone()
            if assignment:
                assignment_status = "succeeded" if status in ("ready_for_review", "inspection_completed") else status
                # Phase 4: record verifiable progress distinct from liveness/output.
                evidence = classify_progress_evidence(
                    result_obj,
                    row["decision"] if "decision" in row.keys() else None,
                    error=error,
                    block_reason=result_obj.get("block_reason"),
                )
                signature = evidence_signature(evidence)
                prior_evidence = db.execute(
                    "SELECT progress_evidence FROM assignments WHERE ticket_id=? AND id<>? AND progress_evidence IS NOT NULL "
                    "ORDER BY created_at DESC,id DESC",
                    (task_id, assignment["id"]),
                ).fetchall()
                repeat = 0
                for prior in prior_evidence:
                    try:
                        prior_obj = json.loads(prior["progress_evidence"])
                    except (ValueError, TypeError):
                        break
                    if not isinstance(prior_obj, dict) or evidence_signature(prior_obj) != signature:
                        break
                    repeat += 1
                evidence["repeat_count"] = repeat
                if status in ("failed", "blocked", "rejected") and "rsi" in self.config.consumer_jobs:
                    try:
                        from ..rsi.diagnostics import settlement
                        evidence["rsi"] = settlement(result_obj, error)
                    except Exception:
                        # Preserve the original settlement even if diagnostic data is malformed.
                        pass
                effective_at = stamp if evidence["effective"] else None
                db.execute(
                    "UPDATE assignments SET status=?,ended_at=?,heartbeat_at=?,error=?,"
                    "worktree_branch=COALESCE(?,worktree_branch),session_id=COALESCE(?,session_id),"
                    "progress_evidence=?,effective_progress_at=COALESCE(?,effective_progress_at) WHERE id=?",
                    (assignment_status, stamp, stamp, error, branch, conv_id,
                     json.dumps(evidence, ensure_ascii=False), effective_at, assignment["id"]),
                )
                if assignment_status == "succeeded" and result_obj.get("delivery_archive") and not worktree:
                    db.execute("UPDATE worker_worktrees SET state='retained',updated_at=? "
                               "WHERE assignment_id=? AND task_id=? AND state='registered'",
                               (stamp, assignment["id"], task_id))
                db.execute("UPDATE assignment_attempts SET status=?,ended_at=?,error=? WHERE assignment_id=? AND status=?",
                           (assignment_status, stamp, error, assignment["id"], prior_state))
                db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (assignment["id"],))

            ticket_row = db.execute("SELECT thread_id FROM tickets WHERE id=?", (task_id,)).fetchone()
            thread_id = ticket_row["thread_id"] if ticket_row else None
            thread_key = None
            if thread_id:
                th_row = db.execute("SELECT external_key FROM threads WHERE id=?", (thread_id,)).fetchone()
                thread_key = th_row["external_key"] if th_row else None
                next_thread_status = "awaiting_review" if status == "ready_for_review" else ("active" if status == "queued" else status)
                if status == "ready_for_review":
                    db.execute(
                        "UPDATE threads SET status=?, last_worktree=CASE WHEN ?=1 THEN NULL ELSE COALESCE(?,last_worktree) END, "
                        "last_branch=CASE WHEN ?=1 THEN NULL ELSE COALESCE(?,last_branch) END, "
                        "last_conversation_id=COALESCE(?,last_conversation_id), "
                        "last_snapshot_id=COALESCE(?,last_snapshot_id), updated_at=? WHERE id=?",
                        (next_thread_status, int(bool(result_obj.get("delivery_archive"))), worktree,
                         int(bool(result_obj.get("delivery_archive"))), branch, conv_id, snapshot_id, stamp, thread_id),
                    )
                else:
                    db.execute("UPDATE threads SET status=?, updated_at=? WHERE id=?", (next_thread_status, stamp, thread_id))

            if workspace and not releasing:
                artifact_uri = result_obj.get("artifact")
                artifact_sha = result_obj.get("sha256")
                if artifact_uri:
                    db.execute(
                        "INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) VALUES(?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, assignment["id"] if assignment else None, artifact_uri, artifact_sha, "execution-report", stamp),
                    )
            if snapshot_uri and not releasing:
                db.execute(
                    "INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) VALUES(?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, task_id, assignment["id"] if assignment else None, snapshot_uri, snapshot_sha, "workspace-snapshot", stamp),
                )

            if status == "ready_for_review" and getattr(self.config, "memory_enabled", True):
                summary_text = str(result_obj.get("summary") or "").strip()
                if summary_text:
                    changed = result_obj.get("changed_files") or []
                    changed_note = f" Changed files: {', '.join(str(c) for c in changed[:10])}." if changed else ""
                    mem_content = f"Ticket {task_id}: {summary_text}{changed_note}".strip()[:4000]
                    db.execute("SAVEPOINT ticket_memory")
                    try:
                        self.store.propose_ticket_memory(
                            db, task_id=task_id, thread_id=thread_id, repository=row["repository"],
                            project_id=row["project_id"] or None, title=str(row["title"] or "Task summary"),
                            content=mem_content)
                    except Exception:
                        # A failed optional proposal must not leave partial provenance
                        # or abort the enclosing ticket transaction on PostgreSQL.
                        db.execute("ROLLBACK TO SAVEPOINT ticket_memory")
                    finally:
                        db.execute("RELEASE SAVEPOINT ticket_memory")

            self.store.log(db, task_id, f"Attempt ended: {status}" + (f"; {error}" if error else ""), "error" if status == "failed" else "info")
            outbox_payload = {
                "ticket_id": task_id,
                "thread_id": thread_id,
                "thread_key": thread_key,
                "status": status,
                "attempt": row["attempt"],
                "max_attempts": self.config.max_attempts,
                "repository": row["repository"],
                "actor": row["actor"],
                "title": row["title"],
                "summary": result_obj.get("summary"),
                "error": error,
                "block_reason": result_obj.get("block_reason"),
                "branch": branch,
                "worktree": worktree,
                "changed_files": result_obj.get("changed_files"),
                "conversation_id": conv_id,
                "artifact": result_obj.get("artifact"),
                "sha256": result_obj.get("sha256"),
                "mode": result_obj.get("mode"),
            }
            outbound = uuid.uuid4().hex
            db.execute(
                "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                (outbound, "ticket.status_changed", task_id, json.dumps(outbox_payload, ensure_ascii=False), "pending", stamp),
            )
            scope = journal.task_scope(db, self.store, task_id, assignment_id, row["attempt"])
            outcome, _ = scope.event(db, "execution." + status, outbound,
                                     {"result": result_obj, "error": error, "attempt": row["attempt"]})
            scope.event(db, "outbox.queued", outbound, parent=outcome)
        return status
