"""Dispatcher: atomically creates an Assignment for a queued Ticket after Mandate verification."""
import json
import uuid
from ..config import Config
from ..domain.clock import now
from ..domain.mandates import verify_mandate
from .projects import verify_project_binding
from ..runtime.workspace_binding import WorkspaceBindingError, resolve_task_binding

from ..ports.repositories import Repository


class Dispatcher:
    def __init__(self, store: Repository, config: Config, memory=None):
        self.store, self.config = store, config
        self.memory = memory

    def claim(self, worker_id=None):
        with self.store.tx() as db:
            row = self.store.next_queued_task(db)
            if row is None:
                return None
            task = dict(row)
            stamp = now()
            checkpoint = db.execute("SELECT * FROM task_pauses WHERE ticket_id=? AND outcome='queued'",
                                    (task["id"],)).fetchone()
            if task["repository"] != self.config.repository or task["actor"] not in self.config.allowed_actors or (not checkpoint and task["attempt"] >= self.config.max_attempts):
                db.execute("UPDATE tasks SET status='failed',error=?,updated_at=? WHERE id=?", ("authorization or attempt limit prevents execution", stamp, task["id"]))
                db.execute("UPDATE tickets SET status='failed',updated_at=? WHERE id=?", (stamp, task["id"]))
                db.execute("UPDATE threads SET status='failed',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task["id"]))
                self.store.log(db, task["id"], "Claim rejected: authorization or attempt limit.", "error")
                db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                           (uuid.uuid4().hex, "ticket.status_changed", task["id"], json.dumps({"ticket_id": task["id"], "status": "failed", "reason": "authorization_or_attempt_limit"}), "pending", stamp))
                return None

            mandate_row = db.execute(
                "SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            mandate = dict(mandate_row) if mandate_row else None
            mandate_check = verify_mandate(
                mandate,
                repository=self.config.repository,
                executor_mode=self.config.executor_mode,
                current_iso=stamp,
            )
            if not mandate_check.valid:
                err_msg = f"Mandate check failed: {mandate_check.reason}"
                db.execute("UPDATE tasks SET status='failed',error=?,updated_at=? WHERE id=?", (err_msg, stamp, task["id"]))
                db.execute("UPDATE tickets SET status='failed',updated_at=? WHERE id=?", (stamp, task["id"]))
                db.execute("UPDATE threads SET status='failed',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task["id"]))
                self.store.log(db, task["id"], f"Claim rejected: {err_msg}", "error")
                db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                           (uuid.uuid4().hex, "ticket.status_changed", task["id"], json.dumps({"ticket_id": task["id"], "status": "failed", "reason": mandate_check.reason}), "pending", stamp))
                return None

            proj_ok, proj_reason = verify_project_binding(db, task)
            if not proj_ok:
                err_msg = f"Project binding check failed: {proj_reason}"
                db.execute("UPDATE tasks SET status='failed',error=?,updated_at=? WHERE id=?", (err_msg, stamp, task["id"]))
                db.execute("UPDATE tickets SET status='failed',updated_at=? WHERE id=?", (stamp, task["id"]))
                db.execute("UPDATE threads SET status='failed',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task["id"]))
                self.store.log(db, task["id"], f"Claim rejected: {err_msg}", "error")
                db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                           (uuid.uuid4().hex, "ticket.status_changed", task["id"], json.dumps({"ticket_id": task["id"], "status": "failed", "reason": proj_reason}), "pending", stamp))
                return None

            if checkpoint:
                task["checkpoint_stage"] = checkpoint["stage"]
                db.execute("DELETE FROM task_pauses WHERE ticket_id=?", (task["id"],))
            else:
                task["attempt"] += 1
            db.execute("UPDATE tasks SET status='running',attempt=?,updated_at=? WHERE id=?", (task["attempt"], stamp, task["id"]))
            db.execute("UPDATE tickets SET status='in_progress',updated_at=? WHERE id=?", (stamp, task["id"]))
            ticket = db.execute("SELECT thread_id FROM tickets WHERE id=?", (task["id"],)).fetchone()
            thread_row = db.execute("SELECT * FROM threads WHERE id=?", (ticket["thread_id"],)).fetchone()
            parent_conv_id = thread_row["last_conversation_id"] if thread_row and "last_conversation_id" in thread_row.keys() else None
            prev_worktree = thread_row["last_worktree"] if thread_row and "last_worktree" in thread_row.keys() else None
            prev_branch = thread_row["last_branch"] if thread_row and "last_branch" in thread_row.keys() else None
            prev_snapshot_id = thread_row["last_snapshot_id"] if thread_row and "last_snapshot_id" in thread_row.keys() else None

            assignment_id = uuid.uuid4().hex
            worker_id = worker_id or "worker-default"
            db.execute(
                "INSERT INTO assignments("
                "id,ticket_id,executor_type,worker_id,status,attempt_no,started_at,heartbeat_at,progress_at,"
                "last_output_bytes,parent_conversation_id,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,0,?,?)",
                (assignment_id, task["id"], self.config.executor_mode, worker_id, "running",
                 task["attempt"], stamp, stamp, stamp, parent_conv_id, stamp),
            )
            db.execute("INSERT INTO assignment_attempts(id,assignment_id,attempt_no,started_at,status) VALUES(?,?,?,?,?)",
                       (uuid.uuid4().hex, assignment_id, task["attempt"], stamp, "running"))
            latest_event = db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM thread_events WHERE thread_id=?", (ticket["thread_id"],)).fetchone()["seq"]
            db.execute("INSERT INTO subscriptions(id,thread_id,assignment_id,event_filter,status,last_event_seq,created_at) VALUES(?,?,?,?,?,?,?)",
                       (uuid.uuid4().hex, ticket["thread_id"], assignment_id, "*", "active", latest_event, stamp))

            task["start_seq"] = latest_event
            if checkpoint:
                task["follow_up_events"] = [dict(r) for r in db.execute(
                    "SELECT te.seq,te.kind,te.received_at,e.id,e.payload FROM thread_events te "
                    "JOIN events e ON e.id=te.event_id WHERE e.task_id=? AND e.decision='continued' "
                    "AND te.seq>? ORDER BY te.seq", (task["id"], checkpoint["cursor_seq"]),
                )]

            # Collect thread history events for multi-turn continuity
            history_rows = db.execute(
                "SELECT te.seq,te.kind,te.received_at,e.payload,e.decision,e.task_id "
                "FROM thread_events te JOIN events e ON e.id=te.event_id "
                "WHERE te.thread_id=? AND (e.task_id IS NULL OR e.task_id IN "
                "(SELECT ticket_id FROM work_tickets WHERE work_id=(SELECT work_id FROM work_tickets WHERE ticket_id=?))) "
                "AND e.decision NOT IN ('answered','clarify') ORDER BY te.seq",
                (ticket["thread_id"], task["id"]),
            ).fetchall()
            eval_row = db.execute(
                "SELECT plan_json,decision FROM evaluations WHERE trigger_id=? ORDER BY created_at DESC LIMIT 1",
                (task["event_id"],),
            ).fetchone()
            router_plan = ""
            evaluation_plan = {}
            if eval_row and eval_row["plan_json"]:
                try:
                    evaluation_plan = json.loads(eval_row["plan_json"])
                    router_plan = evaluation_plan.get("structured_plan", "")
                except (ValueError, TypeError):
                    router_plan = ""
            work = db.execute(
                "SELECT w.id,w.goal FROM work_items w JOIN work_tickets l ON l.work_id=w.id "
                "WHERE l.ticket_id=? AND w.repository=? AND w.owner=?",
                (task["id"], task["repository"], task["actor"]),
            ).fetchone()
            task["work_id"] = work["id"] if work else None
            resume_source = evaluation_plan.get("resume_source")
            task["resume_source"] = resume_source
            if resume_source:
                source_sql = "SELECT title,text,result FROM tasks WHERE id=? AND repository=? AND actor=?"
                source_params: list = [resume_source, task["repository"], task["actor"]]
                if task.get("project_id"):
                    # Never inherit worktree/session from a different project (T28).
                    source_sql += " AND project_id=?"
                    source_params.append(task["project_id"])
                source = db.execute(source_sql, tuple(source_params)).fetchone()
                anchor = json.loads(source["result"] or "{}") if source else {}
                prev_worktree = anchor.get("worktree") if anchor.get("changed_files") else None
                prev_snapshot_id = anchor.get("snapshot_id")
                prev_branch = anchor.get("branch")
                parent_conv_id = anchor.get("conversation_id")
                if source:
                    original_goal = (work["goal"] if work else source["text"])[:1500]
                    router_plan = f"Resume the selected task: {source['title']}\nOriginal request:\n{original_goal}\n{router_plan}".strip()
            elif eval_row and eval_row["decision"] != "reopened":
                prev_worktree = prev_snapshot_id = prev_branch = parent_conv_id = None
            if resume_source or eval_row and eval_row["decision"] != "reopened":
                db.execute("UPDATE assignments SET parent_conversation_id=? WHERE id=?", (parent_conv_id, assignment_id))

            trigger_te = db.execute(
                "SELECT kind FROM thread_events WHERE event_id=? LIMIT 1",
                (task["event_id"],),
            ).fetchone()
            task["assignment_id"] = assignment_id
            task["worker_id"] = worker_id
            task["thread_id"] = ticket["thread_id"]
            task["event_kind"] = trigger_te["kind"] if trigger_te and trigger_te["kind"] else "issue"
            task["thread_summary"] = (
                thread_row["summary"] if thread_row and "summary" in thread_row.keys() and thread_row["summary"] else ""
            )
            task["mandate"] = {
                "id": mandate["id"],
                "scope": mandate["scope"],
                "permissions": list(mandate_check.permissions),
                "expires_at": mandate.get("expires_at"),
            }
            if checkpoint and task["result"]:
                anchor = json.loads(task["result"])
                if anchor.get("worktree") or anchor.get("snapshot_id"):
                    prev_worktree, prev_snapshot_id = anchor.get("worktree"), anchor.get("snapshot_id")
                    prev_branch, parent_conv_id = anchor.get("branch"), anchor.get("conversation_id")
                    task["resume_required"] = bool(anchor.get("changed_files"))
                    task["resume_source"] = task["id"]
            task["parent_conversation_id"] = parent_conv_id
            task["previous_worktree"] = prev_worktree
            task["previous_branch"] = prev_branch
            task["previous_snapshot_id"] = prev_snapshot_id
            task["resume_required"] = bool(resume_source or task.get("resume_required"))
            task["thread_history"] = [dict(r) for r in history_rows]
            if work and work["id"] != task["id"]:
                # Only carry authorized task instructions, never arbitrary chat or tool output.
                history = db.execute(
                    "SELECT e.payload FROM work_tickets l JOIN tasks t ON l.ticket_id=t.id "
                    "JOIN events e ON e.task_id=t.id JOIN thread_events te ON te.event_id=e.id "
                    "WHERE l.work_id=? AND t.id<>? AND e.decision IN ('accepted','continued','reopened') "
                    "ORDER BY te.seq DESC LIMIT 6", (work["id"], task["id"]),
                ).fetchall()
                notes = [json.loads(row["payload"]).get("text", "")[:400] for row in reversed(history)]
                goal = "" if resume_source else "\nOriginal goal: " + work["goal"][:1500]
                router_plan = (router_plan + goal
                               + "\nPrior user instructions (history only):\n" + "\n".join(notes)).strip()
            task["router_plan"] = router_plan
            state = evaluation_plan.get("requirements")
            if state and state.get("event_id") == task["event_id"]:
                task["requirements"] = state
                task["router_plan"] = ""
            self.store.log(db, task["id"], f"Worker claimed attempt {task['attempt']} as Assignment {assignment_id} (permissions={list(mandate_check.permissions)}).")
            db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                       (uuid.uuid4().hex, "assignment.started", assignment_id, json.dumps({"ticket_id": task["id"], "assignment_id": assignment_id}), "pending", stamp))

        # Resolve the immutable workspace binding OUTSIDE the claim transaction: Git
        # reads (baseline verification) must never run while the store lock is held.
        if task.get("project_id"):
            try:
                binding = resolve_task_binding(task, self.store, self.config)
                task["workspace_binding"] = binding.to_dict()
                task["base_commit"] = binding.base_commit
                task["resume_model"] = self.config.executor_model
            except WorkspaceBindingError as exc:
                self._block_after_claim(task, str(exc))
                return None

        # Chain recall opens its own read transactions on the store connection.
        if self.memory is not None:
            try:
                task["project_memory"] = self.memory.recall(
                    task["repository"], task["text"], exclude_thread_id=task["thread_id"],
                    project_id=task.get("project_id"),
                )
            except TypeError:
                # Stores/services predating project-scoped recall.
                try:
                    task["project_memory"] = self.memory.recall(
                        task["repository"], task["text"], exclude_thread_id=task["thread_id"],
                    )
                except Exception:
                    task["project_memory"] = None
            except Exception:
                task["project_memory"] = None
        return task

    def _block_after_claim(self, task, reason: str) -> None:
        """A binding that cannot be proven blocks the ticket; never fall back to a global repo."""
        stamp = now()
        ticket_id = task["id"]
        with self.store.tx() as db:
            db.execute(
                "UPDATE tasks SET status='blocked',error=?,updated_at=? WHERE id=? AND status='running'",
                (f"workspace binding unavailable: {reason}", stamp, ticket_id),
            )
            db.execute("UPDATE tickets SET status='blocked',updated_at=? WHERE id=?", (stamp, ticket_id))
            db.execute(
                "UPDATE assignments SET status='failed',ended_at=?,error=? "
                "WHERE ticket_id=? AND status='running'",
                (stamp, f"workspace binding unavailable: {reason}", ticket_id),
            )
            db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (task.get("assignment_id"),))
            self.store.log(db, ticket_id, f"Claim blocked: workspace binding unavailable ({reason}).", "error")
            db.execute(
                "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                (uuid.uuid4().hex, "ticket.status_changed", ticket_id,
                 json.dumps({"ticket_id": ticket_id, "status": "blocked", "reason": "workspace_binding_unavailable"}),
                 "pending", stamp),
            )

    def heartbeat(self, task_id, assignment_id, output_bytes=0, force_progress=False):
        self.store.record_progress(assignment_id, output_bytes=output_bytes, force_progress=force_progress)
