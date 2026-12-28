"""Additive project scope schema, dual-store migration, and legacy inventory."""
from __future__ import annotations

import json
import re

from ..domain.clock import now

_SHA_RE = re.compile(r"[0-9a-f]{40,64}")


def active_for_admission(db, backend, project_id):
    """Hold the active binding through commit. Concurrent admissions can share it."""
    # SQLite write transactions already use BEGIN IMMEDIATE.
    lock = " FOR SHARE" if backend == "postgresql" else ""
    return db.execute(
        "SELECT root_ref,binding_version,kind FROM projects WHERE id=? AND status='active'" + lock,
        (project_id,),
    ).fetchone()


def _existing_columns(db, table: str, backend: str) -> set[str]:
    if backend == "postgres":
        rows = db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?",
            (table,),
        ).fetchall()
        return {row["column_name"] for row in rows}
    rows = db.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"] for row in rows}


def add_column_if_missing(db, table: str, column: str, definition: str, backend: str) -> None:
    """Add a column to either store without assuming a pre-existing legacy table."""
    if column in _existing_columns(db, table, backend):
        return
    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def migrate_projects(db, backend: str = "sqlite") -> None:
    """Create project-isolation tables and additive scope columns idempotently."""
    statements = (
        "CREATE TABLE IF NOT EXISTS projects ("
        "id TEXT PRIMARY KEY, "
        "repository TEXT NOT NULL, "
        "owner TEXT NOT NULL, "
        "kind TEXT NOT NULL, "
        "display_name TEXT NOT NULL, "
        "root_ref TEXT NOT NULL, "
        "binding_version INTEGER NOT NULL DEFAULT 1, "
        "status TEXT NOT NULL, "
        "request_id TEXT, "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS projects_repo_owner_status ON projects(repository, owner, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS projects_owner_request ON projects(owner, repository, request_id) "
        "WHERE request_id IS NOT NULL AND request_id <> ''",
        "CREATE TABLE IF NOT EXISTS project_access ("
        "project_id TEXT NOT NULL REFERENCES projects(id), "
        "principal TEXT NOT NULL, "
        "source TEXT NOT NULL, "
        "role TEXT NOT NULL DEFAULT 'owner', "
        "version INTEGER NOT NULL DEFAULT 1, "
        "created_at TEXT NOT NULL, "
        "PRIMARY KEY(project_id, principal, source))",
        "CREATE INDEX IF NOT EXISTS project_access_principal ON project_access(principal, source, project_id)",
        "CREATE TABLE IF NOT EXISTS thread_bindings ("
        "thread_id TEXT PRIMARY KEY REFERENCES threads(id), "
        "project_id TEXT REFERENCES projects(id), "
        "owner TEXT NOT NULL DEFAULT '', "
        "source TEXT NOT NULL DEFAULT '', "
        "scope_status TEXT NOT NULL DEFAULT 'unbound', "
        "revision INTEGER NOT NULL DEFAULT 1, "
        "updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS thread_bindings_project ON thread_bindings(project_id, owner, source)",
        "CREATE TABLE IF NOT EXISTS draft_index ("
        "draft_id TEXT PRIMARY KEY, "
        "thread_id TEXT NOT NULL REFERENCES threads(id), "
        "project_id TEXT REFERENCES projects(id), "
        "actor TEXT NOT NULL, "
        "source TEXT NOT NULL, "
        "work_id TEXT, "
        "latest_event_id TEXT NOT NULL, "
        "revision INTEGER NOT NULL DEFAULT 1, "
        "status TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS draft_index_lookup ON draft_index(thread_id, actor, source, updated_at)",
        "CREATE TABLE IF NOT EXISTS recovery_choices ("
        "choice_id TEXT PRIMARY KEY, "
        "principal TEXT NOT NULL, "
        "source TEXT NOT NULL, "
        "thread_id TEXT, "
        "project_id TEXT REFERENCES projects(id), "
        "target_kind TEXT NOT NULL, "
        "target_id TEXT NOT NULL, "
        "expected_revision INTEGER NOT NULL DEFAULT 1, "
        "expires_at TEXT NOT NULL, "
        "consumed_event_id TEXT, "
        "created_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS recovery_choices_lookup ON recovery_choices(principal, source, expires_at)",
        "CREATE TABLE IF NOT EXISTS execution_bindings ("
        "task_id TEXT PRIMARY KEY REFERENCES tasks(id), "
        "assignment_id TEXT NOT NULL DEFAULT '', "
        "attempt INTEGER NOT NULL DEFAULT 0, "
        "project_id TEXT REFERENCES projects(id), "
        "binding_version INTEGER NOT NULL DEFAULT 1, "
        "base_commit TEXT NOT NULL DEFAULT '', "
        "workspace_ref TEXT NOT NULL DEFAULT '', "
        "snapshot_id TEXT NOT NULL DEFAULT '', "
        "digest TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS execution_bindings_project ON execution_bindings(project_id, task_id)",
        "CREATE TABLE IF NOT EXISTS worker_worktrees ("
        "assignment_id TEXT PRIMARY KEY REFERENCES assignments(id), task_id TEXT NOT NULL REFERENCES tasks(id), "
        "project_id TEXT NOT NULL REFERENCES projects(id), binding_version INTEGER NOT NULL, "
        "base_commit TEXT NOT NULL, branch TEXT NOT NULL, admin_id TEXT NOT NULL, fingerprint TEXT NOT NULL, "
        "node TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS worker_worktrees_due ON worker_worktrees(node,state,updated_at)",
        "CREATE TABLE IF NOT EXISTS task_baseline_migrations ("
        "task_id TEXT PRIMARY KEY REFERENCES tasks(id), "
        "status TEXT NOT NULL, "
        "base_commit TEXT NOT NULL DEFAULT '', "
        "source TEXT NOT NULL DEFAULT '', "
        "evidence_ref TEXT NOT NULL DEFAULT '', "
        "updated_at TEXT NOT NULL)",
    )
    for stmt in statements:
        db.execute(stmt)

    add_column_if_missing(db, "work_items", "project_id", "TEXT", backend)
    add_column_if_missing(db, "tasks", "project_id", "TEXT", backend)
    add_column_if_missing(db, "tasks", "binding_version", "INTEGER NOT NULL DEFAULT 0", backend)
    add_column_if_missing(db, "tasks", "base_commit", "TEXT NOT NULL DEFAULT ''", backend)
    add_column_if_missing(db, "events", "project_id", "TEXT", backend)
    add_column_if_missing(db, "memory_entries", "project_id", "TEXT", backend)
    add_column_if_missing(db, "memory_entries", "owner_id", "TEXT", backend)
    add_column_if_missing(db, "memory_entries", "scope", "TEXT NOT NULL DEFAULT 'project'", backend)
    add_column_if_missing(db, "memory_entries", "subject_id", "TEXT", backend)
    add_column_if_missing(db, "memory_entries", "memory_key", "TEXT NOT NULL DEFAULT ''", backend)
    add_column_if_missing(db, "memory_entries", "revision", "INTEGER NOT NULL DEFAULT 1", backend)
    add_column_if_missing(db, "memory_entries", "source_event_seq", "BIGINT NOT NULL DEFAULT 0", backend)
    add_column_if_missing(db, "memory_entries", "evidence_json", "TEXT NOT NULL DEFAULT '[]'", backend)
    add_column_if_missing(db, "memory_entries", "supersedes_id", "TEXT", backend)

    for idx in (
        "CREATE INDEX IF NOT EXISTS work_items_project ON work_items(repository, owner, project_id)",
        "CREATE INDEX IF NOT EXISTS tasks_project_actor_status ON tasks(project_id, actor, status, created_at)",
        "CREATE INDEX IF NOT EXISTS tasks_active_repo ON tasks(repository,project_id) "
        "WHERE status IN ('running','pausing')",
        "CREATE INDEX IF NOT EXISTS memory_entries_project ON memory_entries(repository, project_id, status)",
        "CREATE INDEX IF NOT EXISTS memory_entries_scope_key ON memory_entries(repository, scope, subject_id, memory_key, status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS memory_entries_active_owner_key ON memory_entries(repository, scope, subject_id, memory_key, owner_id) WHERE owner_id IS NOT NULL AND memory_key<>'' AND status IN ('approved','active')",
    ):
        db.execute(idx)


def _empty_baseline_rows(db) -> list[dict]:
    """Project-scoped tasks whose fixed baseline is still empty (legacy rows before W3)."""
    rows = db.execute(
        "SELECT t.id, t.project_id, t.binding_version, t.event_id, t.status, t.base_commit "
        "FROM tasks t WHERE t.project_id IS NOT NULL AND t.project_id<>'' "
        "AND (t.base_commit IS NULL OR t.base_commit='') ORDER BY t.created_at, t.id"
    ).fetchall()
    return [dict(row) for row in rows]


def _baseline_evidence(db, task: dict) -> tuple[dict[str, list[tuple[str, str]]], bool]:
    """Collect commit evidence for a task from trusted approval and execution records."""
    commits: dict[str, list[tuple[str, str]]] = {}

    def add(commit: str, source: str, ref: str) -> None:
        value = str(commit or "").strip()
        if _SHA_RE.fullmatch(value):
            commits.setdefault(value, []).append((source, ref))

    event_id = str(task.get("event_id") or "")
    if event_id:
        for row in db.execute(
            "SELECT id, plan_json FROM evaluations WHERE trigger_id=? ORDER BY created_at, id", (event_id,)
        ).fetchall():
            try:
                plan = json.loads(row["plan_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(plan, dict):
                continue
            plan_project = str(plan.get("project_id") or "")
            if plan_project and plan_project != str(task.get("project_id") or ""):
                continue
            add(plan.get("base_commit"), "approval", f"evaluation:{row['id']}")
            auth = plan.get("resume_authorization")
            if isinstance(auth, dict) and str(auth.get("project_id") or "") == str(task.get("project_id") or ""):
                add(auth.get("base_commit"), "approval", f"evaluation:{row['id']}")

    task_version = int(task.get("binding_version") or 0)
    for row in db.execute(
        "SELECT base_commit, project_id, binding_version FROM execution_bindings WHERE task_id=?",
        (task["id"],),
    ).fetchall():
        if str(row["project_id"] or "") != str(task.get("project_id") or ""):
            continue
        if task_version and int(row["binding_version"] or 0) != task_version:
            continue
        add(row["base_commit"], "execution_binding", f"execution_bindings:{task['id']}")

    executed = bool(db.execute(
        "SELECT 1 FROM assignments WHERE ticket_id=? LIMIT 1", (task["id"],)
    ).fetchone())
    return commits, executed


def _classify_empty_baseline(db, task: dict, confirmations: dict | None = None) -> dict:
    commits, executed = _baseline_evidence(db, task)
    confirmed = str((confirmations or {}).get(task["id"]) or "").strip()
    if not _SHA_RE.fullmatch(confirmed):
        confirmed = ""
    if len(commits) == 1:
        commit = next(iter(commits))
        source, ref = commits[commit][0]
        return {
            "task_id": task["id"], "status": "backfilled", "base_commit": commit,
            "source": source, "evidence_ref": ref, "executed": executed,
        }
    if len(commits) > 1:
        refs = sorted({f"{src}:{ref}" for entries in commits.values() for src, ref in entries})
        return {
            "task_id": task["id"], "status": "conflict", "base_commit": "",
            "source": "conflict", "evidence_ref": ";".join(refs), "executed": executed,
        }
    if confirmed:
        return {
            "task_id": task["id"], "status": "confirmed", "base_commit": confirmed,
            "source": "manual_confirmation", "evidence_ref": "operator", "executed": executed,
        }
    return {
        "task_id": task["id"], "status": "pending", "base_commit": "",
        "source": "none", "evidence_ref": "", "executed": executed,
    }


def inventory_legacy_data(db) -> dict:
    """Read-only inventory of existing records and missing project bindings."""
    threads_total = db.execute("SELECT COUNT(*) AS c FROM threads").fetchone()["c"]
    tasks_total = db.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
    tasks_missing_project = db.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE project_id IS NULL OR project_id=''"
    ).fetchone()["c"]
    active_tasks = db.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE status IN ('queued','running','pausing','paused')"
    ).fetchone()["c"]
    work_items_missing = db.execute(
        "SELECT COUNT(*) AS c FROM work_items WHERE project_id IS NULL OR project_id=''"
    ).fetchone()["c"]
    memory_missing = db.execute(
        "SELECT COUNT(*) AS c FROM memory_entries WHERE project_id IS NULL OR project_id=''"
    ).fetchone()["c"]
    mixed_threads = db.execute(
        "SELECT COUNT(*) AS c FROM ("
        "SELECT tk.thread_id FROM tickets tk JOIN tasks t ON t.id=tk.id "
        "GROUP BY tk.thread_id HAVING COUNT(DISTINCT COALESCE(t.project_id,'')) > 1 OR COUNT(DISTINCT t.repository) > 1"
        ") sub"
    ).fetchone()["c"]
    unresolved_threads = db.execute(
        "SELECT COUNT(*) AS c FROM thread_bindings WHERE scope_status='legacy_unresolved'"
    ).fetchone()["c"]
    # Bind the LIKE pattern as a parameter: a literal '%' inside the SQL string
    # is parsed as a placeholder by psycopg and fails on PostgreSQL.
    drafts_total = db.execute(
        "SELECT COUNT(*) AS c FROM evaluations WHERE plan_json LIKE ?",
        ('%"requirements"%',),
    ).fetchone()["c"]

    empty_rows = _empty_baseline_rows(db)
    classifications = [_classify_empty_baseline(db, row) for row in empty_rows]
    return {
        "threads_total": threads_total,
        "tasks_total": tasks_total,
        "tasks_missing_project": tasks_missing_project,
        "active_tasks": active_tasks,
        "work_items_missing_project": work_items_missing,
        "memory_missing_project": memory_missing,
        "mixed_threads": mixed_threads,
        "unresolved_threads": unresolved_threads,
        "drafts_total": drafts_total,
        "tasks_empty_base_project": len(empty_rows),
        "empty_base_unexecuted": sum(1 for c in classifications if not c["executed"]),
        "empty_base_executed": sum(1 for c in classifications if c["executed"]),
        "empty_base_with_evidence": sum(1 for c in classifications if c["status"] == "backfilled"),
        "empty_base_conflict": sum(1 for c in classifications if c["status"] == "conflict"),
        "empty_base_without_evidence": sum(1 for c in classifications if c["status"] == "pending"),
    }


def migrate_legacy_data(db, *, dry_run: bool = True, project_mappings: dict | None = None,
                        baseline_confirmations: dict | None = None) -> dict:
    """Idempotently classify or backfill legacy rows without auto-binding to dev repos."""
    mappings = dict(project_mappings or {})
    inv = inventory_legacy_data(db)
    summary = {
        "dry_run": dry_run,
        "inventory": inv,
        "threads_marked_unresolved": 0,
        "threads_bound": 0,
        "tasks_bound": 0,
        "work_items_bound": 0,
        "baseline_backfilled": 0,
        "baseline_confirmed": 0,
        "baseline_pending": 0,
        "baseline_conflicts": 0,
        "baseline_records": [],
    }
    stamp = now()
    threads = db.execute("SELECT id, updated_at FROM threads ORDER BY created_at, id").fetchall()
    for th in threads:
        tid = th["id"]
        existing = db.execute("SELECT * FROM thread_bindings WHERE thread_id=?", (tid,)).fetchone()
        if existing and existing["scope_status"] in ("bound", "legacy_unresolved"):
            continue
        rows = db.execute(
            "SELECT DISTINCT t.repository, t.actor, e.source, t.project_id, t.base_commit "
            "FROM tickets tk JOIN tasks t ON t.id=tk.id JOIN events e ON e.id=t.event_id "
            "WHERE tk.thread_id=?",
            (tid,),
        ).fetchall()
        if not rows:
            continue
        repos = {r["repository"] for r in rows}
        actors = {r["actor"] for r in rows}
        sources = {r["source"] for r in rows}
        pids = {r["project_id"] for r in rows if r["project_id"]}
        if len(repos) == 1 and len(actors) == 1 and len(pids) == 1:
            pid = next(iter(pids))
            summary["threads_bound"] += 1
            if not dry_run:
                db.execute(
                    "INSERT INTO thread_bindings(thread_id,project_id,owner,source,scope_status,revision,updated_at) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(thread_id) DO NOTHING",
                    (tid, pid, next(iter(actors)), next(iter(sources)), "bound", 1, stamp),
                )
            continue
        mapped_pid = None
        if len(repos) == 1 and len(actors) == 1:
            repo = next(iter(repos))
            actor = next(iter(actors))
            mapped_pid = mappings.get(f"{repo}:{actor}") or mappings.get(repo)
        if mapped_pid and all(r["base_commit"] for r in rows):
            proj = db.execute("SELECT id, binding_version FROM projects WHERE id=? AND status='active'", (mapped_pid,)).fetchone()
            if proj:
                summary["threads_bound"] += 1
                if not dry_run:
                    db.execute(
                        "INSERT INTO thread_bindings(thread_id,project_id,owner,source,scope_status,revision,updated_at) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(thread_id) DO NOTHING",
                        (tid, mapped_pid, next(iter(actors)), next(iter(sources)), "bound", 1, stamp),
                    )
                    db.execute(
                        "UPDATE tasks SET project_id=?, binding_version=? WHERE id IN "
                        "(SELECT id FROM tickets WHERE thread_id=?) AND (project_id IS NULL OR project_id='')",
                        (mapped_pid, proj["binding_version"], tid),
                    )
                continue
        summary["threads_marked_unresolved"] += 1
        if not dry_run:
            owner = next(iter(actors)) if len(actors) == 1 else ""
            source = next(iter(sources)) if len(sources) == 1 else ""
            db.execute(
                "INSERT INTO thread_bindings(thread_id,project_id,owner,source,scope_status,revision,updated_at) "
                "VALUES(?,NULL,?,?,?,?,?) ON CONFLICT(thread_id) DO NOTHING",
                (tid, owner, source, "legacy_unresolved", 1, stamp),
            )

    if not dry_run and mappings:
        tasks = db.execute(
            "SELECT id, repository, actor, base_commit FROM tasks WHERE project_id IS NULL OR project_id=''"
        ).fetchall()
        for t in tasks:
            pid = mappings.get(f"{t['repository']}:{t['actor']}") or mappings.get(t["repository"])
            if not pid or not t["base_commit"]:
                continue
            proj = db.execute("SELECT id, binding_version FROM projects WHERE id=? AND status='active'", (pid,)).fetchone()
            if not proj:
                continue
            summary["tasks_bound"] += 1
            db.execute(
                "UPDATE tasks SET project_id=?, binding_version=? WHERE id=?",
                (pid, proj["binding_version"], t["id"]),
            )
            db.execute(
                "UPDATE work_items SET project_id=? WHERE id IN (SELECT work_id FROM work_tickets WHERE ticket_id=?) "
                "AND (project_id IS NULL OR project_id='')",
                (pid, t["id"]),
            )

    # Historical empty-baseline backfill: only unique trusted evidence or an explicit
    # operator confirmation may fill tasks.base_commit; everything else stays pending
    # so strict claim-time binding keeps blocking it instead of guessing HEAD.
    confirmations = dict(baseline_confirmations or {})
    for row in _empty_baseline_rows(db):
        record = _classify_empty_baseline(db, row, confirmations)
        status = record["status"]
        if status == "backfilled":
            summary["baseline_backfilled"] += 1
        elif status == "confirmed":
            summary["baseline_confirmed"] += 1
        elif status == "conflict":
            summary["baseline_conflicts"] += 1
        else:
            summary["baseline_pending"] += 1
        summary["baseline_records"].append({
            "task_id": record["task_id"], "status": status,
            "base_commit": record["base_commit"], "source": record["source"],
            "evidence_ref": record["evidence_ref"], "executed": record["executed"],
        })
        if dry_run:
            continue
        if record["base_commit"] and status in ("backfilled", "confirmed"):
            db.execute(
                "UPDATE tasks SET base_commit=?, updated_at=? WHERE id=? "
                "AND (base_commit IS NULL OR base_commit='')",
                (record["base_commit"], stamp, record["task_id"]),
            )
        db.execute(
            "INSERT INTO task_baseline_migrations(task_id,status,base_commit,source,evidence_ref,updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
            "status=excluded.status, base_commit=excluded.base_commit, source=excluded.source, "
            "evidence_ref=excluded.evidence_ref, updated_at=excluded.updated_at",
            (record["task_id"], status, record["base_commit"], record["source"],
             record["evidence_ref"], stamp),
        )
    return summary
