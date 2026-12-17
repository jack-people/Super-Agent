"""Additive schema shared by SQLite, PostgreSQL and legacy imports."""
import json

from .projects import add_column_if_missing


def migrate_work_items(db, backend: str = "sqlite"):
    for statement in (
        "CREATE TABLE IF NOT EXISTS delivery_checks (ticket_id TEXT PRIMARY KEY REFERENCES tickets(id), "
        "digest TEXT NOT NULL, checked_at TEXT NOT NULL, exit_code INTEGER NOT NULL, output TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS sidebar_deletions (kind TEXT NOT NULL, item_id TEXT NOT NULL, "
        "revision TEXT NOT NULL, PRIMARY KEY(kind,item_id))",
        "CREATE TABLE IF NOT EXISTS task_pauses (ticket_id TEXT PRIMARY KEY REFERENCES tickets(id), "
        "outcome TEXT NOT NULL, cursor_seq BIGINT NOT NULL, stage INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS work_items (id TEXT PRIMARY KEY REFERENCES tickets(id), "
        "repository TEXT NOT NULL, owner TEXT NOT NULL, goal TEXT NOT NULL, project_id TEXT)",
        "CREATE TABLE IF NOT EXISTS work_tickets (ticket_id TEXT PRIMARY KEY REFERENCES tickets(id), "
        "work_id TEXT NOT NULL REFERENCES work_items(id))",
        "CREATE INDEX IF NOT EXISTS work_history ON work_tickets(work_id)",
        "CREATE INDEX IF NOT EXISTS work_owner ON work_items(repository,owner)",
        "CREATE TABLE IF NOT EXISTS work_aliases (work_id TEXT REFERENCES work_items(id), "
        "alias TEXT NOT NULL, PRIMARY KEY(work_id,alias))",
        "CREATE TABLE IF NOT EXISTS work_focus (thread_id TEXT REFERENCES threads(id), actor TEXT NOT NULL, "
        "work_id TEXT NOT NULL REFERENCES work_items(id), PRIMARY KEY(thread_id,actor))",
    ):
        db.execute(statement)
    # Legacy v1 databases already have work_items without the project scope column.
    # Add it before attach() inserts to that column; migrate_projects remains
    # idempotent and still owns the shared project-scope schema contract.
    add_column_if_missing(db, "work_items", "project_id", "TEXT", backend)
    rows = db.execute(
        "SELECT t.id,t.repository,t.actor,v.plan_json FROM tasks t JOIN tickets k ON k.id=t.id "
        "LEFT JOIN evaluations v ON v.trigger_id=t.event_id LEFT JOIN work_tickets l ON l.ticket_id=t.id "
        "WHERE l.ticket_id IS NULL ORDER BY t.created_at,t.id"
    ).fetchall()
    for row in rows:
        try:
            plan = json.loads(row["plan_json"] or "{}")
        except ValueError:
            plan = {}
        source = plan.get("resume_source") if isinstance(plan, dict) else None
        link = db.execute(
            "SELECT l.work_id FROM work_tickets l JOIN tasks t ON t.id=l.ticket_id "
            "WHERE t.id=? AND t.repository=? AND t.actor=?",
            (source, row["repository"], row["actor"]),
        ).fetchone() if isinstance(source, str) else None
        attach(db, row["id"], link["work_id"] if link else None)


def attach(db, ticket_id, work_id, project_id=None):
    if not work_id:
        db.execute("INSERT INTO work_items(id,repository,owner,goal,project_id) "
                   "SELECT id,repository,actor,text,? FROM tasks WHERE id=? ON CONFLICT DO NOTHING", (project_id, ticket_id))
    db.execute("INSERT INTO work_tickets(ticket_id,work_id) VALUES(?,?) ON CONFLICT DO NOTHING",
               (ticket_id, work_id or ticket_id))
