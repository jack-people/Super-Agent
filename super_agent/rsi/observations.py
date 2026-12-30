"""Passive metadata-only reflection. Never read message bodies or issue recovery actions."""
import json

from ..application.projects import verify_project_binding
from ..infrastructure import consumer_leases, journal_consumer
from ..infrastructure.execution_lease import database_ms
from ..infrastructure.rsi_store import encode
from . import diagnostics, incidents

OUTCOMES = {"failed", "cancelled", "queued", "blocked", "accepted", "ready_for_review",
            "rejected", "paused", "interrupted", "succeeded"}
SIGNALS = {"watchdog.nudge", "watchdog.action", "attempt.unresolved", "tool.unresolved", "tool.unknown"}
TOOL_UPDATES = {"tool.started", "tool.succeeded", "tool.failed", "tool.blocked", "tool.cancelled"}
REFLECTED = SIGNALS | TOOL_UPDATES | {"execution." + name for name in OUTCOMES}
TASK_FIELDS = ("t.id,t.repository,t.actor,t.project_id,t.binding_version,t.attempt,t.status,"
               "t.current_assignment_id,t.updated_at")


def accessible(db, config, task):
    return bool(task and task["actor"] in config.allowed_actors and task["repository"] == config.repository
                and verify_project_binding(db, dict(task))[0])


def classify(status, signals):
    if status == "interrupted" or signals.intersection({"attempt.unresolved", "lost", "interrupted", "stale"}):
        return "investigate_interruption"
    if status in ("failed", "blocked", "rejected"):
        return "investigate_failure"
    if "watchdog.action" in signals or "watchdog.nudge" in signals:
        return "check_intervention"
    return "control" if status in ("accepted", "succeeded") else "await_outcome"


def _record(db, config, touched, task, event, kind, assignment, when):
    if not accessible(db, config, task):
        return
    repo, project, tid = config.repository, task["project_id"] or "", task["id"]
    if db.execute("SELECT 1 FROM rsi_task_link WHERE task_id=?", (tid,)).fetchone():
        return
    touched[tid] = (task, max(when, touched[tid][1]) if tid in touched else when)
    if kind in TOOL_UPDATES:
        return
    facts = {"attempt": task["attempt"], "binding": task["binding_version"],
             "receipt": "unknown" if kind == "watchdog.nudge" else None}
    db.execute("INSERT INTO rsi_observations VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
               (repo, project, event, task["actor"], tid, assignment or "", kind, when, encode(facts)))


def _refresh(db, task, when, now):
    repo, project, tid = task["repository"], task["project_id"] or "", task["id"]
    rows = db.execute("SELECT event_id,kind,observed_at FROM rsi_observations WHERE repository=? AND project=? "
                      "AND task_id=? AND actor=? ORDER BY observed_at DESC,event_id DESC LIMIT 64",
                      (repo, project, tid, task["actor"])).fetchall()
    issues, coverage = incidents.analyze(db, task, now)
    if not rows and not issues:
        # A late result can clear a suspicion before any execution outcome arrives.
        db.execute("DELETE FROM rsi_findings WHERE repository=? AND project=? AND task_id=? AND actor=?",
                   (repo, project, tid, task["actor"]))
        return
    status = task["status"]
    signals = {r["kind"] for r in rows}
    category = next((name for name in (incidents.INTERRUPTION, incidents.DUPLICATE, incidents.LOOP)
                     if name in issues), classify(status, signals))
    evidence = {"refs": [r["event_id"] for r in rows], "signals": sorted(signals), "attempts": task["attempt"],
                "incidents": issues, "coverage": coverage, "binding": task["binding_version"],
                "first_pass": status == "accepted" and task["attempt"] == 1}
    if status in diagnostics.FAILURES:
        evidence["diagnostics"] = diagnostics.history(db, task)
    db.execute("INSERT INTO rsi_findings VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(repository,project,task_id) "
               "DO UPDATE SET category=excluded.category,outcome=excluded.outcome,evidence=excluded.evidence,"
               "observed_at=excluded.observed_at",
               (repo, project, tid, task["actor"], category, status, encode(evidence),
                max(when, rows[0]["observed_at"]) if rows else when))


