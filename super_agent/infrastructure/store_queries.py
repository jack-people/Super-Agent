"""Shared read/query operations for SQLite and PostgreSQL stores."""
import json
import re
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import clarification_from_plan
from . import consumer_leases, execution_lease, journal, memory_versions


def _display_report(draft, prompt):
    """Project only the displayed draft fields. Never return the planning ledger or workflow."""
    plan = draft.get("plan")
    if draft.get("status") != "draft" or not isinstance(plan, dict) or not isinstance(prompt, str):
        return None
    try:
        label = f"V{plan['number']}-{plan['version'][:10]}"
        header = re.search(r"^(需求分析报告|# 任务执行书) (V\d+-[a-f0-9]{10})$", prompt, re.M)
        if not header or header[2] != label:
            return None

        def fields(item, *keys):
            if not all(isinstance(item[key], str) for key in keys):
                raise ValueError("invalid display field")
            return {key: item[key] for key in keys}

        questions = plan["questions"]
        if not isinstance(questions, list) or not all(isinstance(q, str) for q in questions):
            return None
        return dict(fields(plan, "goal", "current", "scope", "delivery"), label=label,
                    title=header[1].removeprefix("# "), questions=questions,
                    requirements=[fields(r, "id", "text") for r in plan["requirements"]],
                    criteria=[fields(c, "id", "requirement", "method", "verify", "expected")
                              for c in plan["criteria"]])
    except (KeyError, ValueError, TypeError):
        return None


