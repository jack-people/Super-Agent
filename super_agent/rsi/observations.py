"""Passive metadata-only reflection. Never read message bodies or issue recovery actions."""
import json

from ..application.projects import verify_project_binding
from ..infrastructure import consumer_leases, journal_consumer
from ..infrastructure.execution_lease import database_ms
from ..infrastructure.rsi_store import encode

OUTCOMES = {"failed", "cancelled", "queued", "blocked", "accepted", "ready_for_review",
            "rejected", "paused", "interrupted", "succeeded"}
SIGNALS = {"watchdog.nudge", "watchdog.action", "attempt.unresolved", "tool.unresolved"}


def accessible(db, config, task):
    return bool(task and task["actor"] in config.allowed_actors and task["repository"] == config.repository
                and verify_project_binding(db, dict(task))[0])


def classify(status, signals):
    if "attempt.unresolved" in signals or "tool.unresolved" in signals or "lost" in signals:
        return "investigate_interruption"
    if status in ("failed", "blocked", "interrupted", "rejected"):
        return "investigate_failure"
    if "watchdog.action" in signals or "watchdog.nudge" in signals:
        return "check_intervention"
    return "control" if status in ("accepted", "succeeded") else "await_outcome"


def _record(db, config, task, event, kind, assignment, when):
    if not accessible(db, config, task):
        return
    repo, project, tid = config.repository, task["project_id"] or "", task["id"]
    if db.execute("SELECT 1 FROM rsi_task_link WHERE task_id=?", (tid,)).fetchone():
        return
    facts = {"attempt": task["attempt"], "binding": task["binding_version"],
             "receipt": "unknown" if kind == "watchdog.nudge" else None}
    db.execute("INSERT INTO rsi_observations VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
               (repo, project, event, task["actor"], tid, assignment or "", kind, when, encode(facts)))
    rows = db.execute("SELECT event_id,kind,observed_at FROM rsi_observations WHERE repository=? AND project=? "
                      "AND task_id=? ORDER BY observed_at DESC,event_id DESC LIMIT 64", (repo, project, tid)).fetchall()
    status = task["status"]
    signals = {r["kind"] for r in rows}
    category = classify(status, signals)
    evidence = {"refs": [r["event_id"] for r in rows], "signals": sorted(signals), "attempts": task["attempt"],
                "binding": task["binding_version"], "first_pass": status == "accepted" and task["attempt"] == 1}
    db.execute("INSERT INTO rsi_findings VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(repository,project,task_id) "
               "DO UPDATE SET category=excluded.category,outcome=excluded.outcome,evidence=excluded.evidence,"
               "observed_at=excluded.observed_at",
               (repo, project, tid, task["actor"], category, status, encode(evidence), rows[0]["observed_at"]))


def consume(store, config, *, lease=None, limit=100):
    reader = journal_consumer.Consumer("rsi", "reflection", "v1", config.repository)
    with store.tx() as db:
        if lease:
            lease.check_scope(store, ("rsi", "maintenance", "v1", config.repository))
            lease.require(db)
        items = reader.claim(db, limit=limit)

        def reflect(tx, key):
            e = tx.execute("SELECT task_id,assignment_id,kind,recorded_at FROM interaction_events "
                           "WHERE repository=? AND interaction_id=?", (config.repository, key)).fetchone()
            if not e or not e["task_id"]:
                return
            if e["kind"] not in SIGNALS and e["kind"] not in {"execution." + name for name in OUTCOMES}:
                return
            task = tx.execute("SELECT * FROM tasks WHERE id=?", (e["task_id"],)).fetchone()
            _record(tx, config, task, key, e["kind"], e["assignment_id"], e["recorded_at"])

        for item in items:
            if not reader.finish(db, item, apply=reflect):
                raise consumer_leases.LeaseLost()
        # A missing terminal event may mean the process died. Never infer a safe retry.
        stale = db.execute(
            "SELECT t.* FROM tasks t JOIN assignments a ON a.id=t.current_assignment_id "
            "WHERE t.repository=? AND t.status='running' AND a.lease_until_ms<=? AND NOT EXISTS "
            "(SELECT 1 FROM rsi_observations o WHERE o.repository=t.repository AND o.assignment_id=a.id "
            "AND o.kind='lost') ORDER BY a.lease_until_ms LIMIT 20",
            (config.repository, database_ms(db, store.backend))).fetchall()
        for task in stale:
            aid = task["current_assignment_id"]
            _record(db, config, task, "lost:" + aid, "lost", aid, consumer_leases.clock(db))
        # Acceptance can arrive after worker completion, without another execution event.
        changed = db.execute("SELECT t.* FROM tasks t JOIN rsi_findings f ON t.id=f.task_id "
                             "WHERE f.repository=? AND t.status<>f.outcome LIMIT 50", (config.repository,)).fetchall()
        for task in changed:
            _record(db, config, task, "status:" + task["id"] + ":" + task["updated_at"], "outcome",
                    task["current_assignment_id"], consumer_leases.clock(db))
        if lease:
            lease.complete(db, len(items))
        return len(items)


def findings(store, config, actor, project=""):
    """Restrict retrieval to an individual principal and exactly one source project."""
    with store.tx(write=False) as db:
        since = consumer_leases.shift(consumer_leases.clock(db), -7 * 86400)
        rows = db.execute("SELECT * FROM rsi_findings WHERE repository=? AND project=? AND actor=? "
                          "AND observed_at>=? ORDER BY observed_at DESC LIMIT 100",
                          (config.repository, project, actor, since)).fetchall()
        result = []
        for row in rows:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
            facts = json.loads(row["evidence"])
            if (accessible(db, config, task) and task["actor"] == actor and (task["project_id"] or "") == project
                    and task["binding_version"] == facts["binding"]):
                result.append(dict(dict(row), evidence=facts))
        return result
