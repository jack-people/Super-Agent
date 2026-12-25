"""Optional PostgreSQL 19 adapter (requires psycopg 3)."""
from contextlib import contextmanager
import hashlib
import json
import re
import threading
import uuid
from ..domain.clock import now
from ..domain.errors import UserError
from .store_queries import StoreQueries
from .projects import migrate_projects
from .work_items import migrate_work_items


class _ConnectionAdapter:
    def __init__(self, connection):
        self.connection = connection

    @staticmethod
    def _sql(statement):
        # The application SQL uses qmark placeholders for SQLite compatibility.
        return re.sub(r"\?", "%s", statement)

    def execute(self, statement, params=()):
        return self.connection.execute(self._sql(statement), params)


class PostgresStore(StoreQueries):
    backend = "postgresql"

    def __init__(self, dsn: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise UserError(
                "PostgreSQL mode requires psycopg 3. Run pip install '.[postgres]' from the project root."
            ) from exc
        self.lock = threading.RLock()
        self.connection = psycopg.connect(dsn, row_factory=dict_row, autocommit=True)
        self.db = _ConnectionAdapter(self.connection)
        self._migrate()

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

    def next_queued_task(self, db):
        """Claim candidates with a PostgreSQL row lock.

        SKIP LOCKED lets concurrent workers/processes move on rather than wait
        for a row another dispatcher has already claimed. The lock is held until
        Dispatcher.claim commits its task + Assignment + Subscription writes.
        """
        return db.execute(
            "SELECT * FROM tasks WHERE status='queued' "
            "AND (next_retry_at IS NULL OR next_retry_at <= %s) "
            "ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED",
            (now(),),
        ).fetchone()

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
            "CREATE TABLE IF NOT EXISTS mandates (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id), scope TEXT NOT NULL, permissions_json TEXT NOT NULL, expires_at TEXT, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS assignments (id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id), executor_type TEXT NOT NULL, worker_id TEXT NOT NULL, session_id TEXT, status TEXT NOT NULL, attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, ended_at TEXT, error TEXT, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS assignments_ticket ON assignments(ticket_id,created_at)",
            "CREATE INDEX IF NOT EXISTS assignments_running ON assignments(status,heartbeat_at)",
            "CREATE TABLE IF NOT EXISTS assignment_attempts (id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL REFERENCES assignments(id), attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL, error TEXT)",
            "CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), assignment_id TEXT NOT NULL REFERENCES assignments(id), event_filter TEXT NOT NULL, status TEXT NOT NULL, last_event_seq BIGINT NOT NULL DEFAULT 0, created_at TEXT NOT NULL, UNIQUE(assignment_id,thread_id))",
            "CREATE TABLE IF NOT EXISTS evaluations (id TEXT PRIMARY KEY, trigger_id TEXT NOT NULL REFERENCES events(id), thread_id TEXT, decision TEXT NOT NULL, reason TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, topic TEXT NOT NULL, aggregate_id TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, published_at TEXT)",
            "CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status,created_at)",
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
        with self.lock:
            for statement in statements:
                self.db.execute(statement)
            row = self.db.execute("SELECT COALESCE(MAX(version),0) AS version FROM super_agent_schema_migrations").fetchone()
            if int(row["version"]) < 2:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(2, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 3:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(3, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 4:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(4, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 5:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(5, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 6:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(6, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 7:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(7, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            if int(row["version"]) < 8:
                self.db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) VALUES(8, CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
            # Just-in-time context tables are additive and idempotent on both backends.
            from ..runtime.context.storage import migrate_context_schema
            from .inbox_store import migrate_inbox

            with self.tx() as db:
                migrate_context_schema(db, "postgresql")
                # Creates projects before v1 request mappings reference them on a fresh database.
                self._backfill_legacy_tasks(db)
                migrate_inbox(db)
                db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) "
                           "VALUES(9,CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
                db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) "
                           "VALUES(10,CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")
                db.execute("INSERT INTO super_agent_schema_migrations(version,applied_at) "
                           "VALUES(11,CURRENT_TIMESTAMP::text) ON CONFLICT(version) DO NOTHING")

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

    @contextmanager
    def tx(self, *, write=True):
        with self.lock:
            self.db.execute("BEGIN" if write else "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def close(self):
        with self.lock:
            self.connection.close()