class StoreQueries:
    @property
    def _for_update(self):
        return " FOR UPDATE" if self.backend == "postgresql" else ""

    def lock_event_key(self, db, source, external_id):
        """No-op for SQLite: BEGIN IMMEDIATE serializes write transactions."""
        return None

    def lock_thread_key(self, db, thread_key):
        """SQLite already holds the write lock."""

    def lock_thread(self, db, thread_id):
        """SQLite already holds the write lock."""

    def lock_subscription(self, db, subscription_id):
        """SQLite write transactions already serialize subscription changes."""

    def lock_task(self, db, task_id):
        """SQLite write transactions already serialize task changes."""

    def next_queued_task(self, db, *, repository=None, repo_limit=0):
        from .repository_queue import queued
        return queued(db, postgres=False, repository=repository, repo_limit=repo_limit)

    def log(self, db, task_id, message, level="info"):
        db.execute(
            "INSERT INTO logs(task_id,at,level,message) VALUES(?,?,?,?)",
            (task_id, now(), level, message),
        )

    def delete_sidebar_item(self, kind, item_id):
        if kind not in ("work", "task", "thread", "conversation") or not isinstance(item_id, str) or not item_id:
            raise UserError("无效的侧栏条目。")
        with self.tx() as db:
            if kind == "thread":
                rows = db.execute(
                    "SELECT id,status,updated_at FROM threads WHERE id=? "
                    "AND status IN ('answered','awaiting_clarification') "
                    "AND NOT EXISTS (SELECT 1 FROM tickets WHERE thread_id=threads.id)", (item_id,),
                ).fetchall()
            elif kind == "conversation":
                self.lock_thread(db, item_id)
                rows = db.execute(
                    "SELECT t.id,t.status,t.updated_at FROM tasks t JOIN tickets k ON k.id=t.id "
                    "WHERE k.thread_id=?", (item_id,),
                ).fetchall()
            else:
                key = "l.work_id" if kind == "work" else "t.id"
                rows = db.execute(
                    "SELECT t.id,t.status,t.updated_at FROM tasks t LEFT JOIN work_tickets l ON l.ticket_id=t.id "
                    "WHERE " + key + "=?", (item_id,),
                ).fetchall()
            if not rows:
                raise KeyError(item_id)
            if any(row["status"] in ("queued", "running", "pausing", "paused") for row in rows):
                raise UserError("当前任务尚未结束，请先取消或等待完成。")
            for row in rows:
                db.execute(
                    "INSERT INTO sidebar_deletions(kind,item_id,revision) VALUES(?,?,?) "
                    "ON CONFLICT(kind,item_id) DO UPDATE SET revision=excluded.revision",
                    ("thread" if kind == "thread" else "task", row["id"], row["updated_at"]),
                )
            return {"ok": True, "count": len(rows)}

    def task_notification(self, task_id):
        """Read the event target and committed error, reusing any active transaction."""
        with self._read() as db:
            return db.execute(
                "SELECT k.thread_id,t.error FROM tickets k JOIN tasks t ON t.id=k.id WHERE t.id=?",
                (task_id,)).fetchone()

    def tasks(self, *, sidebar=False):
        visible = ("WHERE NOT EXISTS (SELECT 1 FROM sidebar_deletions d WHERE d.kind='task' "
                   "AND d.item_id=t.id AND d.revision=t.updated_at) " if sidebar else "")
        with self._read() as db:
            return [dict(row) for row in db.execute(
                "SELECT t.*,k.thread_id,h.title AS thread_title,l.work_id,substr(w.goal,1,120) AS work_goal FROM tasks t "
                "LEFT JOIN tickets k ON k.id=t.id LEFT JOIN threads h ON h.id=k.thread_id "
                "LEFT JOIN work_tickets l ON l.ticket_id=t.id LEFT JOIN work_items w ON w.id=l.work_id "
                + visible + "ORDER BY t.created_at DESC,t.id DESC LIMIT 200"
            )]

    def task(self, task_id):
        with self._read() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            logs = [dict(r) for r in db.execute(
                "SELECT at,level,message FROM logs WHERE task_id=? ORDER BY seq", (task_id,)
            )]
            thread = db.execute(
                "SELECT th.* FROM threads th JOIN tickets tk ON tk.thread_id=th.id WHERE tk.id=?",
                (task_id,),
            ).fetchone()
            thread_events = []
            if thread:
                for entry in self.thread_events(db, thread["id"], display_reports=True):
                    entry["event_id"] = entry.pop("id")
                    for key in ("external_id", "repository", "payload"):
                        entry.pop(key)
                    thread_events.append(entry)
            assignments = [dict(r) for r in db.execute(
                "SELECT * FROM assignments WHERE ticket_id=? ORDER BY created_at, id", (task_id,)
            )]
            artifacts = [dict(r) for r in db.execute(
                "SELECT * FROM artifacts WHERE ticket_id=? ORDER BY created_at, id", (task_id,)
            )]
            mandate_row = db.execute(
                "SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1", (task_id,)
            ).fetchone()
            mandate = None
            if mandate_row:
                mandate = dict(mandate_row)
                try:
                    mandate["permissions"] = json.loads(mandate.get("permissions_json") or "[]")
                except (ValueError, TypeError):
                    mandate["permissions"] = []
            return {
                "task": dict(row), "logs": logs,
                "thread": dict(thread) if thread else None,
                "thread_events": thread_events,
                "assignments": assignments, "artifacts": artifacts,
                "mandate": mandate,
            }

    def events(self):
        with self._read() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,source,external_id,repository,decision,reason,task_id,created_at FROM events ORDER BY created_at DESC LIMIT 200"
            )]

    def threads(self, *, sidebar=False):
        visible = ("WHERE th.status IN ('answered','awaiting_clarification') "
                   "AND NOT EXISTS (SELECT 1 FROM tickets WHERE thread_id=th.id) "
                   "AND NOT EXISTS (SELECT 1 FROM sidebar_deletions d WHERE d.kind='thread' "
                   "AND d.item_id=th.id AND d.revision=th.updated_at) " if sidebar else "")
        # An earlier draft may still be invalid after a different actor or a new
        # clarification has taken over the conversation. Match the latest event.
        analysis = (
            "(SELECT b.project_id FROM thread_bindings b WHERE b.thread_id=th.id) AS project_id, "
            "EXISTS(SELECT 1 FROM draft_index d WHERE d.thread_id=th.id AND d.status='invalid' "
            "AND d.latest_event_id=(SELECT x.event_id FROM thread_events x WHERE x.thread_id=th.id "
            "ORDER BY x.seq DESC LIMIT 1)) AS analysis_failed, " if sidebar else "")
        with self._read() as db:
            return [dict(row) for row in db.execute(
                "SELECT th.*, COUNT(te.seq) AS event_count, "
                + analysis + "EXISTS(SELECT 1 FROM tickets tk WHERE tk.thread_id=th.id) AS has_tasks FROM threads th "
                "LEFT JOIN thread_events te ON te.thread_id=th.id "
                + visible + "GROUP BY th.id ORDER BY th.updated_at DESC LIMIT 200"
            )]

    def thread(self, thread_id):
        with self._read() as db:
            row = db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            events = self.thread_events(db, thread_id, display_reports=True)
            tickets = [dict(r) for r in db.execute(
                "SELECT tk.*,t.status AS execution_status,t.title,t.text,t.repository,t.actor,t.attempt "
                "FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE tk.thread_id=? ORDER BY tk.created_at", (thread_id,)
            )]
            return {"thread": dict(row), "events": events, "tickets": tickets}

    def thread_events(self, db, thread_id, *, display_reports=False):
        rows = db.execute(
            "SELECT te.seq,te.kind,te.received_at,e.id,e.source,e.external_id,e.repository,e.payload,e.decision,e.reason,e.task_id, "
            "(SELECT CASE WHEN d.applied_at IS NULL THEN 'delivered' ELSE 'applied' END FROM task_directives d "
            "WHERE d.source_id=e.id AND d.task_id=e.task_id ORDER BY d.revision DESC LIMIT 1) AS instruction_status, "
            "(SELECT ev.plan_json FROM evaluations ev WHERE ev.trigger_id=e.id "
            "ORDER BY ev.created_at DESC,ev.id DESC LIMIT 1) AS clarification_plan "
            "FROM thread_events te JOIN events e ON e.id=te.event_id WHERE te.thread_id=? ORDER BY te.seq",
            (thread_id,),
        ).fetchall()
        events = []
        for row in rows:
            entry = dict(row)
            plan = entry.pop("clarification_plan")
            if entry["decision"] == "clarify":
                entry["clarification_prompt"] = clarification_from_plan(plan, entry["reason"])
                evaluation = json.loads(plan or "{}")
                draft = evaluation.get("requirements") or {}
                if draft.get("status") == "invalid":
                    entry["analysis_failed"] = True
                elif display_reports:
                    report = _display_report(draft, entry["clarification_prompt"])
                    if report:
                        entry["requirement_report"] = report
                        if evaluation.get("report_owner"):
                            entry["report_owner"] = evaluation["report_owner"]
                if draft.get("agent_flow"):
                    entry["agent_flow"] = draft["agent_flow"]
                if draft.get("execution_model"):
                    entry["execution_model"] = draft["execution_model"]
            if plan or entry["decision"] == "answered":
                entry["final_answer"] = json.loads(plan or "{}").get("final_answer", "")
            try:
                payload = json.loads(entry["payload"] or "{}")
            except (ValueError, TypeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            entry["text"] = str(payload.get("text") or "")
            entry["actor"] = str(payload.get("actor") or "")
            events.append(entry)
        return events

    def assignments(self, ticket_id=None):
        with self._read() as db:
            if ticket_id:
                rows = db.execute(
                    "SELECT * FROM assignments WHERE ticket_id=? ORDER BY created_at DESC", (ticket_id,)
                )
            else:
                rows = db.execute("SELECT * FROM assignments ORDER BY created_at DESC LIMIT 200")
            return [dict(r) for r in rows]

    def _owns_subscription(self, db, assignment_id):
        row = db.execute("SELECT ticket_id FROM assignments WHERE id=?", (assignment_id,)).fetchone()
        return bool(row and execution_lease.owns(db, self, row["ticket_id"], assignment_id, lock=True))

    def heartbeat(self, assignment_id):
        return self.record_progress(assignment_id)

    def record_progress(self, assignment_id, output_bytes=0, force_progress=False, task_id=None):
        """Renew only the current unexpired dispatch, serialized with watchdog and finish."""
        with self.tx() as db:
            if task_id is None:
                link = db.execute("SELECT ticket_id FROM assignments WHERE id=?", (assignment_id,)).fetchone()
                if not link:
                    return False
                task_id = link["ticket_id"]
            if not execution_lease.owns(db, self, task_id, assignment_id, lock=True):
                return False
            row = db.execute(
                "SELECT last_output_bytes,heartbeat_at,lease_until_ms FROM assignments WHERE id=?" + self._for_update,
                (assignment_id,)).fetchone()
            ms = execution_lease.database_ms(db, self.backend)
            deadline = row["lease_until_ms"]
            if deadline is not None:
                if ms >= deadline:
                    return False
                deadline = ms + execution_lease.current().duration
            stamp = max(execution_lease.timestamp(ms), row["heartbeat_at"])
            previous = int(row["last_output_bytes"] or 0)
            size = max(previous, int(output_bytes or 0))
            # Byte growth shows output, only explicit evidence advances effective progress.
            changed = db.execute(
                "UPDATE assignments SET heartbeat_at=?,lease_until_ms=?,last_output_bytes=?,"
                "progress_at=COALESCE(?,progress_at,?),effective_progress_at=COALESCE(?,effective_progress_at) "
                "WHERE id=? AND status='running' AND ticket_id=?",
                (stamp, deadline, size, stamp if force_progress or size > previous else None, stamp,
                 stamp if force_progress else None, assignment_id, task_id))
            return changed.rowcount == 1

    def stale_assignments(self, cutoff):
        with self._read() as db:
            return [dict(r) for r in db.execute(
                "SELECT a.*,t.status AS ticket_execution_status,t.cancel_requested,t.attempt,t.id AS task_id,t.workspace "
                "FROM assignments a JOIN tasks t ON t.id=a.ticket_id "
                "WHERE a.status='running' AND a.heartbeat_at < ? ORDER BY a.heartbeat_at", (cutoff,)
            )]

    def running_assignments(self):
        from .job_leases import clock_sql
        with self._read() as db:
            return [dict(r) for r in db.execute(
                f"SELECT a.*,{clock_sql(self.backend)} AS db_ms,t.status AS ticket_execution_status,"
                "t.cancel_requested,t.attempt,t.id AS task_id,t.workspace "
                "FROM assignments a JOIN tasks t ON t.id=a.ticket_id "
                "WHERE a.status='running' AND t.current_assignment_id=a.id ORDER BY a.started_at"
            )]

    def recent_failed_attempts(self, ticket_id, limit=5):
        with self._read() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM assignments WHERE ticket_id=? AND status IN ('failed','interrupted') "
                "ORDER BY attempt_no DESC, created_at DESC LIMIT ?",
                (ticket_id, limit),
            )]

    def ticket_mandate(self, ticket_id):
        with self._read() as db:
            row = db.execute(
                "SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                (ticket_id,),
            ).fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["permissions"] = json.loads(item.get("permissions_json") or "[]")
            except (ValueError, TypeError):
                item["permissions"] = []
            return item

    def thread_by_key(self, external_key):
        if not external_key:
            return None
        with self._read() as db:
            row = db.execute("SELECT * FROM threads WHERE external_key=?", (external_key,)).fetchone()
            if not row:
                return None
            return self.thread(row["id"])

    def pending_outbox(self, limit=100):
        with self._read() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM outbox WHERE status='pending' ORDER BY created_at LIMIT ?", (limit,)
            )]

    def acknowledge_outbox(self, event_id):
        with self.tx() as db:
            if db.execute("UPDATE outbox SET status='published',published_at=? WHERE id=? AND status='pending'",
                          (now(), event_id)).rowcount:
                journal.outbound(db, event_id, "outbox.published")

    def enqueue_outbound_delivery(
        self,
        *,
        outbox_id,
        ticket_id,
        thread_id,
        channel,
        milestone,
        dedupe_key,
        payload_json,
        rendered_body,
        status,
        max_attempts=3,
    ):
        stamp = now()
        with self.tx() as db:
            existing = db.execute(
                "SELECT id, status FROM outbound_deliveries WHERE dedupe_key=?",
                (dedupe_key,),
            ).fetchone()
            if existing:
                return existing["id"], True
            delivery_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO outbound_deliveries("
                "id,outbox_id,ticket_id,thread_id,channel,milestone,dedupe_key,payload_json,rendered_body,"
                "status,attempts,max_attempts,next_retry_at,last_error,created_at,delivered_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,0,?,NULL,NULL,?,?)",
                (
                    delivery_id, outbox_id, ticket_id, thread_id, channel, milestone,
                    dedupe_key, payload_json, rendered_body, status, int(max_attempts),
                    stamp, stamp if status == "delivered" else None,
                ),
            )
            journal.outbound(db, outbox_id, "delivery." + status,
                             {"id": delivery_id, "channel": channel, "body": rendered_body})
            return delivery_id, False

    def due_outbound_deliveries(self, now_iso, channel=None, limit=50):
        with self._read() as db:
            if channel:
                rows = db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status='pending' AND channel=? "
                    "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at LIMIT ?",
                    (channel, now_iso, limit),
                )
            else:
                rows = db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status='pending' "
                    "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at LIMIT ?",
                    (now_iso, limit),
                )
            return [dict(r) for r in rows]

    def complete_outbound_delivery(self, delivery_id, *, external_ref=""):
        stamp = now()
        with self.tx() as db:
            updated = db.execute(
                "UPDATE outbound_deliveries SET status='delivered', attempts=attempts+1, "
                "delivered_at=?, last_error=NULL, next_retry_at=NULL WHERE id=? AND status=?",
                (stamp, delivery_id, "sending" if getattr(self, "coordinator", None) else "pending"),
            )
            if updated.rowcount:
                if re.fullmatch(r"om_[A-Za-z0-9_-]{1,157}", external_ref):
                    # Keep the message ID and the successful delivery in one transaction.
                    row = db.execute("SELECT payload_json FROM outbound_deliveries "
                                     "WHERE id=? AND channel='feishu' AND milestone='clarify'",
                                     (delivery_id,)).fetchone()
                    if row:
                        payload = json.loads(row["payload_json"])
                        payload["feishu_message_id"] = external_ref
                        db.execute("UPDATE outbound_deliveries SET payload_json=? WHERE id=?",
                                   (json.dumps(payload, ensure_ascii=False), delivery_id))
                journal.delivery(db, delivery_id, "confirmed")

    def fail_outbound_delivery(self, delivery_id, error, next_retry_at):
        with self.tx() as db:
            row = db.execute(
                "SELECT attempts, max_attempts, status FROM outbound_deliveries WHERE id=?" + self._for_update,
                (delivery_id,),
            ).fetchone()
            if not row:
                raise KeyError(delivery_id)
            if row["status"] != ("sending" if getattr(self, "coordinator", None) else "pending"):
                return row["status"]
            attempts = int(row["attempts"] or 0) + 1
            max_attempts = int(row["max_attempts"] or 3)
            new_status = "dead_letter" if attempts >= max_attempts else "pending"
            retry_at = None if new_status == "dead_letter" else next_retry_at
            db.execute(
                "UPDATE outbound_deliveries SET status=?, attempts=?, last_error=?, next_retry_at=? WHERE id=?",
                (new_status, attempts, str(error)[:1000], retry_at, delivery_id),
            )
            journal.delivery(db, delivery_id, "failed")
            return new_status

    def requeue_outbound_delivery(self, delivery_id):
        with self.tx() as db:
            row = db.execute("SELECT id, status FROM outbound_deliveries WHERE id=?" + self._for_update, (delivery_id,)).fetchone()
            if not row:
                raise KeyError(delivery_id)
            if row["status"] not in ("dead_letter", "pending"):
                raise UserError("only dead_letter or pending notifications can be retried")
            db.execute(
                "UPDATE outbound_deliveries SET status='pending', attempts=0, next_retry_at=NULL, last_error=NULL WHERE id=?",
                (delivery_id,),
            )
        return {"ok": True, "id": delivery_id, "status": "pending"}

    def notifications(self, status=None, limit=100):
        with self._read() as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                )
            else:
                rows = db.execute(
                    "SELECT * FROM outbound_deliveries ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
            items = []
            for row in rows:
                item = dict(row)
                try:
                    item["payload"] = json.loads(item.get("payload_json") or "{}")
                except (ValueError, TypeError):
                    item["payload"] = {}
                items.append(item)
            return items

    def poll_assignment_events(self, assignment_id, *, acknowledge: bool = True):
        """Return new Thread events for an active assignment.

        With ``acknowledge=True`` (default) each subscription cursor advances in
        the same transaction, preserving the historical at-most-once delivery.
        With ``acknowledge=False`` the call is a pure peek: the caller must
        durably ingest the events and then call :meth:`ack_assignment_events`
        for each ``(thread_id, seq)``. Only a write instruction whose target is
        this assignment's ticket is delivered; other events in a subscribed
        Thread merely advance the cursor and are never broadcast to the
        Worker's inbox.
        """
        if not acknowledge:
            # Reuse the caller's read snapshot. One indexed lookup covers all
            # subscriptions and returns only events addressed to this ticket.
            with self._read() as db:
                rows = db.execute(
                    "SELECT s.thread_id,te.seq,te.kind,te.received_at,e.id,e.payload,"
                    "d.kind AS directive_kind,d.revision FROM subscriptions s "
                    "JOIN assignments a ON a.id=s.assignment_id "
                    "JOIN thread_events te ON te.thread_id=s.thread_id AND te.seq>s.last_event_seq "
                    "JOIN events e ON e.id=te.event_id "
                    "LEFT JOIN task_directives d ON d.source_id=e.id AND d.task_id=a.ticket_id "
                    "WHERE s.assignment_id=? AND s.status='active' AND e.decision='continued' "
                    "AND (e.task_id=a.ticket_id OR d.kind='observation') ORDER BY te.seq",
                    (assignment_id,)).fetchall()
                return [dict(row) for row in rows]
        with self.tx() as db:
            if not self._owns_subscription(db, assignment_id):
                return []
            lock = " FOR UPDATE OF s" if self.backend == "postgresql" else ""
            subs = db.execute(
                "SELECT s.*,a.ticket_id FROM subscriptions s JOIN assignments a ON a.id=s.assignment_id "
                "WHERE s.assignment_id=? AND s.status='active' ORDER BY s.created_at,s.id" + lock, (assignment_id,)
            ).fetchall()
            pending = []
            for sub in subs:
                rows = db.execute(
                    "SELECT te.seq,te.kind,te.received_at,e.id,e.payload,e.decision,e.task_id,"
                    "d.kind AS directive_kind,d.revision FROM thread_events te JOIN events e ON e.id=te.event_id "
                    "LEFT JOIN task_directives d ON d.source_id=e.id AND d.task_id=? "
                    "WHERE te.thread_id=? AND te.seq>? ORDER BY te.seq",
                    (sub["ticket_id"], sub["thread_id"], sub["last_event_seq"]),
                ).fetchall()
                if rows:
                    db.execute("UPDATE subscriptions SET last_event_seq=? WHERE id=?", (rows[-1]["seq"], sub["id"]))
                for row in rows:
                    event = dict(row)
                    target = event.pop("task_id")
                    event["thread_id"] = sub["thread_id"]
                    if event.pop("decision") == "continued" and (
                            target == sub["ticket_id"] or event["directive_kind"] == "observation"):
                        pending.append(event)
            pending.sort(key=lambda ev: ev["seq"])
            return pending

    def ack_assignment_events(self, assignment_id, thread_id, seq, *, applied=False) -> bool:
        """Advance one subscription cursor after its events were durably ingested."""
        with self.tx() as db:
            if not self._owns_subscription(db, assignment_id):
                return False
            if applied:
                db.execute(
                    "UPDATE task_directives SET applied_at=?,assignment_id=? WHERE applied_at IS NULL "
                    "AND task_id=(SELECT ticket_id FROM assignments WHERE id=? AND status='running') "
                    "AND source_id=(SELECT event_id FROM thread_events WHERE thread_id=? AND seq=?)",
                    (now(), assignment_id, assignment_id, thread_id, seq))
            cursor = db.execute(
                "UPDATE subscriptions SET last_event_seq=? WHERE assignment_id=? AND thread_id=? "
                "AND status='active' AND last_event_seq < ?",
                (int(seq), assignment_id, str(thread_id or ""), int(seq)),
            )
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def subscribe(self, db, assignment_id, thread_id, *, event_filter="*", cursor_seq=None) -> str:
        """Idempotently subscribe a running assignment to a Thread.

        ``cursor_seq`` defaults to the Thread's current last sequence, so only
        events that arrive after subscribing are delivered. Must run inside a
        write transaction.
        """
        existing = db.execute(
            "SELECT id,status FROM subscriptions WHERE assignment_id=? AND thread_id=?",
            (assignment_id, thread_id),
        ).fetchone()
        if existing:
            if existing["status"] != "active":
                db.execute("UPDATE subscriptions SET status='active',event_filter=? WHERE id=?", (event_filter, existing["id"]))
            return existing["id"]
        if cursor_seq is None:
            cursor_seq = db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM thread_events WHERE thread_id=?", (thread_id,)).fetchone()["seq"]
        subscription_id = uuid.uuid4().hex
        db.execute(
            "INSERT INTO subscriptions(id,thread_id,assignment_id,event_filter,status,last_event_seq,created_at) VALUES(?,?,?,?,?,?,?)",
            (subscription_id, thread_id, assignment_id, event_filter, "active", int(cursor_seq), now()),
        )
        return subscription_id

    def unsubscribe(self, assignment_id, thread_id=None) -> int:
        """Close this assignment's subscriptions, optionally for one Thread only."""
        with self.tx() as db:
            if thread_id is None:
                cursor = db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=? AND status='active'", (assignment_id,))
            else:
                cursor = db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=? AND thread_id=? AND status='active'", (assignment_id, thread_id))
            return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0

    def expire_stale_subscriptions(self) -> int:
        """Close active subscriptions whose assignment is no longer running or is a stale attempt."""
        with self.tx() as db:
            cursor = db.execute(
                "UPDATE subscriptions SET status='closed' WHERE status='active' AND NOT EXISTS ("
                "SELECT 1 FROM assignments a JOIN tasks t ON t.id=a.ticket_id "
                "WHERE a.id=subscriptions.assignment_id AND a.status='running' AND a.attempt_no=t.attempt)"
            )
            return cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0

    def metrics_snapshot(self):
        with self._read() as db:
            counts = {r["status"]: r["count"] for r in db.execute(
                "SELECT status,COUNT(*) AS count FROM tasks GROUP BY status"
            )}
            totals = db.execute(
                "SELECT COUNT(*) AS total, COALESCE(AVG(attempt),0) AS avg_attempts FROM tasks"
            ).fetchone()
        return {
            "database": self.database_metrics(),
            "generated_at": now(), "task_count": int(totals["total"]),
            "average_attempts": float(totals["avg_attempts"]),
            "statuses": counts,
            "simulation_ready_count": int(counts.get("ready_for_review", 0)),
            "failed_count": int(counts.get("failed", 0)),
            "cancelled_count": int(counts.get("cancelled", 0)),
        }

    def record_metrics(self, snapshot):
        metrics_id = uuid.uuid4().hex
        with self.tx() as db:
            db.execute("INSERT INTO rsi_metrics(id,generated_at,metrics_json) VALUES(?,?,?)",
                       (metrics_id, snapshot["generated_at"], json.dumps(snapshot, ensure_ascii=False, sort_keys=True)))
        return metrics_id

    def metrics_history(self, limit=50):
        with self._read() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM rsi_metrics ORDER BY generated_at DESC LIMIT ?", (limit,)
            )]

    def create_experiment(self, name, hypothesis, baseline_version, variant):
        experiment_id = uuid.uuid4().hex
        with self.tx() as db:
            db.execute(
                "INSERT INTO rsi_experiments(id,name,hypothesis,baseline_version,variant_json,status,created_at) "
                "VALUES(?,?,?,?,?,'proposed',?)",
                (experiment_id, name, hypothesis, baseline_version,
                 json.dumps(variant, ensure_ascii=False, sort_keys=True), now()),
            )
        return experiment_id

    def experiments(self):
        with self._read() as db:
            result = []
            for row in db.execute("SELECT * FROM rsi_experiments ORDER BY created_at DESC"):
                item = dict(row)
                item["variant"] = json.loads(item.pop("variant_json"))
                item["baseline_metrics"] = json.loads(item["baseline_metrics_json"]) if item["baseline_metrics_json"] else None
                item["variant_metrics"] = json.loads(item["variant_metrics_json"]) if item["variant_metrics_json"] else None
                result.append(item)
            return result

    def evaluate_experiment(self, experiment_id, baseline_metrics, variant_metrics, notes=""):
        with self.tx() as db:
            row = db.execute("SELECT id,status FROM rsi_experiments WHERE id=?", (experiment_id,)).fetchone()
            if not row:
                raise KeyError(experiment_id)
            db.execute(
                "UPDATE rsi_experiments SET baseline_metrics_json=?,variant_metrics_json=?,evaluation_notes=?,status='needs_human_review' WHERE id=?",
                (json.dumps(baseline_metrics, ensure_ascii=False, sort_keys=True),
                 json.dumps(variant_metrics, ensure_ascii=False, sort_keys=True), notes[:4000], experiment_id),
            )

    @staticmethod
    def _query_tokens(query_text: str) -> list[str]:
        raw = str(query_text or "").lower()
        tokens: list[str] = []
        for tok in re.findall(r"[a-z0-9_]{2,}", raw):
            if tok not in tokens:
                tokens.append(tok)
        for seg in re.findall(r"[\u4e00-\u9fff]{2,}", raw):
            if seg not in tokens:
                tokens.append(seg)
            if len(seg) > 2:
                for i in range(len(seg) - 1):
                    bg = seg[i : i + 2]
                    if bg not in tokens:
                        tokens.append(bg)
        return tokens[:24]

    def create_memory_entry(
        self,
        *,
        repository,
        kind,
        title,
        content,
        tags="",
        source_ticket_id=None,
        source_thread_id=None,
        status="pending_review",
        project_id=None,
        owner_id=None,
        scope="project",
        subject_id=None,
        memory_key="",
        revision=1,
        source_event_seq=0,
        evidence_refs=None,
    ):
        row = memory_versions.make_entry(
            repository=repository, kind=kind, title=title, content=content, tags=tags,
            source_ticket_id=source_ticket_id, source_thread_id=source_thread_id, status=status,
            project_id=project_id, owner_id=owner_id, scope=scope, subject_id=subject_id,
            memory_key=memory_key, revision=revision, source_event_seq=source_event_seq,
            evidence_refs=evidence_refs)
        with self.tx() as db:
            return memory_versions.propose(db, row)

    def propose_ticket_memory(self, db, *, task_id, thread_id, repository, project_id, title, content):
        if db.execute("SELECT 1 FROM memory_entries WHERE source_ticket_id=? LIMIT 1",
                      (task_id,)).fetchone():
            return
        row = memory_versions.make_entry(
            repository=repository, kind="ticket_summary", title=title, content=content,
            tags="auto-candidate", source_ticket_id=task_id, source_thread_id=thread_id,
            project_id=project_id, memory_key="ticket:" + task_id)
        memory_versions.propose(db, row, ticket=True)

    def commit_memory_decision(
        self, *, repository, kind, title, content, tags="", project_id=None,
        owner_id=None, scope="project", subject_id=None, memory_key="",
        source_event_seq=0, evidence_refs=None, action="upsert",
        source_task_id=None, expected_interaction_id=None, publisher_generation=None,
        publisher_lease=None,
    ):
        row = memory_versions.make_entry(
            repository=repository, kind=kind, title=title, content=content, tags=tags,
            project_id=project_id, owner_id=owner_id, scope=scope, subject_id=subject_id,
            memory_key=memory_key, source_event_seq=source_event_seq, evidence_refs=evidence_refs)
        with self.tx() as db:
            if source_task_id:
                lock = " FOR UPDATE" if self.backend == "postgresql" else ""
                authority = db.execute("SELECT * FROM memory_publishers WHERE repository=(SELECT repository "
                                       "FROM tasks WHERE id=?)" + lock, (source_task_id,)).fetchone()
                if ((authority and authority["publisher"] != "context") or
                        (publisher_generation is not None and
                         (not authority or authority["generation"] != publisher_generation))):
                    raise UserError("context memory publisher generation changed")
                if publisher_generation is not None:
                    progress = db.execute("SELECT * FROM ctx_memory_progress WHERE task_id=?" + lock,
                                          (source_task_id,)).fetchone()
                    if (not progress or not progress["lease_token"] or
                            publisher_lease != (progress["lease_owner"], progress["lease_token"]) or
                            not progress["cursor"] < source_event_seq <= progress["lease_max_seq"] or
                            progress["lease_until"] <= consumer_leases.clock(db)):
                        raise consumer_leases.LeaseLost()
            result = memory_versions.decide(
                db, row, action=action, source_task_id=source_task_id,
                expected_interaction_id=expected_interaction_id,
                lock=" FOR UPDATE" if self.backend == "postgresql" else "")
            if source_task_id and publisher_generation is not None and progress["lease_until"] <= consumer_leases.clock(db):
                raise consumer_leases.LeaseLost()
            return result

    def review_memory_candidate(self, candidate, *, status, title="", content="", snapshot=""):
        with self.tx() as db:
            return memory_versions.review_candidate(
                db, candidate, status=status, title=title, content=content, snapshot=snapshot,
                lock=" FOR UPDATE" if self.backend == "postgresql" else "")


    def scoped_memory_entries(self, repository, owner, scope, subject, project, limit):
        """Bounded automatic recall, independent of keyword search and other owners."""
        with self._read() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM memory_entries WHERE repository=? AND owner_id=? AND scope=? "
                "AND subject_id=? AND status='approved' AND COALESCE(project_id,'')=? "
                "ORDER BY updated_at DESC,id LIMIT ?",
                (repository, owner, scope, subject, project or "", limit),
            )]

    def list_memory_entries(self, repository=None, status=None, limit=100):
        clauses = []
        params = []
        if repository:
            clauses.append("repository=?")
            params.append(repository)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._read() as db:
            return [dict(r) for r in db.execute(
                f"SELECT * FROM memory_entries {where} ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            )]

    def update_memory_status(self, entry_id, status):
        with self.tx() as db:
            if status == "approved":
                from .memory_feed import check_approval
                check_approval(db, entry_id, getattr(self, "memory_config", None),
                               " FOR UPDATE" if self.backend == "postgresql" else "")
            return memory_versions.change_status(
                db, entry_id, status, lock=" FOR UPDATE" if self.backend == "postgresql" else "")

    def search_memory_entries(self, repository, query_text, status="approved", limit=5):
        rows = self.list_memory_entries(repository=repository, status=status, limit=200)
        if not rows:
            return []
        tokens = self._query_tokens(query_text)
        if not tokens:
            return rows[:limit]
        scored = []
        for idx, item in enumerate(rows):
            haystack = f"{item.get('title', '')} {item.get('tags', '')} {item.get('content', '')}".lower()
            score = sum(2 if tok in str(item.get("title", "")).lower() or tok in str(item.get("tags", "")).lower() else 1
                        for tok in tokens if tok in haystack)
            if score > 0:
                scored.append((score, -idx, item))
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [t[2] for t in scored[:limit]]

    def search_related_tickets(self, repository, query_text, exclude_thread_id=None, limit=3, project_id=None):
        if limit <= 0:
            return []
        # project_id is an additive (Stage B) column; some legacy fixtures and
        # backfill paths open a DB before it exists. Detect it defensively.
        has_project = True
        if self.backend == "sqlite":
            with self._read() as db:
                columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
                has_project = "project_id" in columns
        project_col = "t.project_id" if has_project else "NULL AS project_id"
        sql = f"SELECT t.id, t.title, t.result, t.updated_at, tk.thread_id, {project_col} " \
              "FROM tasks t JOIN tickets tk ON tk.id=t.id " \
              "WHERE t.repository=? AND t.status='ready_for_review' "
        params: list = [repository]
        if project_id is not None:
            if not has_project:
                return []
            sql += "AND t.project_id=? "
            params.append(project_id)
        sql += "ORDER BY t.updated_at DESC LIMIT 100"
        with self._read() as db:
            rows = [dict(r) for r in db.execute(sql, tuple(params))]
        tokens = self._query_tokens(query_text)
        candidates = []
        for idx, row in enumerate(rows):
            if exclude_thread_id and row.get("thread_id") == exclude_thread_id:
                continue
            summary = ""
            changed_files = []
            branch = ""
            try:
                parsed = json.loads(row.get("result") or "{}")
                if isinstance(parsed, dict):
                    summary = str(parsed.get("summary") or "")
                    changed_files = list(parsed.get("changed_files") or [])[:10]
                    branch = str(parsed.get("branch") or "")
            except (ValueError, TypeError):
                pass
            haystack = f"{row.get('title', '')} {summary} {' '.join(str(f) for f in changed_files)}".lower()
            score = sum(1 for tok in tokens if tok in haystack) if tokens else 1
            if score > 0:
                candidates.append((score, -idx, {
                    "ticket_id": row["id"],
                    "thread_id": row["thread_id"],
                    "title": str(row.get("title") or "")[:160],
                    "summary": summary[:400],
                    "changed_files": changed_files,
                    "branch": branch,
                    "updated_at": row.get("updated_at"),
                    "project_id": row.get("project_id"),
                }))
        candidates.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [t[2] for t in candidates[:limit]]

    @staticmethod
    def _decode_job_row(row) -> dict:
        d = dict(row)
        try:
            cmd = json.loads(d.pop("command_json", "[]") or "[]")
        except (ValueError, TypeError):
            cmd = []
        try:
            tail = json.loads(d.pop("output_tail_json", "[]") or "[]")
        except (ValueError, TypeError):
            tail = []
        d["command"] = cmd if isinstance(cmd, list) else []
        d["output_lines"] = tail if isinstance(tail, list) else []
        d["cancel_requested"] = d.get("cancel_requested_ms") is not None
        d["recovery_required"] = (d.get("status") == "needs_review" or d.get("callback_state") == "needs_review"
                                  or (d.get("status") == "running" and not d.get("owner_id")))
        d.pop("callback_actor", None)
        d.pop("callback_thread", None)
        return d

    def upsert_background_job(self, job: dict) -> None:
        """Compatibility import for legacy snapshots. Never change a leased or completed job."""
        stamp = now()
        cmd_json = json.dumps(list(job.get("command") or []), ensure_ascii=False)
        tail_json = json.dumps(list(job.get("output_lines") or [])[-100:], ensure_ascii=False)
        with self.tx() as db:
            db.execute(
                "INSERT INTO background_jobs("
                "id,thread_id,task_id,label,mode,command_json,cwd,status,started_at,finished_at,exit_code,"
                "output_tail_json,output_bytes,error,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO NOTHING",
                (
                    job["id"],
                    job["thread_id"],
                    job.get("task_id"),
                    str(job.get("label") or "")[:200],
                    str(job.get("mode") or "simulation"),
                    cmd_json,
                    str(job.get("cwd") or ""),
                    str(job.get("status") or "running"),
                    str(job.get("started_at") or stamp),
                    job.get("finished_at"),
                    job.get("exit_code"),
                    tail_json,
                    int(job.get("output_bytes") or 0),
                    job.get("error"),
                    stamp,
                ),
            )

    def list_background_jobs(self, *, thread_id=None, limit=100) -> list[dict]:
        with self._read() as db:
            if thread_id:
                rows = db.execute(
                    "SELECT * FROM background_jobs WHERE thread_id=? ORDER BY started_at DESC LIMIT ?",
                    (thread_id, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM background_jobs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._decode_job_row(r) for r in rows]

    def get_background_job(self, job_id: str) -> dict | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
        return self._decode_job_row(row) if row else None

    def append_realtime_event(self, thread_id: str, event_type: str, origin_id: str, payload: dict) -> int:
        with self.tx() as db:
            return self.write_realtime_event(db, thread_id, event_type, origin_id, payload)

    def write_realtime_event(self, db, thread_id, event_type, origin_id, payload):
        stamp = now()
        payload_json = json.dumps(payload if payload is not None else {}, ensure_ascii=False)
        # A BIGSERIAL allocation alone does not order commits. Hold the same
        # transaction lock through commit on every writer, including job changes.
        self.lock_event_key(db, "realtime_events", "append")
        row = db.execute(
            "INSERT INTO realtime_events(thread_id,event_type,origin_id,payload_json,created_at) "
            "VALUES(?,?,?,?,?) RETURNING seq",
            (thread_id, event_type, origin_id, payload_json, stamp),
        ).fetchone()
        seq = int(row["seq"])
        if seq > 2000 and seq % 100 == 0:
            db.execute("DELETE FROM realtime_events WHERE seq < ?", (seq - 2000,))
        return seq

    def latest_realtime_event_seq(self, *, thread_id=None) -> int:
        with self._read() as db:
            query = "SELECT COALESCE(MAX(seq),0) AS s FROM realtime_events"
            if thread_id is not None:
                return int(db.execute(query + " WHERE thread_id=?", (thread_id,)).fetchone()["s"])
            return int(db.execute(query).fetchone()["s"])

    def realtime_window(self, db, thread_id, cursor, *, through=None, limit=64):
        """Read inside the caller's authorization snapshot. None means rebase."""
        head = self.latest_realtime_event_seq(thread_id=thread_id)
        if cursor is None or cursor > head:
            return head, None
        if cursor == head:
            return head, []
        # Prefix retention, unrelated threads and rolled-back IDs all produce
        # gaps. Check the exact anchor, never infer loss from nonconsecutive IDs.
        if cursor:
            if not db.execute("SELECT 1 FROM realtime_events WHERE thread_id=? AND seq=?",
                              (thread_id, cursor)).fetchone():
                return head, None
        elif db.execute("SELECT MIN(seq) AS s FROM realtime_events").fetchone()["s"] > 1:
            return head, None
        rows = db.execute(
            "SELECT seq,thread_id,event_type,origin_id,payload_json,created_at FROM realtime_events "
            "WHERE thread_id=? AND seq>? AND seq<=? ORDER BY seq LIMIT ?",
            (thread_id, cursor, head if through is None else through, limit)).fetchall()
        return head, self._realtime_rows(rows)

    def fetch_realtime_events_after(self, last_seq: int, *, exclude_origin=None, limit=100) -> list[dict]:
        with self._read() as db:
            if exclude_origin:
                rows = db.execute(
                    "SELECT seq,thread_id,event_type,origin_id,payload_json,created_at FROM realtime_events "
                    "WHERE seq > ? AND origin_id <> ? ORDER BY seq LIMIT ?",
                    (int(last_seq), exclude_origin, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT seq,thread_id,event_type,origin_id,payload_json,created_at FROM realtime_events "
                    "WHERE seq > ? ORDER BY seq LIMIT ?",
                    (int(last_seq), limit),
                ).fetchall()
        return self._realtime_rows(rows)

    @staticmethod
    def _realtime_rows(rows):
        out = []
        for r in rows:
            try:
                p = json.loads(r["payload_json"] or "{}")
            except (ValueError, TypeError):
                p = {}
            out.append({
                "seq": int(r["seq"]),
                "thread_id": r["thread_id"],
                "type": r["event_type"],
                "origin_id": r["origin_id"],
                "at": r["created_at"],
                "payload": p if isinstance(p, dict) else {},
            })
        return out

    def upsert_worker_node(self, worker_id: str, *, role: str = "worker", pid: int | None = None, status: str = "alive") -> None:
        with self.tx() as db:
            stamp = execution_lease.timestamp(execution_lease.database_ms(db, self.backend))
            db.execute(
                "INSERT INTO worker_nodes(worker_id,role,pid,status,last_seen_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(worker_id) DO UPDATE SET "
                "role=excluded.role, pid=excluded.pid, status=excluded.status, "
                "last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at",
                (worker_id, role, pid, status, stamp, stamp),
            )

    def is_worker_node_alive(self, worker_id: str, cutoff_iso: str) -> bool:
        with self._read() as db:
            row = db.execute(
                "SELECT status, last_seen_at FROM worker_nodes WHERE worker_id=?",
                (worker_id,),
            ).fetchone()
        if not row:
            return False
        return row["status"] == "alive" and str(row["last_seen_at"] or "") >= cutoff_iso

    def list_worker_nodes(self) -> list[dict]:
        with self._read() as db:
            rows = db.execute("SELECT * FROM worker_nodes ORDER BY last_seen_at DESC LIMIT 100").fetchall()
        return [dict(r) for r in rows]

    def database_metrics(self):
        return {"backend": self.backend, "pooled": False}
