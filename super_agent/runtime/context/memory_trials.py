"""Durable, task-local consumption of context evidence without publishing it."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import uuid

from ...domain.clock import now


# Bump only for an intentional change in extraction policy, never on restart.
TRIAL_POLICY = "v1"
HISTORY_LIMIT = 12
MAX_ATTEMPTS = 3

TRIAL_DDL = (
    "CREATE TABLE IF NOT EXISTS ctx_memory_trial_progress ("
    " task_id TEXT NOT NULL, policy TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,"
    " history_end INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'ready',"
    " lease_owner TEXT NOT NULL DEFAULT '', lease_token TEXT NOT NULL DEFAULT '',"
    " lease_until TEXT NOT NULL DEFAULT '', last_seq INTEGER NOT NULL DEFAULT 0,"
    " attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT NOT NULL DEFAULT '',"
    " updated_at TEXT NOT NULL, PRIMARY KEY(task_id,policy))",
    "CREATE TABLE IF NOT EXISTS ctx_memory_trial_results ("
    " task_id TEXT NOT NULL, policy TEXT NOT NULL, last_seq INTEGER NOT NULL,"
    " attempt_id TEXT NOT NULL PRIMARY KEY, outcome TEXT NOT NULL,"
    " details_json TEXT NOT NULL, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS ctx_memory_trial_results_task "
    "ON ctx_memory_trial_results(task_id,policy,last_seq)",
)


def seed_trial_history(db):
    """Old pending rows have unknown trial history. Bound replay, never touch live leases."""
    db.execute(
        "INSERT INTO ctx_memory_trial_progress(task_id,policy,history_end,updated_at) "
        "SELECT task_id,?,MAX(seq),? FROM ctx_memory_events "
        "WHERE status IN ('pending','processing') GROUP BY task_id "
        "ON CONFLICT(task_id,policy) DO NOTHING", (TRIAL_POLICY, now()))


def _after(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class MemoryTrials:
    """The trial cursor never modifies ctx_memory_events or ctx_memory_progress."""

    def __init__(self, context, policy=TRIAL_POLICY):
        self.context = context
        self.policy = policy
        self._lock = " FOR UPDATE" if context.backend in ("postgresql", "postgres") else ""

    def discover(self, limit):
        stamp = now()
        with self.context.tx(write=False) as db:
            rows = db.execute(
                "SELECT e.task_id, MIN(e.seq) AS first_seq FROM ctx_memory_events e "
                "LEFT JOIN ctx_memory_trial_progress p ON p.task_id=e.task_id AND p.policy=? "
                "WHERE e.status IN ('pending','processing') AND e.seq>COALESCE(p.cursor,0) "
                "AND (p.task_id IS NULL OR (p.state<>'needs_review' AND p.lease_until<=? AND p.retry_at<=?)) "
                "GROUP BY e.task_id ORDER BY first_seq,e.task_id LIMIT ?",
                (self.policy, stamp, stamp, limit),
            ).fetchall()
        return [row["task_id"] for row in rows]

    def claim(self, task_id, owner, *, limit, lease_seconds):
        key = (task_id, self.policy)
        with self.context.tx() as db:
            # Serialize even the first claim. SQLite writers use BEGIN IMMEDIATE.
            db.execute(
                "INSERT INTO ctx_memory_trial_progress(task_id,policy,history_end,updated_at) "
                "SELECT ?,?,COALESCE(MAX(CASE WHEN cursor>history_end THEN cursor ELSE history_end END),0),? "
                "FROM ctx_memory_trial_progress WHERE task_id=? "
                "ON CONFLICT(task_id,policy) DO NOTHING", (*key, now(), task_id))
            row = db.execute(
                "SELECT * FROM ctx_memory_trial_progress WHERE task_id=? AND policy=?" + self._lock,
                key).fetchone()
            stamp = now()
            if row["state"] == "needs_review" or row["lease_until"] > stamp or row["retry_at"] > stamp:
                return []
            if row["state"] == "calling":
                # The previous host might have paid for a call before it died.
                self._record(db, task_id, row["last_seq"], row["lease_token"], "unknown", {})
                db.execute("UPDATE ctx_memory_trial_progress SET state='needs_review',updated_at=? "
                           "WHERE task_id=? AND policy=?", (stamp, *key))
                return []

            cursor = max(row["cursor"], row["history_end"] - HISTORY_LIMIT)
            # A retry must not silently add new evidence to the previous request.
            ceiling = row["last_seq"] if row["state"] in ("retry_wait", "claimed") else 0
            if not ceiling and cursor < row["history_end"]:
                ceiling = row["history_end"]
            rows = db.execute(
                "SELECT * FROM ctx_memory_events WHERE task_id=? AND seq>? "
                "AND status IN ('pending','processing') AND (?=0 OR seq<=?) ORDER BY seq LIMIT ?",
                (task_id, cursor, ceiling, ceiling, limit)).fetchall()
            if not rows:
                # The live consumer may have finished the retry range meanwhile.
                db.execute("UPDATE ctx_memory_trial_progress SET cursor=?,state='ready',attempts=0,"
                           "lease_owner='',lease_token='',lease_until='',retry_at='',updated_at=? "
                           "WHERE task_id=? AND policy=?", (max(cursor, ceiling), stamp, *key))
                return []
            token = uuid.uuid4().hex
            db.execute(
                "UPDATE ctx_memory_trial_progress SET cursor=?,state='claimed',lease_owner=?,lease_token=?,"
                "lease_until=?,last_seq=?,attempts=attempts+1,retry_at='',updated_at=? "
                "WHERE task_id=? AND policy=?",
                (cursor, owner, token, _after(max(1.0, lease_seconds)), rows[-1]["seq"], stamp, *key))
            return [dict(event, lease_token=token, historical=event["seq"] <= row["history_end"])
                    for event in rows]

    def start_call(self, task_id, token):
        with self.context.tx() as db:
            changed = db.execute(
                "UPDATE ctx_memory_trial_progress SET state='calling',updated_at=? "
                "WHERE task_id=? AND policy=? AND lease_token=? AND state='claimed' AND lease_until>?",
                (now(), task_id, self.policy, token, now())).rowcount
            if not changed:
                raise RuntimeError("memory trial lease was lost before inference")

    def _record(self, db, task_id, last_seq, token, outcome, details):
        db.execute(
            "INSERT INTO ctx_memory_trial_results(task_id,policy,last_seq,attempt_id,outcome,details_json,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (task_id, self.policy, last_seq, token, outcome, json.dumps(details, sort_keys=True), now()))

    def finish(self, task_id, token, outcome, details):
        """Persist only counts, sequence numbers and skip codes, never model or user text."""
        key = (task_id, self.policy)
        with self.context.tx() as db:
            row = db.execute(
                "SELECT * FROM ctx_memory_trial_progress WHERE task_id=? AND policy=? "
                "AND lease_token=? AND state IN ('claimed','calling')" + self._lock,
                (*key, token)).fetchone()
            if not row or row["lease_until"] <= now():
                raise RuntimeError("memory trial lease was lost before completion")
            state, retry_at = "ready", ""
            if outcome == "retry" and row["attempts"] < MAX_ATTEMPTS:
                state = "retry_wait"
                retry_at = _after(30 * 2 ** (row["attempts"] - 1))
            elif outcome in ("retry", "unknown"):
                state = "needs_review"
            self._record(db, task_id, row["last_seq"], token, outcome, details)
            db.execute(
                "UPDATE ctx_memory_trial_progress SET cursor=?,state=?,attempts=?,retry_at=?,"
                "lease_owner='',lease_token=?,lease_until='',updated_at=? WHERE task_id=? AND policy=?",
                (row["last_seq"] if state == "ready" else row["cursor"], state,
                 0 if state == "ready" else row["attempts"], retry_at,
                 token if state == "needs_review" else "", now(), *key))

    def resolve(self, task_id, token, *, retry: bool):
        """After operator reconciliation, retry this range or close it without another call."""
        with self.context.tx() as db:
            changed = db.execute(
                "UPDATE ctx_memory_trial_progress SET state=?,lease_owner='',lease_until='',lease_token='',"
                "cursor=CASE WHEN ?=1 THEN cursor ELSE last_seq END,attempts=0,retry_at='',updated_at=? "
                "WHERE task_id=? AND policy=? AND state='needs_review' AND lease_token=?",
                ("retry_wait" if retry else "ready", int(retry), now(), task_id, self.policy, token)).rowcount
            if changed:
                db.execute("UPDATE ctx_memory_trial_results SET outcome=? WHERE attempt_id=? "
                           "AND task_id=? AND policy=?",
                           ("retry_authorized" if retry else "closed", token, task_id, self.policy))
            return bool(changed)
