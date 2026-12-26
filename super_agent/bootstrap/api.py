"""Small v1 runtime. No internal HTTP host, workspace initialization, evaluator or consumer."""
from pathlib import Path

from ..application.inbox import ServiceIntake
from ..domain.errors import UserError
from ..infrastructure.coordinator import available
from ..infrastructure.postgres_store import PostgresStore, check_schema
from ..infrastructure.process_lock import StateLock
from ..infrastructure.traffic import Traffic


class ApiRuntime:
    def __init__(self, state_dir, config, database_url):
        if config.runtime_role != "api" or not (database_url or "").startswith(("postgres://", "postgresql://")):
            raise UserError("The api role requires a prepared PostgreSQL database")
        self.state_dir = Path(state_dir).resolve()
        self.config = config
        self.lock = StateLock(self.state_dir, "api.lock")
        try:
            self.traffic = Traffic(config)
            self.store = PostgresStore(database_url, config=config, migrate=False)
            self.store.traffic = self.traffic
            self.inbox = ServiceIntake(self.store, config)
            self.store.start_queue_wake(database_url, config)
        except BaseException:
            if hasattr(self, "store"):
                self.store.close()
            self.lock.close()
            raise

    def draining(self):
        try:
            (self.state_dir / "api.drain").lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    def readiness(self):
        # Short bounded checks on demand, with no background poller.
        unavailable = {"readable": False, "ready": False, "coordinator": False, "pending": None}
        if self.draining():
            return unavailable
        try:
            with self.store.monitor_tx() as db:
                db.execute("SET LOCAL statement_timeout='750ms'")
                if db.replication is not None and not db.replication["protected"]:
                    return unavailable
                check_schema(db)
                online = available(db, self.config.repository)
                limit = self.config.inbox_max_pending
                if not online:
                    limit = min(limit, self.config.api_offline_max_pending)
                depth = db.execute(
                    "SELECT count(*) AS n FROM (SELECT receipt_id FROM message_inbox "
                    "WHERE status IN ('queued','processing','needs_review') UNION ALL "
                    "SELECT id FROM tasks WHERE status='queued' LIMIT ?) pending", (max(1, limit),)).fetchone()["n"]
            if self.draining():
                return unavailable
            return {"readable": True, "ready": depth < limit, "coordinator": online, "pending": depth}
        except Exception:
            return unavailable

    def close(self):
        try:
            self.store.close()
        finally:
            self.lock.close()
