"""Dispatcher: atomically creates an Assignment for a queued Ticket after Mandate verification."""
from ..infrastructure import execution_lease
import json
import uuid
from ..config import Config
from ..domain.clock import now
from ..domain.mandates import verify_mandate
from .projects import verify_project_binding
from . import step_resume
from ..runtime.workspace_binding import WorkspaceBindingError, resolve_task_binding

from ..ports.repositories import Repository


def _verify_resume_source(db, task, resume_source, auth, target_work_id):
    """Re-verify the server-recorded resume authorization at claim time.

    Never derives authorization from the event payload, snapshot owner block, or
    target ticket number: the source must still match the recorded project,
    binding version, fixed baseline, work item, and snapshot reference.
    """
    if not isinstance(auth, dict):
        return "resume_authorization_missing", None, {}
    if str(auth.get("source_task_id") or "") != str(resume_source):
        return "resume_authorization_mismatch", None, {}
    for key in ("repository", "actor", "project_id"):
        if str(auth.get(key) or "") != str(task.get(key) or ""):
            return "resume_authorization_mismatch", None, {}
    source = db.execute(
        "SELECT id, title, text, result, project_id, binding_version, base_commit, actor, repository "
        "FROM tasks WHERE id=?",
        (resume_source,),
    ).fetchone()
    if source is None:
        return "resume_source_not_found", None, {}
    if (str(source["repository"] or "") != str(task.get("repository") or "")
            or str(source["actor"] or "") != str(task.get("actor") or "")):
        return "resume_source_not_authorized", None, {}
    project_id = str(task.get("project_id") or "")
    if str(source["project_id"] or "") != project_id:
        return "resume_source_project_mismatch", None, {}
    source_base = str(source["base_commit"] or "")
    task_base = str(task.get("base_commit") or "")
    auth_base = str(auth.get("base_commit") or "")
    if project_id:
        task_version = int(task.get("binding_version") or 0)
        if (int(source["binding_version"] or 0) != task_version
                or int(auth.get("binding_version") or 0) != task_version):
            return "resume_source_binding_version_mismatch", None, {}
        if not source_base or source_base != task_base or auth_base != source_base:
            return "resume_source_base_mismatch", None, {}
        access = db.execute(
            "SELECT 1 FROM project_access WHERE project_id=? AND principal=?",
            (project_id, task.get("actor") or ""),
        ).fetchone()
        if not access:
            return "resume_source_access_revoked", None, {}
    elif auth_base != task_base:
        return "resume_source_base_mismatch", None, {}
    if target_work_id:
        linked = db.execute(
            "SELECT 1 FROM work_tickets WHERE ticket_id=? AND work_id=?",
            (resume_source, target_work_id),
        ).fetchone()
        if not linked:
            return "resume_source_work_mismatch", None, {}
    try:
        anchor = json.loads(source["result"] or "{}")
    except (TypeError, ValueError):
        anchor = {}
    if not isinstance(anchor, dict):
        anchor = {}
    auth_snapshot = str(auth.get("snapshot_id") or "")
    auth_digest = str(auth.get("snapshot_sha256") or "")
    current_snapshot = str(anchor.get("snapshot_id") or "")
    current_digest = str(anchor.get("snapshot_sha256") or "")
    if auth_snapshot and current_snapshot != auth_snapshot:
        return "resume_source_snapshot_changed", None, {}
    if auth_digest and current_digest != auth_digest:
        return "resume_source_snapshot_changed", None, {}
    if not current_snapshot and not anchor.get("changed_files"):
        return "resume_source_unrecoverable", None, {}
    return "", source, anchor


