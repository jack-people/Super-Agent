"""Shared read/query operations for SQLite and PostgreSQL stores."""
import json
import re
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import clarification_from_plan


class StoreQueries:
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

    def next_queued_task(self, db):
        """Select the next queued task inside the caller's transaction.

        SQLite serializes writers with BEGIN IMMEDIATE. PostgreSQL overrides this
        with row-level locking so independent processes cannot claim the same task.
        """
        return db.execute(
            "SELECT * FROM tasks WHERE status='queued' "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at,id LIMIT 1",
            (now(),),
        ).fetchone()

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

    def tasks(self, *, sidebar=False):
        visible = ("WHERE NOT EXISTS (SELECT 1 FROM sidebar_deletions d WHERE d.kind='task' "
                   "AND d.item_id=t.id AND d.revision=t.updated_at) " if sidebar else "")
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT t.*,k.thread_id,h.title AS thread_title,l.work_id,substr(w.goal,1,120) AS work_goal FROM tasks t "
                "LEFT JOIN tickets k ON k.id=t.id LEFT JOIN threads h ON h.id=k.thread_id "
                "LEFT JOIN work_tickets l ON l.ticket_id=t.id LEFT JOIN work_items w ON w.id=l.work_id "
                + visible + "ORDER BY t.created_at DESC,t.id DESC LIMIT 200"
            )]

    def task(self, task_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            logs = [dict(r) for r in self.db.execute(
                "SELECT at,level,message FROM logs WHERE task_id=? ORDER BY seq", (task_id,)
            )]
            thread = self.db.execute(
                "SELECT th.* FROM threads th JOIN tickets tk ON tk.thread_id=th.id WHERE tk.id=?",
                (task_id,),
            ).fetchone()
            thread_events = []
            if thread:
                for entry in self.thread_events(self.db, thread["id"]):
                    entry["event_id"] = entry.pop("id")
                    for key in ("external_id", "repository", "payload"):
                        entry.pop(key)
                    thread_events.append(entry)
            assignments = [dict(r) for r in self.db.execute(
                "SELECT * FROM assignments WHERE ticket_id=? ORDER BY created_at, id", (task_id,)
            )]
            artifacts = [dict(r) for r in self.db.execute(
                "SELECT * FROM artifacts WHERE ticket_id=? ORDER BY created_at, id", (task_id,)
            )]
            mandate_row = self.db.execute(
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
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT id,source,external_id,repository,decision,reason,task_id,created_at FROM events ORDER BY created_at DESC LIMIT 200"
            )]

    def threads(self, *, sidebar=False):
        visible = ("WHERE th.status IN ('answered','awaiting_clarification') "
                   "AND NOT EXISTS (SELECT 1 FROM tickets WHERE thread_id=th.id) "
                   "AND NOT EXISTS (SELECT 1 FROM sidebar_deletions d WHERE d.kind='thread' "
                   "AND d.item_id=th.id AND d.revision=th.updated_at) " if sidebar else "")
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT th.*, COUNT(te.seq) AS event_count, "
                "EXISTS(SELECT 1 FROM tickets tk WHERE tk.thread_id=th.id) AS has_tasks FROM threads th "
                "LEFT JOIN thread_events te ON te.thread_id=th.id "
                + visible + "GROUP BY th.id ORDER BY th.updated_at DESC LIMIT 200"
            )]

    def thread(self, thread_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            events = self.thread_events(self.db, thread_id)
            tickets = [dict(r) for r in self.db.execute(
                "SELECT tk.*,t.status AS execution_status,t.title,t.text,t.repository,t.actor,t.attempt "
                "FROM tickets tk JOIN tasks t ON t.id=tk.id WHERE tk.thread_id=? ORDER BY tk.created_at", (thread_id,)
            )]
            return {"thread": dict(row), "events": events, "tickets": tickets}

    def thread_events(self, db, thread_id):
        rows = db.execute(
            "SELECT te.seq,te.kind,te.received_at,e.id,e.source,e.external_id,e.repository,e.payload,e.decision,e.reason,e.task_id, "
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
                draft = json.loads(plan or "{}").get("requirements") or {}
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
        with self.lock:
            if ticket_id:
                rows = self.db.execute(
                    "SELECT * FROM assignments WHERE ticket_id=? ORDER BY created_at DESC", (ticket_id,)
                )
            else:
                rows = self.db.execute("SELECT * FROM assignments ORDER BY created_at DESC LIMIT 200")
            return [dict(r) for r in rows]

    _CURRENT_OWNER_GUARD = (
        "EXISTS (SELECT 1 FROM tasks t WHERE t.id=assignments.ticket_id "
        "AND t.status IN ('running','pausing') "
        "AND t.current_assignment_id=assignments.id)"
    )

    @classmethod
    def _owner_guard(cls, task_id=None):
        guard = cls._CURRENT_OWNER_GUARD
        params = []
        if task_id is not None:
            guard += " AND assignments.ticket_id=?"
            params.append(task_id)
        return guard, params

    def heartbeat(self, assignment_id):
        """Refresh liveness only for the assignment that currently owns its task.

        A late heartbeat from a superseded assignment matches no row and returns
        False so the worker stops instead of refreshing stale liveness.
        """
        guard, extra = self._owner_guard()
        with self.tx() as db:
            cursor = db.execute(
                "UPDATE assignments SET heartbeat_at=? WHERE id=? AND status='running' AND " + guard,
                (now(), assignment_id, *extra),
            )
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def record_progress(self, assignment_id, output_bytes=0, force_progress=False, task_id=None):
        stamp = now()
        guard, extra = self._owner_guard(task_id)
        with self.tx() as db:
            row = db.execute(
                "SELECT last_output_bytes, progress_at FROM assignments WHERE id=? AND status='running' AND "
                + guard,
                (assignment_id, *extra),
            ).fetchone()
            if not row:
                return False
            prev_bytes = int(row["last_output_bytes"] or 0)
            new_bytes = max(prev_bytes, int(output_bytes or 0))
            changed = False
            if force_progress or new_bytes > prev_bytes or not row["progress_at"]:
                # progress_at tracks *output* progress and remains backward compatible.
                if force_progress:
                    # Only an acknowledged progress point (command boundary, injected
                    # follow-up, simulation step) advances *effective* progress. Plain
                    # byte growth from a repeated log line must not.
                    cursor = db.execute(
                        "UPDATE assignments SET heartbeat_at=?, progress_at=?, last_output_bytes=?, "
                        "effective_progress_at=COALESCE(?,effective_progress_at) WHERE id=? AND status='running' AND "
                        + guard,
                        (stamp, stamp, new_bytes, stamp, assignment_id, *extra),
                    )
                else:
                    cursor = db.execute(
                        "UPDATE assignments SET heartbeat_at=?, progress_at=?, last_output_bytes=? WHERE id=? AND status='running' AND "
                        + guard,
                        (stamp, stamp, new_bytes, assignment_id, *extra),
                    )
            else:
                cursor = db.execute(
                    "UPDATE assignments SET heartbeat_at=? WHERE id=? AND status='running' AND " + guard,
                    (stamp, assignment_id, *extra),
                )
            changed = bool(cursor.rowcount and cursor.rowcount > 0)
            return changed

    def stale_assignments(self, cutoff):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT a.*,t.status AS ticket_execution_status,t.cancel_requested,t.attempt,t.id AS task_id,t.workspace "
                "FROM assignments a JOIN tasks t ON t.id=a.ticket_id "
                "WHERE a.status='running' AND a.heartbeat_at < ? ORDER BY a.heartbeat_at", (cutoff,)
            )]

    def running_assignments(self):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT a.*,t.status AS ticket_execution_status,t.cancel_requested,t.attempt,t.id AS task_id,t.workspace "
                "FROM assignments a JOIN tasks t ON t.id=a.ticket_id "
                "WHERE a.status='running' ORDER BY a.started_at"
            )]

    def recent_failed_attempts(self, ticket_id, limit=5):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM assignments WHERE ticket_id=? AND status IN ('failed','interrupted') "
                "ORDER BY attempt_no DESC, created_at DESC LIMIT ?",
                (ticket_id, limit),
            )]

    def ticket_mandate(self, ticket_id):
        with self.lock:
            row = self.db.execute(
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
        with self.lock:
            row = self.db.execute("SELECT * FROM threads WHERE external_key=?", (external_key,)).fetchone()
            if not row:
                return None
            return self.thread(row["id"])

    def pending_outbox(self, limit=100):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM outbox WHERE status='pending' ORDER BY created_at LIMIT ?", (limit,)
            )]

    def acknowledge_outbox(self, event_id):
        with self.tx() as db:
            db.execute("UPDATE outbox SET status='published',published_at=? WHERE id=? AND status='pending'", (now(), event_id))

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
            return delivery_id, False

    def due_outbound_deliveries(self, now_iso, channel=None, limit=50):
        with self.lock:
            if channel:
                rows = self.db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status='pending' AND channel=? "
                    "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at LIMIT ?",
                    (channel, now_iso, limit),
                )
            else:
                rows = self.db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status='pending' "
                    "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY created_at LIMIT ?",
                    (now_iso, limit),
                )
            return [dict(r) for r in rows]

    def complete_outbound_delivery(self, delivery_id):
        stamp = now()
        with self.tx() as db:
            db.execute(
                "UPDATE outbound_deliveries SET status='delivered', attempts=attempts+1, "
                "delivered_at=?, last_error=NULL, next_retry_at=NULL WHERE id=?",
                (stamp, delivery_id),
            )

    def fail_outbound_delivery(self, delivery_id, error, next_retry_at):
        with self.tx() as db:
            row = db.execute(
                "SELECT attempts, max_attempts FROM outbound_deliveries WHERE id=?",
                (delivery_id,),
            ).fetchone()
            if not row:
                raise KeyError(delivery_id)
            attempts = int(row["attempts"] or 0) + 1
            max_attempts = int(row["max_attempts"] or 3)
            new_status = "dead_letter" if attempts >= max_attempts else "pending"
            retry_at = None if new_status == "dead_letter" else next_retry_at
            db.execute(
                "UPDATE outbound_deliveries SET status=?, attempts=?, last_error=?, next_retry_at=? WHERE id=?",
                (new_status, attempts, str(error)[:1000], retry_at, delivery_id),
            )
            return new_status

    def requeue_outbound_delivery(self, delivery_id):
        with self.tx() as db:
            row = db.execute("SELECT id, status FROM outbound_deliveries WHERE id=?", (delivery_id,)).fetchone()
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
        with self.lock:
            if status:
                rows = self.db.execute(
                    "SELECT * FROM outbound_deliveries WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                )
            else:
                rows = self.db.execute(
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
        with self.tx() as db:
            subs = db.execute(
                "SELECT s.*,a.ticket_id FROM subscriptions s JOIN assignments a ON a.id=s.assignment_id "
                "WHERE s.assignment_id=? AND s.status='active' ORDER BY s.created_at,s.id", (assignment_id,)
            ).fetchall()
            pending = []
            for sub in subs:
                rows = db.execute(
                    "SELECT te.seq,te.kind,te.received_at,e.id,e.payload,e.decision,e.task_id FROM thread_events te "
                    "JOIN events e ON e.id=te.event_id WHERE te.thread_id=? AND te.seq>? ORDER BY te.seq",
                    (sub["thread_id"], sub["last_event_seq"]),
                ).fetchall()
                if rows and acknowledge:
                    db.execute("UPDATE subscriptions SET last_event_seq=? WHERE id=?", (rows[-1]["seq"], sub["id"]))
                for row in rows:
                    event = dict(row)
                    target = event.pop("task_id")
                    event["thread_id"] = sub["thread_id"]
                    if event.pop("decision") == "continued" and target == sub["ticket_id"]:
                        pending.append(event)
            pending.sort(key=lambda ev: ev["seq"])
            return pending

    def ack_assignment_events(self, assignment_id, thread_id, seq) -> bool:
        """Advance one subscription cursor after its events were durably ingested."""
        with self.tx() as db:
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
        with self.lock:
            counts = {r["status"]: r["count"] for r in self.db.execute(
                "SELECT status,COUNT(*) AS count FROM tasks GROUP BY status"
            )}
            totals = self.db.execute(
                "SELECT COUNT(*) AS total, COALESCE(AVG(attempt),0) AS avg_attempts FROM tasks"
            ).fetchone()
            return {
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
        with self.lock:
            return [dict(r) for r in self.db.execute(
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
        with self.lock:
            result = []
            for row in self.db.execute("SELECT * FROM rsi_experiments ORDER BY created_at DESC"):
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
        entry_id = uuid.uuid4().hex
        stamp = now()
        with self.tx() as db:
            db.execute(
                "INSERT INTO memory_entries("
                "id,repository,kind,title,content,tags,source_ticket_id,source_thread_id,status,created_at,updated_at,project_id,"
                "owner_id,scope,subject_id,memory_key,revision,source_event_seq,evidence_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (entry_id, repository, kind, title[:200], content[:4000], tags[:500],
                 source_ticket_id, source_thread_id, status, stamp, stamp,
                 str(project_id) if project_id else None,
                 str(owner_id) if owner_id else None, str(scope or "project"),
                 str(subject_id) if subject_id else None, str(memory_key or ""),
                 max(1, int(revision or 1)), max(0, int(source_event_seq or 0)),
                 json.dumps(list(evidence_refs or []), ensure_ascii=False)),
            )
        return entry_id

    def commit_memory_decision(
        self, *, repository, kind, title, content, tags="", project_id=None,
        owner_id=None, scope="project", subject_id=None, memory_key="",
        source_event_seq=0, evidence_refs=None, action="upsert",
    ):
        """Apply a validated memory decision with source-order protection."""
        stamp = now()
        scope = str(scope or "project")
        subject_id = str(subject_id or project_id or owner_id or "")
        key = str(memory_key or title or "").strip()
        seq = max(0, int(source_event_seq or 0))
        evidence_json = json.dumps(list(evidence_refs or []), ensure_ascii=False)
        with self.tx() as db:
            current = None
            if key and subject_id:
                owner_clause = "owner_id=?" if owner_id else "owner_id IS NULL"
                owner_params = (str(owner_id),) if owner_id else ()
                current = db.execute(
                    "SELECT * FROM memory_entries WHERE repository=? AND scope=? "
                    "AND subject_id=? AND memory_key=? AND " + owner_clause + " "
                    "AND status IN ('approved','active','revoked','archived','superseded','forgotten') "
                    "ORDER BY revision DESC LIMIT 1",
                    (repository, scope, subject_id, key, *owner_params),
                ).fetchone()
            if current is not None and int(current["source_event_seq"] or 0) > seq:
                return {**dict(current), "applied": False, "reason": "older_source_event"}
            if current is not None and int(current["source_event_seq"] or 0) == seq and (
                    seq > 0 or current["status"] == "forgotten"):
                same = (str(current["title"] or "") == str(title) and
                        str(current["content"] or "") == str(content) and
                        str(current["status"] or "") == "approved" and action == "upsert")
                return {**dict(current), "applied": False,
                        "reason": "duplicate_source_event" if same else "source_event_conflict"}
            if action in ("revoke", "archive", "invalidate"):
                if current is None:
                    entry_id = uuid.uuid4().hex
                    status = "revoked" if action == "revoke" else "archived"
                    db.execute(
                        "INSERT INTO memory_entries(id,repository,kind,title,content,tags,status,created_at,updated_at,"
                        "project_id,owner_id,scope,subject_id,memory_key,revision,source_event_seq,evidence_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (entry_id, repository, kind, title[:200], content[:4000], tags[:500], status,
                         stamp, stamp, str(project_id) if project_id else None, str(owner_id), scope,
                         subject_id, key, 1, seq, evidence_json),
                    )
                    return {"id": entry_id, "status": status, "revision": 1,
                            "source_event_seq": seq, "applied": True}
                db.execute(
                    "UPDATE memory_entries SET status=?,updated_at=?,source_event_seq=? WHERE id=?",
                    ("revoked" if action == "revoke" else "archived", stamp, seq, current["id"]),
                )
                return {**dict(current), "status": "revoked" if action == "revoke" else "archived",
                        "source_event_seq": seq, "applied": True}
            revision = int(current["revision"] or 0) + 1 if current is not None else 1
            if current is not None and current["status"] != "forgotten":
                db.execute(
                    "UPDATE memory_entries SET status='superseded',updated_at=? WHERE id=?",
                    (stamp, current["id"]),
                )
            entry_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO memory_entries("
                "id,repository,kind,title,content,tags,source_ticket_id,source_thread_id,status,"
                "created_at,updated_at,project_id,owner_id,scope,subject_id,memory_key,revision,"
                "source_event_seq,evidence_json,supersedes_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (entry_id, repository, kind, title[:200], content[:4000], tags[:500],
                 None, None, "approved", stamp, stamp, str(project_id) if project_id else None,
                 str(owner_id) if owner_id else None, scope, subject_id, key, revision, seq,
                 evidence_json, current["id"] if current is not None else None),
            )
            return {"id": entry_id, "status": "approved", "revision": revision,
                    "source_event_seq": seq, "applied": True,
                    "supersedes": current["id"] if current is not None else None}

    def scoped_memory_entries(self, repository, owner, scope, subject, project, limit):
        """Bounded automatic recall, independent of keyword search and other owners."""
        with self.lock:
            return [dict(row) for row in self.db.execute(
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
        with self.lock:
            return [dict(r) for r in self.db.execute(
                f"SELECT * FROM memory_entries {where} ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            )]

    def update_memory_status(self, entry_id, status):
        stamp = now()
        with self.tx() as db:
            row = db.execute("SELECT * FROM memory_entries WHERE id=?", (entry_id,)).fetchone()
            if not row:
                raise KeyError(entry_id)
            db.execute("UPDATE memory_entries SET status=?, updated_at=? WHERE id=?", (status, stamp, entry_id))
            updated = db.execute("SELECT * FROM memory_entries WHERE id=?", (entry_id,)).fetchone()
            return dict(updated)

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
        try:
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(tasks)").fetchall()}
        except Exception:
            columns = set()
        has_project = "project_id" in columns if columns else True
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
        with self.lock:
            rows = [dict(r) for r in self.db.execute(sql, tuple(params))]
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
        return d

    def upsert_background_job(self, job: dict) -> None:
        stamp = now()
        cmd_json = json.dumps(list(job.get("command") or []), ensure_ascii=False)
        tail_json = json.dumps(list(job.get("output_lines") or [])[-100:], ensure_ascii=False)
        with self.tx() as db:
            db.execute(
                "INSERT INTO background_jobs("
                "id,thread_id,task_id,label,mode,command_json,cwd,status,started_at,finished_at,exit_code,"
                "output_tail_json,output_bytes,error,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "status=excluded.status, finished_at=excluded.finished_at, exit_code=excluded.exit_code, "
                "output_tail_json=excluded.output_tail_json, output_bytes=excluded.output_bytes, "
                "error=excluded.error, updated_at=excluded.updated_at",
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
        with self.lock:
            if thread_id:
                rows = self.db.execute(
                    "SELECT * FROM background_jobs WHERE thread_id=? ORDER BY started_at DESC LIMIT ?",
                    (thread_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT * FROM background_jobs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._decode_job_row(r) for r in rows]

    def get_background_job(self, job_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
        return self._decode_job_row(row) if row else None

    def interrupt_running_background_jobs(self) -> int:
        stamp = now()
        with self.tx() as db:
            rows = db.execute("SELECT id FROM background_jobs WHERE status='running'").fetchall()
            if rows:
                db.execute(
                    "UPDATE background_jobs SET status='interrupted', finished_at=?, "
                    "error=COALESCE(error,'host restarted while job running'), updated_at=? WHERE status='running'",
                    (stamp, stamp),
                )
            return len(rows)

    def append_realtime_event(self, thread_id: str, event_type: str, origin_id: str, payload: dict) -> int:
        stamp = now()
        payload_json = json.dumps(payload if payload is not None else {}, ensure_ascii=False)
        with self.tx() as db:
            db.execute(
                "INSERT INTO realtime_events(thread_id,event_type,origin_id,payload_json,created_at) VALUES(?,?,?,?,?)",
                (thread_id, event_type, origin_id, payload_json, stamp),
            )
            seq = int(db.execute("SELECT COALESCE(MAX(seq),0) AS s FROM realtime_events").fetchone()["s"])
            if seq > 2000 and seq % 100 == 0:
                db.execute("DELETE FROM realtime_events WHERE seq < ?", (seq - 2000,))
            return seq

    def latest_realtime_event_seq(self) -> int:
        with self.lock:
            row = self.db.execute("SELECT COALESCE(MAX(seq),0) AS s FROM realtime_events").fetchone()
            return int(row["s"]) if row else 0

    def fetch_realtime_events_after(self, last_seq: int, *, exclude_origin=None, limit=100) -> list[dict]:
        with self.lock:
            if exclude_origin:
                rows = self.db.execute(
                    "SELECT seq,thread_id,event_type,origin_id,payload_json,created_at FROM realtime_events "
                    "WHERE seq > ? AND origin_id <> ? ORDER BY seq LIMIT ?",
                    (int(last_seq), exclude_origin, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT seq,thread_id,event_type,origin_id,payload_json,created_at FROM realtime_events "
                    "WHERE seq > ? ORDER BY seq LIMIT ?",
                    (int(last_seq), limit),
                ).fetchall()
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
        stamp = now()
        with self.tx() as db:
            db.execute(
                "INSERT INTO worker_nodes(worker_id,role,pid,status,last_seen_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(worker_id) DO UPDATE SET "
                "role=excluded.role, pid=excluded.pid, status=excluded.status, "
                "last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at",
                (worker_id, role, pid, status, stamp, stamp),
            )

    def is_worker_node_alive(self, worker_id: str, cutoff_iso: str) -> bool:
        with self.lock:
            row = self.db.execute(
                "SELECT status, last_seen_at FROM worker_nodes WHERE worker_id=?",
                (worker_id,),
            ).fetchone()
        if not row:
            return False
        return row["status"] == "alive" and str(row["last_seen_at"] or "") >= cutoff_iso

    def list_worker_nodes(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM worker_nodes ORDER BY last_seen_at DESC LIMIT 100").fetchall()
        return [dict(r) for r in rows]

    def close(self):
        with self.lock:
            self.db.close()
