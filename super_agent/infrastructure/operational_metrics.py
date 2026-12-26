"""Read-only service samples. No raw rows, identifiers or error messages leave this module."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

from . import consumer_leases as leases
from ..domain.clock import now
from .journal import stamp
from .traffic import percentiles


def age(value):
    if not value:
        return None
    return max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(value)).total_seconds()))


def _schema(db, postgres):
    if postgres:
        row = db.execute(
            "SELECT max(version) AS latest, count(*) AS n, NOT pg_is_in_recovery() AS primary_ok "
            "FROM super_agent_schema_migrations WHERE version>=2").fetchone()
        if not row["primary_ok"] or row["latest"] != 13 or row["n"] != 12:
            return False
    elif db.execute("PRAGMA user_version").fetchone()[0] != 11 or db.execute("PRAGMA query_only").fetchone()[0]:
        return False
    return db.execute("SELECT max(version) AS v FROM ctx_schema_version").fetchone()["v"] == 6


def _budget(db, ledger, postgres, seen):
    if ledger.postgres:
        ledger._identity(db, limit=ledger.limit())
        row = db.execute(
            "SELECT count(*) FILTER(WHERE status='pending') AS pending,"
            "count(*) FILTER(WHERE status='unknown') AS unknown, count(*) FILTER(WHERE disputed) AS disputed,"
            "count(*) FILTER(WHERE status='pending' AND started_at<now()-interval '5 minutes') AS stale,"
            "sum(reserved_nano_usd) FILTER(WHERE status IN ('unknown','pending')) AS held_nano_usd "
            "FROM budget_entries WHERE ledger_id=? AND (disputed OR status IN ('unknown','pending'))",
            (ledger.id,)).fetchone()
        return {"backend": "postgresql", **{k: int(v or 0) for k, v in row.items()}}
    if postgres and db.execute("SELECT 1 FROM budget_ledgers WHERE state IN ('active','frozen') "
                               "UNION ALL SELECT 1 FROM budget_imports WHERE retired_at IS NULL").fetchone():
        raise RuntimeError("ledger changed")
    if not seen and not ledger.path.exists():
        return {"backend": "sqlite", "created": False, "pending": 0}
    with closing(sqlite3.connect(ledger.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as legacy:
        tables = {r[0] for r in legacy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.intersection(("charges", "model_activity")):
            raise RuntimeError("invalid budget schema")
        pending = (legacy.execute("SELECT count(*) FROM charges WHERE pending=1").fetchone()[0]
                   if "charges" in tables else 0)
        return {"backend": "sqlite", "created": True, "pending": pending}


def _queues(db, seconds, backend):
    from .job_leases import clock_sql
    background = db.execute(
        "SELECT count(CASE WHEN status='running' AND owner_id IS NOT NULL "
        f"AND lease_until_ms<={clock_sql(backend)} THEN 1 END) AS expired, "
        "count(CASE WHEN status='needs_review' OR callback_state='needs_review' OR "
        "(status='running' AND owner_id IS NULL) THEN 1 END) AS review "
        "FROM background_jobs WHERE status IN ('running','needs_review') OR callback_state='needs_review'").fetchone()
    messages = db.execute(
        "SELECT count(*) AS depth,min(created_at) AS oldest,"
        "count(CASE WHEN status='needs_review' THEN 1 END) AS review FROM message_inbox "
        "WHERE status IN ('queued','processing','needs_review')").fetchone()
    jobs = db.execute("SELECT count(*) AS n,min(created_at) AS oldest FROM tasks WHERE status='queued'").fetchone()
    workers = db.execute(
        "SELECT count(*) AS n, count(CASE WHEN last_seen_at<? THEN 1 END) AS stale, "
        "max(last_seen_at) AS latest FROM worker_nodes WHERE status='alive'", (stamp(-seconds),)).fetchone()
    late = db.execute("SELECT count(*) AS n FROM assignments WHERE status='running' AND "
                      f"(lease_until_ms<={clock_sql(backend)} OR (lease_until_ms IS NULL AND heartbeat_at<?))",
                      (stamp(-seconds),)).fetchone()
    outbox = db.execute("SELECT count(*) AS n FROM outbound_deliveries WHERE status='pending'").fetchone()
    return {"messages": messages["depth"], "needs_review": messages["review"],
            "expired_jobs": background["expired"], "jobs_for_review": background["review"],
            "oldest_message_seconds": age(messages["oldest"]), "queued_tasks": jobs["n"],
            "oldest_task_seconds": age(jobs["oldest"]), "pending_deliveries": outbox["n"],
            "worker_heartbeats": workers["n"] - workers["stale"], "stale_workers": workers["stale"],
            "latest_heartbeat_seconds": age(workers["latest"]), "late_assignments": late["n"]}


def _journal(db):
    # Only examine the most recent feed window. Never load a body into the monitor.
    rows = db.execute(
        "WITH recent AS (SELECT interaction_id,recorded_at,occurred_at,kind,source_key FROM interaction_events "
        "ORDER BY recorded_at DESC,interaction_id DESC LIMIT 500) "
        "SELECT e.recorded_at,e.occurred_at,c.redaction_state,c.size_bytes,c.expires_at,"
        "CASE WHEN e.kind='attempt.started' AND a.attempt_id IS NULL THEN 1 ELSE 0 END AS missing,"
        "CASE WHEN b.content_ref IS NULL THEN 0 ELSE 1 END AS stored "
        "FROM recent e LEFT JOIN interaction_contents c ON c.interaction_id=e.interaction_id "
        "LEFT JOIN interaction_bodies b ON b.content_ref=c.content_ref AND b.version=c.version "
        "LEFT JOIN model_call_attempts a ON e.kind='attempt.started' AND a.attempt_id=substr(e.source_key,17)").fetchall()
    when = now()
    delays = [(datetime.fromisoformat(r["recorded_at"]) - datetime.fromisoformat(r["occurred_at"])).total_seconds()
              * 1000 for r in rows]
    uncertain = db.execute(
        "SELECT count(*) AS n FROM model_call_attempts WHERE status='unknown' OR "
        "(status='started' AND started_at<?)", (stamp(-300),)).fetchone()
    pending = db.execute(
        "SELECT count(*) AS n, count(CASE WHEN consumer='export' THEN 1 END) AS exports "
        "FROM consumer_results WHERE outcome IN ('claimed','retry')").fetchone()
    trials = db.execute(
        "SELECT count(CASE WHEN state='needs_review' THEN 1 END) AS review, "
        "count(CASE WHEN state='retry_wait' THEN 1 END) AS retry "
        "FROM ctx_memory_trial_progress").fetchone()
    log = db.execute(
        "SELECT count(CASE WHEN state='review' THEN 1 END) AS review, "
        "count(CASE WHEN state='retry' THEN 1 END) AS retry, "
        "count(CASE WHEN state='calling' THEN 1 END) AS running FROM memory_log_batches "
        "WHERE state IN ('review','retry','calling')").fetchone()
    return {"window_rows": len(rows), "record_delay_ms": percentiles(delays),
            "memory_log_review": log["review"], "memory_log_retry": log["retry"], "memory_log_running": log["running"],
            "memory_trials_for_review": trials["review"], "memory_trials_waiting_retry": trials["retry"],
            "missing_attempts": sum(r["missing"] for r in rows), "unknown_attempts": uncertain["n"],
            "missing_bodies": sum(bool(r["redaction_state"] and not r["stored"]
                                       and r["redaction_state"] not in ("expired", "reference_only")) for r in rows),
            "stored_bytes": sum(r["size_bytes"] for r in rows if r["stored"]),
            "expired": sum(r["redaction_state"] == "expired" for r in rows),
            "cleanup_due": sum(bool(r["expires_at"] and r["expires_at"] <= when and r["stored"]) for r in rows),
            "pending_consumers": pending["n"], "pending_exports": pending["exports"]}


def publish_journal(store, lease):
    """Only the elected sampler publishes the database-wide journal counters."""
    lease.check_scope(store, leases.MONITOR_KEY)
    with (store.monitor_tx() if store.backend == "postgresql" else store.tx(write=False)) as db:
        sample = _journal(db)
    with store.tx() as db:
        lease.require(db)
        db.execute("INSERT INTO consumer_results(consumer,mode,policy_version,partition_key,object_key,"
                   "lease_generation,outcome,result_ref,updated_at) VALUES(?,?,?,?,'latest',?,'done',?,?) "
                   "ON CONFLICT(consumer,mode,policy_version,partition_key,object_key) DO UPDATE SET "
                   "lease_generation=excluded.lease_generation,result_ref=excluded.result_ref,"
                   "updated_at=excluded.updated_at",
                   (*leases.MONITOR_KEY, lease.generation, json.dumps(sample), leases.clock(db)))
        lease.complete(db)
    return sample


def _shared_journal(db, app):
    if not app.monitor.thread:
        return _journal(db)  # Explicit local diagnostic before startup.
    last = db.execute("SELECT result_ref,updated_at FROM consumer_results WHERE " + leases.KEY +
                      " AND object_key='latest'", leases.MONITOR_KEY).fetchone()
    if not last and app.monitor.updated is None:
        # Local probes and the elected sampler start concurrently. Allow one
        # initial poll for a new database. Query errors and stale samples still alert.
        return {}
    if not last or leases.shift(last["updated_at"], 3 * app.engine.config.monitor_interval_seconds) < leases.clock(db):
        return None
    return json.loads(last["result_ref"])


def collect(app, seen):
    store = app.store
    postgres = store.backend == "postgresql"
    result = {}
    with (store.monitor_tx() if postgres else store.tx(write=False)) as db:
        if postgres:
            if db.replication is not None:
                result["replication"] = db.replication
            db.execute("SELECT set_config('statement_timeout', ?, true)",
                       (str(min(750, app.engine.config.postgres_statement_timeout_ms)),))
        result["schema"] = _schema(db, postgres)
        if not result["schema"]:
            return result
        result["queues"] = _queues(db, app.engine.config.monitor_worker_stale_seconds, store.backend)
        result["expired_consumer_leases"] = db.execute(
            "SELECT COUNT(*) AS n FROM consumer_offsets WHERE lease_owner IS NOT NULL AND lease_until<=?",
            (leases.clock(db),)).fetchone()["n"]
        # Isolate optional diagnostics and ledger failures from the primary check.
        for name, read in (("budget", lambda: _budget(db, app.ledger, postgres, seen)),
                           ("journal", lambda: _shared_journal(db, app))):
            db.execute("SAVEPOINT monitor_sample")
            try:
                result[name] = read()
            except Exception:
                db.execute("ROLLBACK TO SAVEPOINT monitor_sample")
                result[name] = None
            db.execute("RELEASE SAVEPOINT monitor_sample")
    return result
