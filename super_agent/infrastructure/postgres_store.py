"""Optional PostgreSQL 19 adapter (requires psycopg 3)."""

import hashlib
import json
import uuid
from ..domain.clock import now
from ..domain.errors import UserError
from .store_queries import StoreQueries
from .projects import migrate_projects
from .work_items import migrate_work_items


def check_schema(db):
    """Check the deployed schema without running even idempotent DDL."""
    row = db.execute(
        "SELECT max(version) AS v, count(*) AS n, NOT pg_is_in_recovery() AS primary_ok, "
        "(SELECT max(version) FROM ctx_schema_version) AS ctx "
        "FROM super_agent_schema_migrations WHERE version>=2").fetchone()
    if not row["primary_ok"] or (row["v"], row["n"], row["ctx"]) != (13, 12, 6):
        raise UserError("Incompatible PostgreSQL schema or read-only replica")
    names = ("runtime_coordinator", "api_v1_clients", "api_v1_requests", "message_inbox",
             "interaction_events", "interaction_versions", "interaction_counters", "memory_log_sources",
             "projects", "project_access", "tasks", "tickets", "thread_bindings", "threads", "events",
             "evaluations", "consumer_offsets", "consumer_results", "memory_log_batches",
             "memory_log_items", "memory_publishers", "interaction_access_audit", "interaction_contents")
    found = db.execute("SELECT count(*) AS n FROM pg_catalog.pg_tables "
                       "WHERE schemaname=current_schema() AND tablename=ANY(?)", (list(names),)).fetchone()
    if found["n"] != len(names):
        raise UserError("Missing PostgreSQL tables. Run --initialize-db before starting split services")
    from .job_leases import COLUMNS
    db.execute("SELECT " + ",".join(COLUMNS) + " FROM background_jobs LIMIT 0")
    db.execute("SELECT lease_until_ms FROM assignments LIMIT 0")
    db.execute("SELECT assignment_id FROM budget_entries LIMIT 0")


