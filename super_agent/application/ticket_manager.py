"""Ticket lifecycle: cancellation, bounded retry, recovery, Thread anchor writeback, and finalization."""
import json
import uuid
from ..config import Config
from ..domain.clock import now
from ..domain.errors import UserError

from ..ports.repositories import Repository


class TicketManager:
    def __init__(self, store: Repository, config: Config):
        self.store, self.config = store, config

    def cancel(self, task_id):
        with self.store.tx() as db:
            row = db.execute("SELECT status,cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["status"] == "cancelled" or row["cancel_requested"]:
                return {"ok": True}
            if row["status"] not in ("queued", "running"):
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
            "UPDATE tasks SET status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,"
            "cancel_requested=1,updated_at=? WHERE id=? AND status IN ('queued','running') "
            "AND cancel_requested=0 RETURNING status", (stamp, task_id),
        ).fetchone()
        if row is None:
            return False
        if row["status"] == "cancelled":
            db.execute("UPDATE tickets SET status='cancelled',updated_at=? WHERE id=?", (stamp, task_id))
        store.log(db, task_id, "Human cancellation requested; future execution is blocked.", "warning")
        return True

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
            db.execute("UPDATE tasks SET status='queued',cancel_requested=0,result=NULL,error=NULL,workspace=NULL,updated_at=? WHERE id=?", (now(), task_id))
            stamp = now()
            db.execute("UPDATE tickets SET status='queued',updated_at=? WHERE id=?", (stamp, task_id))
            db.execute("UPDATE threads SET status='active',updated_at=? WHERE id=(SELECT thread_id FROM tickets WHERE id=?)", (stamp, task_id))
            self.store.log(db, task_id, "Human requested a new execution attempt.")
        return {"ok": True}

    def recover(self):
        with self.store.tx() as db:
            for row in db.execute("SELECT * FROM tasks WHERE status IN ('running','queued')").fetchall():
                if row["cancel_requested"]:
                    state, error = "cancelled", None
                elif row["repository"] != self.config.repository or row["actor"] not in self.config.allowed_actors:
                    state, error = "failed", "authorization changed while offline"
                elif row["attempt"] >= self.config.max_attempts:
                    state, error = "failed", "maximum attempts reached during recovery"
                else:
                    state, error = "queued", None
                if row["status"] == "running" or state != "queued":
                    stamp = now()
                    db.execute("UPDATE tasks SET status=?,error=?,updated_at=? WHERE id=?", (state, error, stamp, row["id"]))
                    db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (state, stamp, row["id"]))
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

    def finish(self, task_id, status, result=None, error=None, workspace=None):
        with self.store.tx() as db:
            self.store.lock_task(db, task_id)
            row = db.execute(
                "SELECT t.*,e.decision FROM tasks t JOIN events e ON e.id=t.event_id WHERE t.id=?",
                (task_id,),
            ).fetchone()
            if row is None or row["status"] != "running":
                return
            if row["cancel_requested"]:
                status, result, error = "cancelled", None, None
            elif status == "ready_for_review" and row["decision"] == "inspect":
                status = "inspection_completed"
            stamp = now()
            db.execute("UPDATE tasks SET status=?,result=?,error=?,workspace=?,updated_at=? WHERE id=?", (status, result, error, workspace, stamp, task_id))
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

            assignment = db.execute("SELECT id FROM assignments WHERE ticket_id=? AND status='running' ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
            if assignment:
                assignment_status = "succeeded" if status in ("ready_for_review", "inspection_completed") else status
                db.execute(
                    "UPDATE assignments SET status=?,ended_at=?,heartbeat_at=?,error=?,worktree_branch=COALESCE(?,worktree_branch),session_id=COALESCE(?,session_id) WHERE id=?",
                    (assignment_status, stamp, stamp, error, branch, conv_id, assignment["id"]),
                )
                db.execute("UPDATE assignment_attempts SET status=?,ended_at=?,error=? WHERE assignment_id=? AND status='running'",
                           (assignment_status, stamp, error, assignment["id"]))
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
                        "UPDATE threads SET status=?, last_worktree=COALESCE(?,last_worktree), "
                        "last_branch=COALESCE(?,last_branch), last_conversation_id=COALESCE(?,last_conversation_id), "
                        "last_snapshot_id=COALESCE(?,last_snapshot_id), updated_at=? WHERE id=?",
                        (next_thread_status, worktree, branch, conv_id, snapshot_id, stamp, thread_id),
                    )
                else:
                    db.execute("UPDATE threads SET status=?, updated_at=? WHERE id=?", (next_thread_status, stamp, thread_id))

            if workspace:
                artifact_uri = result_obj.get("artifact")
                artifact_sha = result_obj.get("sha256")
                if artifact_uri:
                    db.execute(
                        "INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) VALUES(?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, task_id, assignment["id"] if assignment else None, artifact_uri, artifact_sha, "execution-report", stamp),
                    )
            if snapshot_uri:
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
                    try:
                        existing_mem = db.execute(
                            "SELECT id FROM memory_entries WHERE source_ticket_id=? LIMIT 1",
                            (task_id,),
                        ).fetchone()
                        if not existing_mem:
                            db.execute(
                                "INSERT INTO memory_entries("
                                "id,repository,kind,title,content,tags,source_ticket_id,source_thread_id,status,created_at,updated_at"
                                ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    uuid.uuid4().hex,
                                    row["repository"],
                                    "ticket_summary",
                                    str(row["title"] or "Task summary")[:200],
                                    mem_content,
                                    "auto-candidate",
                                    task_id,
                                    thread_id,
                                    "pending_review",
                                    stamp,
                                    stamp,
                                ),
                            )
                    except Exception:
                        pass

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
            db.execute(
                "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                (uuid.uuid4().hex, "ticket.status_changed", task_id, json.dumps(outbox_payload, ensure_ascii=False), "pending", stamp),
            )
        return status
