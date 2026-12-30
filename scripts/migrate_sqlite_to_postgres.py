"""Safely preflight or migrate a legacy SQLite state database to PostgreSQL.

The default is a read-only preflight. Pass --apply to write data. The target
PostgreSQL database must be empty; the script never silently ignores conflicts.
Stop Super-agent first and create verified backups of both databases.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.infrastructure.interactions import INTERACTION_TABLES
from super_agent.infrastructure.memory_versions import seed_baseline
from super_agent.infrastructure.rsi_store import TABLES as RSI_TABLES
from super_agent.runtime.context.memory_trials import seed_trial_history

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError as exc:
    raise SystemExit("PostgreSQL migration requires psycopg 3 in this Python runtime") from exc

TABLE_ORDER = (
    "projects", "project_access",
    "events", "tasks", "logs", "threads", "tickets", "thread_events", "mandates",
    "thread_bindings", "draft_index", "recovery_choices", "execution_bindings", "task_baseline_migrations",
    "assignments", "assignment_attempts", "subscriptions", "evaluations", "outbox",
    "outbound_deliveries", "artifacts", "rsi_metrics", "rsi_experiments", "memory_entries",
    *RSI_TABLES, "background_jobs", "realtime_events", "worker_nodes",
    "task_pauses", "work_items", "work_tickets", "work_aliases", "work_focus",
    "sidebar_deletions", "delivery_checks",
    "ctx_info", "ctx_candidates", "ctx_memory_events", "ctx_memory_progress",
    "ctx_memory_trial_progress", "ctx_memory_trial_results", *INTERACTION_TABLES,
    "message_inbox", "task_directives", "api_v1_clients", "api_v1_requests",
    "ctx_task_states", "ctx_instructions", "ctx_events", "ctx_intents",
    "ctx_dependencies", "ctx_workset", "ctx_pins", "ctx_checkpoints", "ctx_artifacts", "ctx_session_entries",
)
SEQUENCE_TABLES = ("logs", "thread_events", "realtime_events")


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def inspect_sqlite(sqlite_path: Path):
    if not sqlite_path.is_file():
        raise FileNotFoundError(sqlite_path)
    source = sqlite3.connect(str(sqlite_path), timeout=30)
    source.row_factory = sqlite3.Row
    integrity = source.execute("PRAGMA quick_check").fetchone()
    if not integrity or integrity[0] != "ok":
        source.close()
        raise RuntimeError(f"SQLite quick_check failed: {integrity[0] if integrity else 'no result'}")
    fk_errors = source.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        source.close()
        raise RuntimeError(f"SQLite foreign_key_check found {len(fk_errors)} violation(s)")
    existing_tables = {
        row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    counts = {}
    for table in TABLE_ORDER:
        if table in existing_tables:
            counts[table] = int(source.execute(f"SELECT COUNT(*) FROM {_quote_identifier(table)}").fetchone()[0])
    if not {"events", "tasks"}.issubset(existing_tables):
        source.close()
        raise RuntimeError("SQLite source is missing required events/tasks tables")
    return source, existing_tables, counts


def migrate(sqlite_path: Path, dsn: str, apply: bool = False):
    source, existing_tables, source_counts = inspect_sqlite(sqlite_path)
    target = None
    probe = None
    try:
        # The default preflight must not invoke PostgresStore: its constructor
        # applies schema DDL. Probe PostgreSQL directly so preflight itself is
        # read-only, even when the destination database has not been initialized.
        probe = psycopg.connect(dsn, row_factory=dict_row, autocommit=True, target_session_attrs="read-write")
        object_count = int(probe.execute(
            "SELECT COUNT(*) AS n FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname NOT IN ('pg_catalog','information_schema') "
            "AND c.relkind IN ('r','p','v','m','S','f')"
        ).fetchone()["n"])
        if object_count:
            raise RuntimeError(
                "Refusing to migrate into a PostgreSQL database that already contains user relations. "
                f"Found {object_count} relation(s). Use a fresh, dedicated target database."
            )
        probe.close()
        probe = None

        print("SQLite integrity: ok")
        print("PostgreSQL target: no user relations found; read-only preflight")
        for table, count in source_counts.items():
            print(f"  {table}: {count} rows")
        if not apply:
            return {"mode": "preflight", "source_counts": source_counts, "copied": {}}

        # Schema initialization happens only for the explicit --apply path.
        target = PostgresStore(dsn)
        copied = {}
        with target.tx() as db:
            # Exclude concurrent writers between the empty-target check and the copy.
            db.execute("LOCK TABLE " + ", ".join(TABLE_ORDER) + " IN SHARE ROW EXCLUSIVE MODE")
            if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in TABLE_ORDER):
                raise RuntimeError("Target became non-empty after preflight; refusing to migrate.")
            for table in TABLE_ORDER:
                if table not in existing_tables:
                    continue
                columns = [row[1] for row in source.execute(f"PRAGMA table_info({_quote_identifier(table)})")]
                if not columns:
                    continue
                quoted_columns = ",".join(_quote_identifier(column) for column in columns)
                placeholders = ",".join("?" for _ in columns)
                insert_sql = f"INSERT INTO {table} ({quoted_columns}) VALUES ({placeholders})"
                inserted = 0
                for row in source.execute(f"SELECT {quoted_columns} FROM {_quote_identifier(table)}"):
                    db.execute(insert_sql, tuple(row[column] for column in columns))
                    inserted += 1
                copied[table] = inserted

            # Verify every copied source table before deriving any legacy rows.
            for table, expected in source_counts.items():
                actual = int(db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
                if actual != expected:
                    raise RuntimeError(
                        f"Row-count validation failed for {table}: source={expected}, target={actual}"
                    )

            # Convert legacy Tasks that predate the Thread/Ticket model in the
            # same transaction as the copy, so a failure cannot leave a partial migration.
            target._backfill_legacy_tasks(db)
            if "memory_evidence" not in existing_tables:
                seed_baseline(db, "postgresql")
            if "ctx_memory_trial_progress" not in existing_tables:
                seed_trial_history(db)

            for table in SEQUENCE_TABLES:
                if table in existing_tables:
                    db.execute(
                        f"SELECT setval(pg_get_serial_sequence('{table}','seq'), "
                        f"COALESCE((SELECT MAX(seq) FROM {table}),1), "
                        f"(SELECT MAX(seq) IS NOT NULL FROM {table}))"
                    )

        # Verify copied records after commit; source remains untouched.
        final_counts = {}
        with target.tx(write=False) as db:
            for table, expected in source_counts.items():
                actual = int(db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
                if actual < expected:
                    raise RuntimeError(
                        f"Post-migration validation failed for {table}: source={expected}, target={actual}"
                    )
                final_counts[table] = actual
        return {"mode": "applied", "source_counts": source_counts, "copied": copied, "target_counts": final_counts}
    finally:
        source.close()
        if probe is not None:
            probe.close()
        if target is not None:
            target.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, default=Path("log/super-agent.sqlite")
                        if Path("log/super-agent.sqlite").exists() else Path("data/super-agent.sqlite"))
    parser.add_argument("--database-url", default=os.environ.get("SUPER_AGENT_DATABASE_URL"))
    parser.add_argument("--apply", action="store_true", help="perform the migration; default is preflight only")
    args = parser.parse_args()
    if not args.database_url:
        parser.error("provide --database-url or SUPER_AGENT_DATABASE_URL")
    result = migrate(args.sqlite, args.database_url, apply=args.apply)
    print("\nMigration result:")
    for key, value in result.items():
        print(f"{key}: {value}")
    if args.apply:
        print("Migration committed. SQLite source was not modified.")
    else:
        print("Preflight only: no application rows were copied. Add --apply after reviewing backups and counts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