class PostgresStore(StoreQueries):
    backend = "postgresql"

    def __init__(self, dsn: str, *, config=None, migrate=True):
        try:
            from .postgres_pool import PostgresPool
        except ImportError as exc:
            raise UserError("PostgreSQL requires psycopg 3 and psycopg-pool. Install '.[postgres]'.") from exc
        if config is None:
            from ..config import Config
            config = Config()
        self.coordinator = None
        self.queue_wake = None
        self._pool = PostgresPool(dsn, config)
        try:
            if migrate:
                self._migrate()
            else:
                with self.tx(write=False) as db:
                    check_schema(db)
        except BaseException as exc:
            self.close()
            if not migrate and isinstance(exc, Exception) and not isinstance(exc, UserError):
                raise UserError("Cannot open prepared PostgreSQL database. Check --initialize-db and connectivity") from None
            raise

    def lock_event_key(self, db, source, external_id):
        """Serialize duplicate admission across independent PostgreSQL connections.

        A stable 64-bit key is derived locally; advisory locks are transaction
        scoped and do not add persistent rows or alter the event schema.
        """
        self._lock_key(db, f"{source}\0{external_id}")

    def lock_thread_key(self, db, thread_key):
        self._lock_key(db, f"\0thread\0{thread_key}")

    def lock_thread(self, db, thread_id):
        db.execute("SELECT id FROM threads WHERE id=? FOR NO KEY UPDATE", (thread_id,))

    def lock_subscription(self, db, subscription_id):
        db.execute("SELECT id FROM subscriptions WHERE id=? FOR UPDATE", (subscription_id,))

    def lock_task(self, db, task_id):
        db.execute("SELECT id FROM tasks WHERE id=? FOR NO KEY UPDATE", (task_id,))

    @staticmethod
    def _lock_key(db, key):
        key_material = key.encode("utf-8")
        lock_key = int.from_bytes(hashlib.sha256(key_material).digest()[:8], "big", signed=True)
        db.execute("SELECT pg_advisory_xact_lock(?)", (lock_key,))

    def next_queued_task(self, db, *, repository=None, ledger_id=None, peek=False):
        """Claim candidates with a PostgreSQL row lock.

        SKIP LOCKED lets concurrent workers/processes move on rather than wait
        for a row another dispatcher has already claimed. The lock is held until
        Dispatcher.claim commits its task + Assignment + Subscription writes.
        """
        columns = "id" if peek else "*"
        args = [repository] if repository else []
        query = f"SELECT {columns} FROM tasks WHERE status='queued' "
        if repository:
            query += "AND repository=? "
        if ledger_id:
            # The coordinator and the new host may disagree on local wall time.
            # Compare with the same UTC millisecond representation as the watchdog.
            query += ("AND (next_retry_at IS NULL OR next_retry_at <= "
                      "to_char(statement_timestamp() AT TIME ZONE 'UTC', "
                      "'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"+00:00\"')) ")
            # A worker may have died after the provider accepted a send. Skip this
            # ticket without consuming a retry or starving healthy tickets behind it.
            query += ("AND NOT EXISTS (SELECT 1 FROM budget_entries b WHERE b.ledger_id=? "
                      "AND b.task_id=tasks.id AND b.kind='charge' "
                      "AND (b.status IN ('pending','unknown') OR b.disputed)) ")
            args.append(ledger_id)
        else:
            query += "AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            args.append(now())
        query += "ORDER BY created_at,id LIMIT 1"
        if not peek:
            query += " FOR UPDATE SKIP LOCKED"
        return db.execute(query, tuple(args)).fetchone()

    def _migrate(self):
        statements = [
            "CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL, repository TEXT NOT NULL, payload TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL, task_id TEXT, created_at TEXT NOT NULL, UNIQUE(source,external_id))",
            "CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id), repository TEXT NOT NULL, actor TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT, workspace TEXT)",
            "CREATE TABLE IF NOT EXISTS logs (seq BIGSERIAL PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(status,created_at)",
            "CREATE INDEX IF NOT EXISTS task_logs ON logs(task_id,seq)",
            "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, external_key TEXT UNIQUE, title TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY REFERENCES tasks(id), thread_id TEXT NOT NULL REFERENCES threads(id), status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS tickets_thread ON tickets(thread_id,created_at)",
            "CREATE TABLE IF NOT EXISTS thread_events (seq BIGSERIAL PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), event_id TEXT NOT NULL REFERENCES events(id), kind TEXT NOT NULL, received_at TEXT NOT NULL, UNIQUE(thread_id,event_id))",
            "CREATE INDEX IF NOT EXISTS thread_events_order ON thread_events(thread_id,seq)",
            "CREATE INDEX IF NOT EXISTS thread_events_lookup ON thread_events(event_id)",
            "CREATE TABLE IF NOT EXISTS mandates (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id), scope TEXT NOT NULL, permissions_json TEXT NOT NULL, expires_at TEXT, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS assignments (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id), executor_type TEXT NOT NULL, worker_id TEXT NOT NULL, session_id TEXT, status TEXT NOT NULL, attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, ended_at TEXT, error TEXT, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS assignments_ticket ON assignments(ticket_id,created_at)",
            "CREATE INDEX IF NOT EXISTS assignments_running ON assignments(status,heartbeat_at)",
            "CREATE TABLE IF NOT EXISTS assignment_attempts (id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL REFERENCES assignments(id), attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL, error TEXT)",
            "CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), assignment_id TEXT NOT NULL REFERENCES assignments(id), event_filter TEXT NOT NULL, status TEXT NOT NULL, last_event_seq BIGINT NOT NULL DEFAULT 0, created_at TEXT NOT NULL, UNIQUE(assignment_id,thread_id))",
            "CREATE TABLE IF NOT EXISTS evaluations (id TEXT PRIMARY KEY, trigger_id TEXT NOT NULL REFERENCES events(id), thread_id TEXT, decision TEXT NOT NULL, reason TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, topic TEXT NOT NULL, aggregate_id TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT)",
            "CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status,created_at)",
            "CREATE INDEX IF NOT EXISTS mandate_latest ON mandates(ticket_id,created_at DESC)",
            "CREATE INDEX IF NOT EXISTS evaluation_latest ON evaluations(trigger_id,created_at DESC)",
            "CREATE INDEX IF NOT EXISTS attempts_by_assignment ON assignment_attempts(assignment_id)",
            "CREATE TABLE IF NOT EXISTS artifacts (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id), assignment_id TEXT, uri TEXT NOT NULL, sha256 TEXT, kind TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS rsi_metrics (id TEXT PRIMARY KEY, generated_at TEXT NOT NULL, metrics_json TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS rsi_experiments (id TEXT PRIMARY KEY, name TEXT NOT NULL, hypothesis TEXT NOT NULL, baseline_version TEXT NOT NULL, variant_json TEXT NOT NULL, baseline_metrics_json TEXT, variant_metrics_json TEXT, evaluation_notes TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS outbound_deliveries (id TEXT PRIMARY KEY, outbox_id TEXT NOT NULL REFERENCES outbox(id), ticket_id TEXT, thread_id TEXT, channel TEXT NOT NULL, milestone TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE, payload_json TEXT NOT NULL, rendered_body TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, next_retry_at TEXT, last_error TEXT, created_at TEXT NOT NULL, delivered_at TEXT)",
            "CREATE INDEX IF NOT EXISTS outbound_deliveries_due ON outbound_deliveries(status,next_retry_at,created_at)",
            "CREATE TABLE IF NOT EXISTS memory_entries (id TEXT PRIMARY KEY, repository TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '', source_ticket_id TEXT, source_thread_id TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS memory_entries_repo ON memory_entries(repository,status,updated_at)",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS project_id TEXT",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS owner_id TEXT",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'project'",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS subject_id TEXT",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS memory_key TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 1",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS source_event_seq BIGINT NOT NULL DEFAULT 0",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS evidence_json TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE memory_entries ADD COLUMN IF NOT EXISTS supersedes_id TEXT",
            "CREATE INDEX IF NOT EXISTS memory_entries_scope_key ON memory_entries(repository,scope,subject_id,memory_key,status)",
            "CREATE UNIQUE INDEX IF NOT EXISTS memory_entries_active_owner_key ON memory_entries(repository,scope,subject_id,memory_key,owner_id) WHERE owner_id IS NOT NULL AND memory_key<>'' AND status IN ('approved','active')",
            "CREATE TABLE IF NOT EXISTS background_jobs (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), task_id TEXT, label TEXT NOT NULL, mode TEXT NOT NULL, command_json TEXT NOT NULL, cwd TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, exit_code INTEGER, output_tail_json TEXT NOT NULL DEFAULT '[]', output_bytes INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS background_jobs_thread ON background_jobs(thread_id,started_at)",
            "CREATE TABLE IF NOT EXISTS realtime_events (seq BIGSERIAL PRIMARY KEY, thread_id TEXT NOT NULL, event_type TEXT NOT NULL, origin_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS realtime_events_thread ON realtime_events(thread_id,seq)",
            "CREATE TABLE IF NOT EXISTS worker_nodes (worker_id TEXT PRIMARY KEY, role TEXT NOT NULL, pid INTEGER, status TEXT NOT NULL, last_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "ALTER TABLE threads ADD COLUMN IF NOT EXISTS last_worktree TEXT",
            "ALTER TABLE threads ADD COLUMN IF NOT EXISTS last_branch TEXT",
            "ALTER TABLE threads ADD COLUMN IF NOT EXISTS last_conversation_id TEXT",
            "ALTER TABLE threads ADD COLUMN IF NOT EXISTS summary TEXT",
            "ALTER TABLE threads ADD COLUMN IF NOT EXISTS last_snapshot_id TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS progress_at TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS last_output_bytes BIGINT NOT NULL DEFAULT 0",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS worktree_branch TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS parent_conversation_id TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS nudge_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS last_nudge_at TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS nudge_log_cursor TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS lease_until_ms BIGINT",
            # Phase 4: verifiable progress — liveness/output/effective progress are distinct.
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS effective_progress_at TEXT",
            "ALTER TABLE assignments ADD COLUMN IF NOT EXISTS progress_evidence TEXT",
            # Phase 4: bounded recovery — failure category and next eligible time.
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS next_retry_at TEXT",
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS failure_category TEXT",
            # P1: the assignment that currently owns a running/pausing task.
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS current_assignment_id TEXT",
            "ALTER TABLE evaluations ADD COLUMN IF NOT EXISTS confidence DOUBLE PRECISION",
            "ALTER TABLE evaluations ADD COLUMN IF NOT EXISTS plan_json TEXT",
            # Phase 6: one assignment may subscribe to several related Threads.
            "ALTER TABLE subscriptions DROP CONSTRAINT IF EXISTS subscriptions_assignment_id_key",
            "CREATE UNIQUE INDEX IF NOT EXISTS subscriptions_assignment_thread_unique ON subscriptions(assignment_id,thread_id)",
            "UPDATE assignments SET progress_at = heartbeat_at WHERE progress_at IS NULL",
            "UPDATE assignments SET effective_progress_at = progress_at WHERE effective_progress_at IS NULL",
            "CREATE TABLE IF NOT EXISTS super_agent_schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)",
        ]
        from ..runtime.context.storage import migrate_context_schema
        from .inbox_store import migrate_inbox
        from .budget_schema import migrate_budget
        from .coordinator import DDL as coordination_ddl

        with self.tx() as db:
            # Serialize schema initialization across runtimes, including on an empty database.
            self._lock_key(db, "\0schema\0super-agent")
            for statement in statements:
                db.execute(statement)
            migrate_context_schema(db, "postgresql")
            self._backfill_legacy_tasks(db)
            migrate_inbox(db)
            migrate_budget(db)
            db.execute(coordination_ddl)
            from .job_leases import migrate as migrate_jobs
            migrate_jobs(db, self.backend)
            for version in range(2, 14):
                db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) "
                           "VALUES(?,CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING", (version,))

    def _backfill_legacy_tasks(self, db=None):
        """Create Thread/Ticket records for legacy tasks.

        When a transaction connection is supplied, participate in the caller's
        transaction. This is used by the SQLite migration utility to make copied
        rows and legacy backfill atomic. Without one, retain the normal startup
        behavior and manage a transaction here.
        """
        if db is None:
            with self.tx() as transaction:
                self._backfill_legacy_tasks(transaction)
            return
        rows = db.execute(
            "SELECT t.*,e.source,e.external_id FROM tasks t JOIN events e ON e.id=t.event_id "
            "LEFT JOIN tickets tk ON tk.id=t.id WHERE tk.id IS NULL"
        ).fetchall()
        for row in rows:
            thread_id = uuid.uuid4().hex
            db.execute("INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                       (thread_id, f"legacy:{row['source']}:{row['external_id']}", row['title'], "active", row['created_at'], row['updated_at']))
            db.execute("INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (row['id'], thread_id, row['status'], row['created_at'], row['updated_at']))
            db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                       (thread_id, row['event_id'], "issue", row['created_at']))
            db.execute("INSERT INTO mandates(id,ticket_id,scope,permissions_json,created_at) VALUES(?,?,?,?,?)",
                       (uuid.uuid4().hex, row['id'], row['repository'], json.dumps(["simulation.execute"]), row['created_at']))

        migrate_work_items(db, "postgres")
        migrate_projects(db, "postgres")

    def tx(self, *, write=True):
        if write and self.coordinator and not self._pool.in_transaction():
            return self.coordinator.transaction(self._pool)
        return self._pool.transaction(write=write)

    def independent_tx(self):
        """A pre-send commit must never be an inner savepoint."""
        if self._pool.in_transaction():
            raise RuntimeError("Cannot send a model request inside an existing transaction")
        return self.tx()

    def _read(self):
        return self._pool.read()

    def database_metrics(self):
        return self._pool.metrics()

    def monitor_tx(self):
        return self._pool.transaction(write=False, timeout=0.25)

    def check_database(self, timeout):
        with self._pool.transaction(write=False, timeout=timeout) as db:
            db.execute("SELECT 1").fetchone()

    def start_queue_wake(self, dsn, config, event=None):
        if config.postgres_queue_notifications and self.queue_wake is None:
            from .queue_wake import QueueWake
            self.queue_wake = QueueWake(self, dsn, config, event)
            self.queue_wake.start()

    def close(self):
        try:
            if self.queue_wake:
                self.queue_wake.close()
            self._pool.close()
        finally:
            if self.coordinator:
                self.coordinator.close()
