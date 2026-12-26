"""Independent, lease-fenced readers and bounded maintenance of the interaction journal."""
from contextlib import closing
from dataclasses import dataclass
import sqlite3

from . import journal, consumer_leases as leases


@dataclass(frozen=True)
class Consumer:
    name: str
    mode: str
    policy: str
    repository: str

    @property
    def key(self):
        return self.name, self.mode, self.policy, self.repository

    def claim(self, db, *, limit=50, seconds=120):
        # Committed events are the queue. A later commit can have an older timestamp.
        # Never infer completion from a maximum ID, timestamp or the completed count.
        when = leases.clock(db)
        until = leases.shift(when, seconds)
        allowed = " AND e.kind='router.input'" if self.name == "memory" else ""
        rows = db.execute(
            "SELECT e.interaction_id,e.kind FROM interaction_events e LEFT JOIN consumer_results r ON "
            "r.consumer=? AND r.mode=? AND r.policy_version=? AND r.partition_key=? "
            "AND r.object_key=e.interaction_id WHERE e.repository=? AND e.source_epoch='live' "
            "AND e.source LIKE ? AND (r.object_key IS NULL OR r.next_attempt_at<=?)" + allowed +
            " ORDER BY e.recorded_at,e.interaction_id LIMIT ?",
            (*self.key, self.repository, "journal:%", when, max(1, min(limit, 500)))).fetchall()
        result = []
        for row in rows:
            lease = db.execute(
                "INSERT INTO consumer_results(consumer,mode,policy_version,partition_key,object_key,"
                "lease_generation,outcome,next_attempt_at,updated_at) VALUES(?,?,?,?,?,1,'claimed',?,?) "
                "ON CONFLICT(consumer,mode,policy_version,partition_key,object_key) DO UPDATE SET "
                "lease_generation=consumer_results.lease_generation+1,outcome='claimed',"
                "next_attempt_at=excluded.next_attempt_at,updated_at=excluded.updated_at "
                "WHERE consumer_results.next_attempt_at<=excluded.updated_at RETURNING lease_generation",
                (*self.key, row["interaction_id"], until, when)).fetchone()
            if lease:
                result.append({**dict(row), "generation": lease["lease_generation"]})
        return result

    def finish(self, db, item, *, result_ref=None, retry_at=None, apply=None):
        """Commit the local effect with the receipt. External sinks must deduplicate the event ID."""
        suffix = "" if isinstance(db, sqlite3.Connection) else " FOR UPDATE"
        row = db.execute("SELECT next_attempt_at FROM consumer_results WHERE " + leases.KEY +
                         " AND object_key=? AND lease_generation=? AND outcome='claimed'" + suffix,
                         (*self.key, item["interaction_id"], item["generation"])).fetchone()
        if not row:
            return False
        when = leases.clock(db)
        changed = db.execute(
            "UPDATE consumer_results SET outcome=?,result_ref=?,next_attempt_at=?,updated_at=? WHERE "
            "consumer=? AND mode=? AND policy_version=? AND partition_key=? AND object_key=? "
            "AND lease_generation=? AND outcome='claimed' AND next_attempt_at>?",
            ("retry" if retry_at else "done", result_ref, retry_at, when, *self.key,
             item["interaction_id"], item["generation"], when)).rowcount
        if changed and not retry_at:
            if apply:
                apply(db, item["interaction_id"])
            db.execute(
                "INSERT INTO consumer_offsets(consumer,mode,policy_version,partition_key,cursor,updated_at) "
                "VALUES(?,?,?,?,1,?) ON CONFLICT(consumer,mode,policy_version,partition_key) DO UPDATE SET "
                "cursor=consumer_offsets.cursor+1,updated_at=excluded.updated_at", (*self.key, when))
        if changed and row["next_attempt_at"] <= leases.clock(db):
            raise leases.LeaseLost()
        return bool(changed)


