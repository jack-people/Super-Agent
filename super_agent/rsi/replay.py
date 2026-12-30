"""Operator-only incident counts. Open an existing database without startup or migrations."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3

from ..config import Config
from ..infrastructure.consumer_leases import clock
from . import diagnostics, incidents
from .observations import TASK_FIELDS, accessible


@contextmanager
def snapshot(sqlite_path=None):
    if sqlite_path is not None:
        uri = Path(sqlite_path).resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db
        return
    import psycopg
    from psycopg.rows import dict_row
    from ..infrastructure.postgres_pool import Transaction

    with closing(psycopg.connect(os.environ["SUPER_AGENT_DATABASE_URL"], connect_timeout=5, row_factory=dict_row,
                                 options="-c default_transaction_read_only=on -c statement_timeout=15000")) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield Transaction(conn, False, None)


def summary(db, config, actor, project=""):
    """Read a single authorized scope. Counts never include identifiers or log payloads."""
    if actor not in config.allowed_actors:
        raise ValueError("unauthorized actor")
    sqlite = isinstance(db, sqlite3.Connection)
    version = (db.execute("PRAGMA user_version").fetchone()[0] if sqlite else
               db.execute("SELECT max(version) AS v FROM super_agent_schema_migrations").fetchone()["v"])
    latest = 12 if sqlite else 14
    if version not in (latest, latest - 1):
        raise ValueError("unsupported journal version")
    exclude = (" AND NOT EXISTS (SELECT 1 FROM rsi_task_link l WHERE l.task_id=t.id)"
               if version == latest else "")
    tasks = db.execute("SELECT " + TASK_FIELDS + " FROM tasks t WHERE t.repository=? AND t.actor=? "
                       "AND COALESCE(t.project_id,'')=?" + exclude + " ORDER BY t.updated_at DESC,t.id LIMIT 101",
                       (config.repository, actor, project)).fetchall()
    now = clock(db)
    coverage, reasons = Counter(tasks=0), Counter()
    outcomes, causes = Counter(), Counter()
    counts = Counter({key: 0 for key in (incidents.INTERRUPTION, incidents.DUPLICATE, incidents.LOOP)})
    for task in tasks[:100]:
        if not accessible(db, config, task):
            continue
        issues, metrics = incidents.analyze(db, task, now)
        coverage["tasks"] += 1
        if task["status"] in diagnostics.FAILURES:
            outcomes[task["status"]] += 1
            causes[diagnostics.history(db, task)["cause"]] += 1
        coverage.update(metrics)
        coverage["unassigned_calls"] += db.execute(
            "SELECT count(*) AS n FROM interaction_events e JOIN tool_calls c ON c.interaction_id=e.interaction_id "
            "LEFT JOIN assignments a ON a.id=e.assignment_id AND a.ticket_id=e.task_id "
            "WHERE a.id IS NULL AND e.kind='tool.proposed' AND " + incidents.SCOPE,
            incidents.scope(task)).fetchone()["n"]
        counts.update(issues.keys())
        for issue in issues.values():
            reasons.update(issue["reasons"])
    return dict(schema=version, as_of=now, task_limit_reached=len(tasks) > 100, coverage=dict(coverage),
                flagged_tasks=dict(counts), reason_tasks=dict(reasons),
                diagnostics=dict(version=diagnostics.VERSION, outcomes=dict(outcomes), causes=dict(causes)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--actor", help="defaults to first configured actor")
    parser.add_argument("--project", default="", help="defaults to unbound tasks only")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--postgres", action="store_true", help="read SUPER_AGENT_DATABASE_URL")
    source.add_argument("--sqlite", type=Path)
    args = parser.parse_args()
    try:
        settings = json.loads(args.config.read_text(encoding="utf-8-sig"))
        config = Config(repository=settings["repository"], allowed_actors=settings["allowed_actors"])
        with snapshot(args.sqlite) as db:
            result = summary(db, config, args.actor or config.allowed_actors[0], args.project)
    except Exception as exc:
        # Driver and config errors can contain credentials or local identifiers.
        parser.exit(1, f"Read-only replay unavailable ({type(exc).__name__}). Check access and schema.\n")
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
