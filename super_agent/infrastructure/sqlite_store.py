"""SQLite persistence adapter with incremental schema migrations."""
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import threading
import uuid
from .store_queries import StoreQueries
from .projects import migrate_projects
from .work_items import migrate_work_items
from ..domain.clock import now
from ..domain.errors import UserError


class Store(StoreQueries):
    backend = "sqlite"

    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in range(13):
            self.db.close()
            raise UserError("unsupported database schema version")
        self._has_fts5 = False
        try:
            self._migrate()
        except BaseException:
            self.db.close()
            raise

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        cols = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _migrate_subscriptions_many_to_many(self) -> None:
        """Rebuild a legacy subscriptions table keyed by assignment alone.

        SQLite cannot drop a table-level UNIQUE constraint in place, so the
        table is recreated with UNIQUE(assignment_id, thread_id); existing rows
        and their cursors are copied unchanged.
        """
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='subscriptions'").fetchone()
        if not row or "UNIQUE(assignment_id)" not in " ".join(row[0].split()):
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "CREATE TABLE subscriptions_many_to_many ("
                "id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),"
                "assignment_id TEXT NOT NULL REFERENCES assignments(id),"
                "event_filter TEXT NOT NULL, status TEXT NOT NULL,"
                "last_event_seq INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
                "UNIQUE(assignment_id,thread_id))"
            )
            # Rows whose assignment or Thread no longer exists cannot be delivered
            # to; dropping them is safer than failing startup on a foreign key.
            self.db.execute(
                "INSERT OR IGNORE INTO subscriptions_many_to_many SELECT s.* FROM subscriptions s "
                "WHERE EXISTS(SELECT 1 FROM assignments a WHERE a.id=s.assignment_id) "
                "AND EXISTS(SELECT 1 FROM threads t WHERE t.id=s.thread_id)"
            )
            self.db.execute("DROP TABLE subscriptions")
            self.db.execute("ALTER TABLE subscriptions_many_to_many RENAME TO subscriptions")
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def _migrate(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                repository TEXT NOT NULL, payload TEXT NOT NULL, decision TEXT NOT NULL,
                reason TEXT NOT NULL, task_id TEXT, created_at TEXT NOT NULL,
                UNIQUE(source, external_id)
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
                repository TEXT NOT NULL, actor TEXT NOT NULL, title TEXT NOT NULL,
                text TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                result TEXT, error TEXT, workspace TEXT
            );
            CREATE TABLE IF NOT EXISTS logs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id), at TEXT NOT NULL,
                level TEXT NOT NULL, message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(status, created_at);
            CREATE INDEX IF NOT EXISTS task_logs ON logs(task_id, seq);
        """)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY, external_key TEXT UNIQUE, title TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tickets (
                id TEXT PRIMARY KEY REFERENCES tasks(id), thread_id TEXT NOT NULL REFERENCES threads(id),
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS tickets_thread ON tickets(thread_id, created_at);
            CREATE TABLE IF NOT EXISTS thread_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL REFERENCES threads(id),
                event_id TEXT NOT NULL REFERENCES events(id), kind TEXT NOT NULL,
                received_at TEXT NOT NULL, UNIQUE(thread_id,event_id)
            );
            CREATE INDEX IF NOT EXISTS thread_events_order ON thread_events(thread_id,seq);
            CREATE INDEX IF NOT EXISTS thread_events_lookup ON thread_events(event_id);
            CREATE TABLE IF NOT EXISTS mandates (
                id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id),
                scope TEXT NOT NULL, permissions_json TEXT NOT NULL, expires_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS assignments (
                id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id),
                executor_type TEXT NOT NULL, worker_id TEXT NOT NULL, session_id TEXT,
                status TEXT NOT NULL, attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL, ended_at TEXT, error TEXT, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS assignments_ticket ON assignments(ticket_id,created_at);
            CREATE INDEX IF NOT EXISTS assignments_running ON assignments(status,heartbeat_at);
            CREATE TABLE IF NOT EXISTS assignment_attempts (
                id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL REFERENCES assignments(id),
                attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
                status TEXT NOT NULL, error TEXT
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),
                assignment_id TEXT NOT NULL REFERENCES assignments(id),
                event_filter TEXT NOT NULL, status TEXT NOT NULL, last_event_seq INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, UNIQUE(assignment_id,thread_id)
            );
            CREATE TABLE IF NOT EXISTS evaluations (
                id TEXT PRIMARY KEY, trigger_id TEXT NOT NULL REFERENCES events(id),
                thread_id TEXT, decision TEXT NOT NULL, reason TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY, topic TEXT NOT NULL, aggregate_id TEXT NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                published_at TEXT
            );
            CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(status,created_at);
            CREATE INDEX IF NOT EXISTS mandate_latest ON mandates(ticket_id,created_at DESC);
            CREATE INDEX IF NOT EXISTS evaluation_latest ON evaluations(trigger_id,created_at DESC);
            CREATE INDEX IF NOT EXISTS attempts_by_assignment ON assignment_attempts(assignment_id);
            CREATE TABLE IF NOT EXISTS artifacts (
                id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tickets(id),
                assignment_id TEXT, uri TEXT NOT NULL, sha256 TEXT, kind TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rsi_metrics (
                id TEXT PRIMARY KEY, generated_at TEXT NOT NULL, metrics_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rsi_experiments (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, hypothesis TEXT NOT NULL,
                baseline_version TEXT NOT NULL, variant_json TEXT NOT NULL,
                baseline_metrics_json TEXT, variant_metrics_json TEXT,
                evaluation_notes TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outbound_deliveries (
                id TEXT PRIMARY KEY, outbox_id TEXT NOT NULL REFERENCES outbox(id),
                ticket_id TEXT, thread_id TEXT, channel TEXT NOT NULL,
                milestone TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
                payload_json TEXT NOT NULL, rendered_body TEXT NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3, next_retry_at TEXT,
                last_error TEXT, created_at TEXT NOT NULL, delivered_at TEXT
            );
            CREATE INDEX IF NOT EXISTS outbound_deliveries_due ON outbound_deliveries(status, next_retry_at, created_at);
            CREATE TABLE IF NOT EXISTS memory_entries (
                id TEXT PRIMARY KEY, repository TEXT NOT NULL, kind TEXT NOT NULL,
                title TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '',
                source_ticket_id TEXT, source_thread_id TEXT, status TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS memory_entries_repo ON memory_entries(repository, status, updated_at);
            CREATE TABLE IF NOT EXISTS background_jobs (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),
                task_id TEXT, label TEXT NOT NULL, mode TEXT NOT NULL,
                command_json TEXT NOT NULL, cwd TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, finished_at TEXT, exit_code INTEGER,
                output_tail_json TEXT NOT NULL DEFAULT '[]', output_bytes INTEGER NOT NULL DEFAULT 0,
                error TEXT, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS background_jobs_thread ON background_jobs(thread_id, started_at);
            CREATE TABLE IF NOT EXISTS realtime_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
                event_type TEXT NOT NULL, origin_id TEXT NOT NULL,
                payload_json TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS realtime_events_thread ON realtime_events(thread_id, seq);
            CREATE TABLE IF NOT EXISTS worker_nodes (
                worker_id TEXT PRIMARY KEY, role TEXT NOT NULL, pid INTEGER,
                status TEXT NOT NULL, last_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
        """)
        try:
            self.db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_entries_fts USING fts5(entry_id UNINDEXED, title, content, tags)"
            )
            self._has_fts5 = True
        except sqlite3.OperationalError:
            self._has_fts5 = False

        self._ensure_column("threads", "last_worktree", "TEXT")
        self._ensure_column("threads", "last_branch", "TEXT")
        self._ensure_column("threads", "last_conversation_id", "TEXT")
        self._ensure_column("threads", "summary", "TEXT")
        self._ensure_column("threads", "last_snapshot_id", "TEXT")
        self._ensure_column("assignments", "progress_at", "TEXT")
        self._ensure_column("assignments", "last_output_bytes", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("assignments", "worktree_branch", "TEXT")
        self._ensure_column("assignments", "parent_conversation_id", "TEXT")
        self._ensure_column("assignments", "nudge_count", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("assignments", "last_nudge_at", "TEXT")
        self._ensure_column("assignments", "nudge_log_cursor", "TEXT")
        self._ensure_column("assignments", "lease_until_ms", "INTEGER")
        # Phase 4: verifiable progress — keep liveness/output/effective progress distinct.
        self._ensure_column("assignments", "effective_progress_at", "TEXT")
        self._ensure_column("assignments", "progress_evidence", "TEXT")
        # Phase 4: bounded recovery — failure category and next eligible time.
        self._ensure_column("tasks", "next_retry_at", "TEXT")
        # P1: the assignment that currently owns a running/pausing task. Late
        # completions and heartbeats from older assignments are rejected.
        self._ensure_column("tasks", "current_assignment_id", "TEXT")
        # Phase 6: one assignment may subscribe to several related Threads.
        self._migrate_subscriptions_many_to_many()
        self._ensure_column("tasks", "failure_category", "TEXT")
        self._ensure_column("evaluations", "confidence", "REAL")
        self._ensure_column("evaluations", "plan_json", "TEXT")
        # Backfill legacy tasks into the new Thread/Ticket model without changing legacy IDs/statuses.
        with self.tx() as db:
            db.execute("UPDATE assignments SET progress_at = heartbeat_at WHERE progress_at IS NULL")
            db.execute("UPDATE assignments SET effective_progress_at = progress_at WHERE effective_progress_at IS NULL")
            rows = db.execute("SELECT t.*,e.source,e.external_id FROM tasks t JOIN events e ON e.id=t.event_id").fetchall()
            for row in rows:
                ticket = db.execute("SELECT id FROM tickets WHERE id=?", (row["id"],)).fetchone()
                if ticket:
                    continue
                thread_id = uuid.uuid4().hex
                db.execute("INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                           (thread_id, f"legacy:{row['source']}:{row['external_id']}", row["title"], "active", row["created_at"], row["updated_at"]))
                db.execute("INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                           (row["id"], thread_id, row["status"], row["created_at"], row["updated_at"]))
                db.execute("INSERT OR IGNORE INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                           (thread_id, row["event_id"], "issue", row["created_at"]))
                db.execute("INSERT INTO mandates(id,ticket_id,scope,permissions_json,created_at) VALUES(?,?,?,?,?)",
                           (uuid.uuid4().hex, row["id"], row["repository"], '["simulation.execute"]', row["created_at"]))
            migrate_work_items(db, "sqlite")
            migrate_projects(db, "sqlite")
            # Just-in-time context tables are additive; existing databases keep
            # every row and the old execution path never reads them.
            from ..runtime.context.storage import migrate_context_schema

            migrate_context_schema(db, "sqlite")
            from .inbox_store import migrate_inbox
            migrate_inbox(db)
            from .job_leases import migrate as migrate_jobs
            migrate_jobs(db, self.backend)
            from .rsi_store import migrate as migrate_rsi
            migrate_rsi(db)
            self.db.execute("PRAGMA user_version=12")

    def _sync_fts_entry(self, db, entry_id: str, title: str, content: str, tags: str, status: str) -> None:
        if not self._has_fts5:
            return
        db.execute("DELETE FROM memory_entries_fts WHERE entry_id=?", (entry_id,))
        if status == "approved":
            db.execute(
                "INSERT INTO memory_entries_fts(entry_id, title, content, tags) VALUES(?,?,?,?)",
                (entry_id, title, content, tags),
            )

    def create_memory_entry(self, **kwargs):
        entry_id = super().create_memory_entry(**kwargs)
        if self._has_fts5 and kwargs.get("status", "pending_review") == "approved":
            with self.tx() as db:
                self._sync_fts_entry(
                    db,
                    entry_id,
                    kwargs["title"],
                    kwargs["content"],
                    kwargs.get("tags", ""),
                    "approved",
                )
        return entry_id

    def update_memory_status(self, entry_id, status):
        item = super().update_memory_status(entry_id, status)
        if self._has_fts5:
            with self.tx() as db:
                self._sync_fts_entry(db, entry_id, item["title"], item["content"], item.get("tags", ""), status)
        return item

    def search_memory_entries(self, repository, query_text, status="approved", limit=5):
        results: list[dict] = []
        seen_ids: set[str] = set()
        if self._has_fts5 and status == "approved" and query_text:
            tokens = [t for t in dict.fromkeys(re.findall(r"[A-Za-z0-9_\u4e00-\u9fff]{2,}", query_text))][:8]
            if tokens:
                fts_query = " OR ".join(f'"{t}"' for t in tokens)
                try:
                    with self.lock:
                        rows = self.db.execute(
                            "SELECT m.* FROM memory_entries_fts f "
                            "JOIN memory_entries m ON m.id = f.entry_id "
                            "WHERE memory_entries_fts MATCH ? AND m.repository=? AND m.status='approved' "
                            "ORDER BY bm25(memory_entries_fts), m.updated_at DESC LIMIT ?",
                            (fts_query, repository, limit),
                        ).fetchall()
                    for r in rows:
                        item = dict(r)
                        results.append(item)
                        seen_ids.add(item["id"])
                except sqlite3.OperationalError:
                    pass
        if len(results) < limit:
            for item in super().search_memory_entries(repository, query_text, status=status, limit=limit * 2):
                if item["id"] not in seen_ids:
                    results.append(item)
                    seen_ids.add(item["id"])
                if len(results) >= limit:
                    break
        return results[:limit]

    @contextmanager
    def _read(self):
        with self.lock:
            if self.db.in_transaction:
                yield self.db
            else:
                with self.tx(write=False) as db:
                    yield db

    def close(self):
        with self.lock:
            self.db.close()

    @contextmanager
    def tx(self, *, write=True):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