def recover(store, *, older_than=3600, lease=None):
    """Mark stale sends unknown. No refund, retry, publication or tool replay here."""
    with store.tx() as db:
        if lease:
            lease.check_scope(store, leases.CLEANUP_KEY)
            lease.require(db)
        stamp = leases.clock(db)
        before = leases.shift(stamp, -older_than)
        attempts = db.execute(
            "UPDATE model_call_attempts SET status='unknown' WHERE attempt_id IN ("
            "SELECT attempt_id FROM model_call_attempts WHERE status='started' AND started_at<? LIMIT 200) "
            "AND status='started' RETURNING attempt_id,call_id", (before,)).fetchall()
        for attempt in attempts:
            parent = db.execute("SELECT e.* FROM interaction_events e JOIN model_calls c "
                                "ON c.interaction_id=e.interaction_id WHERE c.call_id=?",
                                (attempt["call_id"],)).fetchone()
            if parent and parent["source"].startswith("journal:"):
                journal.from_event(parent).event(db, "attempt.unresolved", attempt["attempt_id"],
                                                 parent=parent["interaction_id"], relation="recovery")
        count = len(attempts)
        for table in ("tool_calls", "model_calls"):
            rows = db.execute(
                f"UPDATE {table} SET status=CASE WHEN status='proposed' THEN 'blocked' ELSE 'unknown' END "
                "WHERE status IN ('started','proposed') AND interaction_id IN ("
                f"SELECT t.interaction_id FROM {table} t JOIN interaction_events e "
                "ON t.interaction_id=e.interaction_id WHERE t.status IN ('started','proposed') "
                "AND e.recorded_at<? LIMIT 200) RETURNING interaction_id,status", (before,)).fetchall()
            count += len(rows)
            for row in rows:
                parent = db.execute("SELECT * FROM interaction_events WHERE interaction_id=?",
                                    (row["interaction_id"],)).fetchone()
                if parent["source"].startswith("journal:"):
                    journal.from_event(parent).event(db, table.split("_")[0] + ".unresolved", row["interaction_id"],
                                                     {"status": row["status"]}, parent=row["interaction_id"],
                                                     relation="recovery")
        expired = db.execute(
            "SELECT content_ref FROM interaction_contents WHERE retention_class='interaction' "
            "AND expires_at<=? AND redaction_state<>'expired' ORDER BY expires_at LIMIT 200", (stamp,)).fetchall()
        for row in expired:
            db.execute("DELETE FROM interaction_bodies WHERE content_ref=?", (row["content_ref"],))
            db.execute("UPDATE interaction_contents SET redaction_state='expired' WHERE content_ref=?",
                       (row["content_ref"],))
        if lease:
            lease.complete(db, count + len(expired))
    traffic = getattr(store, "traffic", None)
    if traffic and expired:
        traffic.count("journal_contents_expired", len(expired))
    return len(attempts)


def reconcile(store, path, *, grace=300, lease=None):
    """Read the separate ledger outside the main transaction. Compare actual split usage only."""
    if lease:
        lease.check_scope(store, leases.budget_key("local"))
    with store.tx(write=False) as db:
        pending = db.execute(
            "SELECT u.*,a.status FROM model_usage u JOIN model_call_attempts a ON a.attempt_id=u.attempt_id "
            "WHERE u.reconciliation='pending' AND a.status<>'started' AND a.started_at<=? "
            "ORDER BY a.started_at LIMIT 500", (leases.shift(leases.clock(db), -grace),)).fetchall()
    if not pending:
        if lease:
            with store.tx() as db:
                lease.complete(db, 0)
        return {}
    known = {}
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as budget:
            ids = [row["attempt_id"] for row in pending]
            marks = ",".join("?" for _ in ids)
            if any(c[1] == "attempt_id" for c in budget.execute("PRAGMA table_info(charges)")):
                usage = budget.execute("PRAGMA table_info(charge_usage)").fetchone()
                fields = "u.prompt_tokens,u.completion_tokens" if usage else "NULL,NULL"
                join = "LEFT JOIN charge_usage u ON u.id=c.id " if usage else ""
                for key, reserved, inputs, outputs in budget.execute(
                        f"SELECT c.attempt_id,c.pending,{fields} FROM charges c {join}"
                        f"WHERE c.attempt_id IN ({marks})", ids):
                    known[key] = ("charge", reserved, inputs, outputs)
            if any(c[1] == "attempt_id" for c in budget.execute("PRAGMA table_info(model_activity)")):
                for key, inputs, outputs in budget.execute(
                        f"SELECT attempt_id,inputs,outputs FROM model_activity WHERE attempt_id IN ({marks})", ids):
                    known[key] = ("activity", False, inputs, outputs)
    report = {}
    with store.tx() as db:
        if lease:
            lease.require(db)
        for row in pending:
            key = row["attempt_id"]
            match = known.get(key)
            if row["status"] == "blocked":
                status = "not_sent"
            elif not match:
                status = "missing" if row["status"] == "succeeded" else "unknown"
            elif not match[1] and match[2] is not None and row["input_tokens"] is None:
                status = "ledger_only"
            elif match[1] or match[2] is None or row["input_tokens"] is None:
                status = "unknown"
            elif (match[0], *match[2:]) == (row["ledger"], row["input_tokens"], row["output_tokens"]):
                status = "matched"
            else:
                status = "mismatch"
            if db.execute("UPDATE model_usage SET reconciliation=? WHERE attempt_id=? AND reconciliation='pending'",
                          (status, key)).rowcount:
                report[key] = status
        if lease:
            lease.complete(db, len(report))
    return report