def consume(store, config, *, lease=None, limit=100):
    reader = journal_consumer.Consumer("rsi", "reflection", "v2", config.repository)
    with store.tx() as db:
        if lease:
            lease.check_scope(store, ("rsi", "maintenance", "v1", config.repository))
            lease.require(db)
        items = reader.claim(db, limit=limit)
        touched = {}

        def reflect(tx, key):
            e = tx.execute("SELECT e.task_id,e.assignment_id,e.kind,e.recorded_at FROM interaction_events e "
                           "JOIN tasks t ON t.id=e.task_id AND e.owner_id=t.actor AND e.principal_id=t.actor "
                           "AND COALESCE(e.project_id,'')=COALESCE(t.project_id,'') "
                           "WHERE e.repository=? AND e.interaction_id=?", (config.repository, key)).fetchone()
            if not e or not e["task_id"]:
                return
            if e["kind"] not in REFLECTED:
                return
            task = tx.execute("SELECT " + TASK_FIELDS + " FROM tasks t WHERE id=?", (e["task_id"],)).fetchone()
            _record(tx, config, touched, task, key, e["kind"], e["assignment_id"], e["recorded_at"])

        for item in items:
            if not reader.finish(db, item, apply=reflect if item["kind"] in REFLECTED else None):
                raise consumer_leases.LeaseLost()
        # A missing terminal event may mean the process died. Never infer a safe retry.
        now = consumer_leases.clock(db)
        stale = db.execute(
            "SELECT " + TASK_FIELDS + ",a.id AS aid,a.status AS state,a.ended_at FROM tasks t "
            "JOIN assignments a ON a.ticket_id=t.id WHERE t.repository=? AND "
            "((t.status='running' AND a.status='running' AND a.id=t.current_assignment_id AND a.lease_until_ms<=?) "
            "OR a.status IN ('interrupted','stale')) AND NOT EXISTS "
            "(SELECT 1 FROM rsi_observations o WHERE o.repository=t.repository "
            "AND o.event_id=(CASE WHEN a.status='running' THEN 'lost' ELSE a.status END) || ':' || a.id) "
            "AND NOT EXISTS (SELECT 1 FROM rsi_task_link l WHERE l.task_id=t.id) "
            "ORDER BY a.started_at DESC LIMIT 20",
            (config.repository, database_ms(db, store.backend))).fetchall()
        for task in stale:
            aid = task["aid"]
            kind = "lost" if task["state"] == "running" else task["state"]
            _record(db, config, touched, task, kind + ":" + aid, kind, aid, task["ended_at"] or now)
        # Acceptance can arrive after worker completion, without another execution event.
        changed = db.execute("SELECT " + TASK_FIELDS + " FROM tasks t JOIN rsi_findings f ON t.id=f.task_id "
                             "WHERE f.repository=? AND t.status<>f.outcome LIMIT 50", (config.repository,)).fetchall()
        for task in changed:
            _record(db, config, touched, task, "status:" + task["id"] + ":" + task["updated_at"], "outcome",
                    task["current_assignment_id"], now)
        for task, when in touched.values():
            _refresh(db, task, when, now)
        if lease:
            lease.complete(db, len(items))
        return len(items)


def findings(store, config, actor, project=""):
    """Restrict retrieval to an individual principal and exactly one source project."""
    with store.tx(write=False) as db:
        since = consumer_leases.shift(consumer_leases.clock(db), -7 * 86400)
        rows = db.execute("SELECT f.*,w.work_id FROM rsi_findings f LEFT JOIN work_tickets w ON w.ticket_id=f.task_id "
                          "WHERE f.repository=? AND f.project=? AND f.actor=? AND f.observed_at>=? "
                          "AND NOT EXISTS (SELECT 1 FROM rsi_task_link l WHERE l.task_id=f.task_id) "
                          "ORDER BY f.observed_at DESC,f.task_id LIMIT 100",
                          (config.repository, project, actor, since)).fetchall()
        result = []
        for row in rows:
            task = db.execute("SELECT " + TASK_FIELDS + " FROM tasks t WHERE id=?", (row["task_id"],)).fetchone()
            facts = json.loads(row["evidence"])
            if (accessible(db, config, task) and task["actor"] == actor and (task["project_id"] or "") == project
                    and task["binding_version"] == facts["binding"] and task["status"] == row["outcome"]):
                if row["outcome"] in diagnostics.FAILURES:
                    # Re-project through the allowlist, including late metadata and legacy v2 rows.
                    facts["diagnostics"] = diagnostics.history(db, task)
                result.append(dict(dict(row), evidence=facts))
        return result