class Dispatcher:
    def __init__(self, store: Repository, config: Config, memory=None):
        self.store, self.config = store, config
        self.memory = memory

    def claim(self, worker_id=None):
        session = execution_lease.current()
        if session and (session.worker != worker_id or session.store is not self.store or session.task):
            raise execution_lease.ExecutionLost("invalid worker claim")
        ledger = getattr(self.store, "budget_ledger", None)
        selection = {"repository": self.config.repository, "repo_limit": self.config.worker_repo_limit} if session else {}
        if self.config.cross_node_enabled:
            from ..runtime.cross_node import cross_node_shared_checks, explain_preflight
            if (not session or self.store.backend != "postgresql" or not getattr(ledger, "postgres", False)
                    or not self.config.postgres_budget_ledger_id or ledger.id != self.config.postgres_budget_ledger_id):
                raise execution_lease.ExecutionLost("cross-node claim requires a managed PostgreSQL worker")
            selection["ledger_id"] = ledger.id
            # Do not hold queue locks during Git, storage or ledger probes. A node
            # with a broken mount must leave the ticket available to its peers.
            with self.store.tx(write=False) as db:
                if not self.store.next_queued_task(db, **selection, peek=True):
                    return None
            checks = cross_node_shared_checks(self.config, ledger=ledger)
            blocked = [key for key, item in checks.items() if not item["ok"]]
            if blocked:
                raise execution_lease.ExecutionLost(explain_preflight({"checks": checks, "blocked": blocked}))
        with self.store.tx() as db:
            row = self.store.next_queued_task(db, **selection)
            if row is None:
                return None
            if session and getattr(ledger, "postgres", False):
                ledger.check_policy(db)
            task = dict(row)
            from .rsi_dispatch import claim_allowed
            managed_allowed = claim_allowed(db, self.config, task)
            if session and task.get("project_id") and self.config.worker_worktree_gc:
                event = db.execute("SELECT decision FROM events WHERE id=?", (task["event_id"],)).fetchone()
                task["_inspection"] = bool(event and event["decision"] == "inspect")
            stamp = now()
            checkpoint = db.execute(
                "SELECT * FROM task_pauses WHERE ticket_id=? AND outcome IN ('queued','recovery')",
                (task["id"],)).fetchone()
            # A recovery cursor carries unread follow-up events but is not a
            # paused continuation: the new attempt still consumes an attempt.
            recovery_cursor = checkpoint is not None and checkpoint["outcome"] == "recovery"
            if (not managed_allowed or task["repository"] != self.config.repository
                    or task["actor"] not in self.config.allowed_actors
                    or ((not checkpoint or recovery_cursor)
                        and task["attempt"] >= self.config.max_attempts)):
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

            if checkpoint and not recovery_cursor:
                task["checkpoint_stage"] = checkpoint["stage"]
            else:
                task["attempt"] += 1
            if checkpoint:
                db.execute("DELETE FROM task_pauses WHERE ticket_id=?", (task["id"],))
            assignment_id = uuid.uuid4().hex
            db.execute("UPDATE tasks SET status='running',workspace=NULL,next_retry_at=NULL,attempt=?,current_assignment_id=?,updated_at=? WHERE id=?",
                       (task["attempt"], assignment_id, stamp, task["id"]))
            ticket = db.execute("UPDATE tickets SET status='in_progress',updated_at=? WHERE id=? RETURNING thread_id",
                                (stamp, task["id"])).fetchone()
            thread_row = db.execute("SELECT * FROM threads WHERE id=?", (ticket["thread_id"],)).fetchone()
            parent_conv_id = thread_row["last_conversation_id"] if thread_row and "last_conversation_id" in thread_row.keys() else None
            initial_parent = parent_conv_id
            prev_worktree = thread_row["last_worktree"] if thread_row and "last_worktree" in thread_row.keys() else None
            prev_branch = thread_row["last_branch"] if thread_row and "last_branch" in thread_row.keys() else None
            prev_snapshot_id = thread_row["last_snapshot_id"] if thread_row and "last_snapshot_id" in thread_row.keys() else None

            worker_id = worker_id or "worker-default"
            deadline = None
            if session:
                ms = execution_lease.database_ms(db, self.store.backend)
                stamp = execution_lease.timestamp(ms)
                deadline = ms + session.duration
            db.execute(
                "INSERT INTO assignments("
                "id,ticket_id,executor_type,worker_id,status,attempt_no,started_at,heartbeat_at,progress_at,"
                "last_output_bytes,parent_conversation_id,created_at,lease_until_ms"
                ") VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?)",
                (assignment_id, task["id"], self.config.executor_mode, worker_id, "running",
                 task["attempt"], stamp, stamp, stamp, parent_conv_id, stamp, deadline),
            )
            db.execute("INSERT INTO assignment_attempts(id,assignment_id,attempt_no,started_at,status) VALUES(?,?,?,?,?)",
                       (uuid.uuid4().hex, assignment_id, task["attempt"], stamp, "running"))
            events = db.execute("SELECT COALESCE(MAX(seq),0) AS seq, COUNT(*) AS event_count "
                                "FROM thread_events WHERE thread_id=?", (ticket["thread_id"],)).fetchone()
            latest_event = events["seq"]
            db.execute("INSERT INTO subscriptions(id,thread_id,assignment_id,event_filter,status,last_event_seq,created_at) VALUES(?,?,?,?,?,?,?)",
                       (uuid.uuid4().hex, ticket["thread_id"], assignment_id, "*", "active", latest_event, stamp))

            task["start_seq"] = latest_event
            # A new subscription starts at the current thread tail. Recover
            # unfinished deliveries independently of the previous cursor.
            followups = db.execute(
                "SELECT te.thread_id,te.seq,te.kind,te.received_at,e.id,e.payload,d.kind AS directive_kind,"
                "d.revision FROM thread_events te JOIN events e ON e.id=te.event_id "
                "LEFT JOIN task_directives d ON d.source_id=e.id AND d.task_id=? "
                "WHERE te.thread_id=? AND e.decision='continued' AND "
                "((d.task_id IS NOT NULL AND d.applied_at IS NULL) OR "
                "(e.task_id=? AND te.seq>?)) ORDER BY te.seq",
                (task["id"], ticket["thread_id"], task["id"],
                 checkpoint["cursor_seq"] if checkpoint else latest_event)).fetchall()
            if followups or checkpoint:
                task["follow_up_events"] = [dict(r) for r in followups]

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
            resume_auth = evaluation_plan.get("resume_authorization")
            resume_error = ""
            source_row = None
            source_anchor: dict = {}
            if resume_source:
                resume_error, source_row, source_anchor = _verify_resume_source(
                    db, task, resume_source, resume_auth, work["id"] if work else None,
                )
            task["previous_snapshot_digest"] = ""
            if resume_error:
                task["resume_error"] = resume_error
                task["resume_source"] = None
                prev_worktree = prev_snapshot_id = prev_branch = parent_conv_id = None
            elif resume_source:
                task["resume_source"] = resume_source
                prev_worktree = source_anchor.get("worktree") if source_anchor.get("changed_files") else None
                prev_snapshot_id = source_anchor.get("snapshot_id")
                prev_branch = source_anchor.get("branch")
                parent_conv_id = source_anchor.get("conversation_id")
                task["previous_snapshot_digest"] = str(source_anchor.get("snapshot_sha256") or "")
                original_goal = (work["goal"] if work else source_row["text"])[:1500]
                router_plan = f"Resume the selected task: {source_row['title']}\nOriginal request:\n{original_goal}\n{router_plan}".strip()
            elif task.get("project_id") or (eval_row and eval_row["decision"] != "reopened"):
                # A newly approved revision can reopen the conversation without authorizing
                # a cross-ticket restore. Bound tasks start at their own pinned commit unless
                # a verified resume source above or their own checkpoint below supplies files.
                prev_worktree = prev_snapshot_id = prev_branch = parent_conv_id = None
            if parent_conv_id != initial_parent:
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
            own_anchor = {}
            if checkpoint and task["result"] and not evaluation_plan.get("agent_flow"):
                try:
                    own_anchor = json.loads(task["result"])
                except (TypeError, ValueError):
                    own_anchor = {}
                if not isinstance(own_anchor, dict):
                    own_anchor = {}
                if own_anchor.get("worktree") or own_anchor.get("snapshot_id"):
                    prev_worktree, prev_snapshot_id = own_anchor.get("worktree"), own_anchor.get("snapshot_id")
                    prev_branch, parent_conv_id = own_anchor.get("branch"), own_anchor.get("conversation_id")
                    task["resume_required"] = bool(own_anchor.get("changed_files"))
                else:
                    prev_worktree = prev_snapshot_id = prev_branch = parent_conv_id = None
                task["resume_source"] = task["id"]
                task["previous_snapshot_digest"] = str(own_anchor.get("snapshot_sha256") or "")
            if checkpoint and checkpoint["stage"] == step_resume.RECHECK_STAGE:
                if (not task.get("result") or evaluation_plan.get("agent_flow")
                        or self.config.executor_mode != "direct_model" or not self.config.context_management_enabled
                        or not self.config.executor_review_enabled or not step_resume.claim(db, task, own_anchor)):
                    task["resume_error"] = "invalid_step_recheck"
                # Check out the pinned baseline first. The context restore path
                # below the executor verifies and imports the sealed files once.
                prev_worktree = prev_snapshot_id = prev_branch = parent_conv_id = None
                task["resume_source"] = None
                task["resume_required"] = False
            task["parent_conversation_id"] = parent_conv_id
            task["previous_worktree"] = prev_worktree
            task["previous_branch"] = prev_branch
            task["previous_snapshot_id"] = prev_snapshot_id
            task["resume_required"] = bool(task.get("resume_source") or task.get("resume_required"))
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
            if evaluation_plan.get("agent_flow"):
                task["agent_flow"] = evaluation_plan["agent_flow"]
            if evaluation_plan.get("execution_model"):
                task["execution_model"] = evaluation_plan["execution_model"]
            state = evaluation_plan.get("requirements")
            if evaluation_plan.get("rsi"):
                task["rsi_revision"] = evaluation_plan["rsi"]
            if state and state.get("event_id") == task["event_id"]:
                task["requirements"] = state
                task["router_plan"] = ""
            self.store.log(db, task["id"], f"Worker claimed attempt {task['attempt']} as Assignment {assignment_id} (permissions={list(mandate_check.permissions)}).")
            db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                       (uuid.uuid4().hex, "assignment.started", assignment_id, json.dumps({"ticket_id": task["id"], "assignment_id": assignment_id}), "pending", stamp))

        if session:
            session.start(task["id"], assignment_id)
        # Resolve the immutable workspace binding OUTSIDE the claim transaction: Git
        # reads (baseline verification) must never run while the store lock is held.
        if task.get("resume_error"):
            self._block_after_claim(
                task, f"resume authorization failed: {task['resume_error']}",
                code="resume_authorization_failed", prefix="resume authorization failed",
            )
            return None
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
        # v1 callers have no grant to recall other conversations or their derived memory.
        if self.memory is not None and not task["actor"].startswith("v1:"):
            try:
                task["project_memory"] = self.memory.recall(
                    task["repository"], task["text"], exclude_thread_id=task["thread_id"],
                    project_id=task.get("project_id"),
                    actor=task.get("actor"), task_id=task["id"], claim_event_id=task.get("event_id"),
                    new_thread=events["event_count"] == 1,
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

    def _block_after_claim(self, task, reason: str, *, code: str = "workspace_binding_unavailable",
                           prefix: str = "workspace binding unavailable") -> None:
        """A binding or resume authorization that cannot be proven blocks the ticket."""
        stamp = now()
        ticket_id = task["id"]
        error_text = f"{prefix}: {reason}"
        with self.store.tx() as db:
            if not execution_lease.owns(db, self.store, ticket_id, task["assignment_id"],
                                        worker=task["worker_id"], lock=True):
                return
            changed = db.execute(
                "UPDATE tasks SET status='blocked',error=?,current_assignment_id=NULL,updated_at=? WHERE id=? AND status='running' AND current_assignment_id=?",
                (error_text, stamp, ticket_id, task["assignment_id"]),
            )
            if not changed.rowcount:
                return
            db.execute("UPDATE tickets SET status='blocked',updated_at=? WHERE id=?", (stamp, ticket_id))
            db.execute(
                "UPDATE assignments SET status='failed',ended_at=?,error=? "
                "WHERE id=? AND ticket_id=? AND status='running'",
                (stamp, error_text, task["assignment_id"], ticket_id),
            )
            db.execute("UPDATE assignment_attempts SET status='failed',ended_at=?,error=? "
                       "WHERE assignment_id=? AND status='running'", (stamp, error_text, task["assignment_id"]))
            db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (task.get("assignment_id"),))
            self.store.log(db, ticket_id, f"Claim blocked: {error_text}.", "error")
            db.execute(
                "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                (uuid.uuid4().hex, "ticket.status_changed", ticket_id,
                 json.dumps({"ticket_id": ticket_id, "status": "blocked", "reason": code}),
                 "pending", stamp),
            )

    def heartbeat(self, task_id, assignment_id, output_bytes=0, force_progress=False):
        return self.store.record_progress(
            assignment_id, output_bytes=output_bytes, force_progress=force_progress, task_id=task_id,
        )
