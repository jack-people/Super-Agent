"""One active coordinator per PostgreSQL database. No automatic promotion of a standby."""
from contextlib import contextmanager
from uuid import uuid4

from ..domain.errors import DatabaseUnavailable, UserError

# Two-int session locks have objsubid=2, distinct from the one-bigint event locks.
LOCK = (1396787023, 4)
DDL = """CREATE TABLE IF NOT EXISTS runtime_coordinator (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), repository TEXT NOT NULL,
    instance TEXT NOT NULL, generation BIGINT NOT NULL, backend_pid INTEGER NOT NULL,
    ready BOOLEAN NOT NULL, deadline TIMESTAMPTZ NOT NULL)"""

_CURRENT = """SELECT 1 FROM runtime_coordinator c WHERE c.singleton=1 AND c.repository=?
    AND c.deadline>clock_timestamp() AND EXISTS (
        SELECT 1 FROM pg_catalog.pg_locks l WHERE l.locktype='advisory' AND l.granted
        AND l.database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database())
        AND l.pid=c.backend_pid AND l.classid=? AND l.objid=? AND l.objsubid=2)"""


def available(db, repository):
    return bool(db.execute(_CURRENT + " AND c.ready", (repository, *LOCK)).fetchone())


class Coordinator:
    """Keep the ownership connection out of the request pool. Never reconnect as the old owner."""

    def __init__(self, dsn, config):
        import psycopg
        self.repo = config.repository
        self.instance = uuid4().hex
        self.lost = False
        self.ttl = max(30, 4 * config.monitor_interval_seconds, 4 * config.dependency_probe_timeout_seconds + 5)
        self.conn = None
        try:
            self.conn = psycopg.connect(dsn, autocommit=True, connect_timeout=5,
                                        application_name="super-agent-coordinator")
            self.conn.execute("SET lock_timeout = '3s'")
            self.conn.execute("SET statement_timeout = '5s'")
            if not self.conn.execute("SELECT pg_try_advisory_lock(%s,%s)", LOCK).fetchone()[0]:
                raise UserError("A coordinator already owns this database")
            self.generation = self.conn.execute(
                """INSERT INTO runtime_coordinator VALUES(1,%s,%s,1,pg_backend_pid(),false,
                   clock_timestamp()+%s*interval '1 second') ON CONFLICT(singleton) DO UPDATE SET
                   repository=excluded.repository, instance=excluded.instance,
                   generation=runtime_coordinator.generation+1, backend_pid=excluded.backend_pid,
                   ready=false, deadline=excluded.deadline RETURNING generation""",
                (self.repo, self.instance, self.ttl)).fetchone()[0]
        except Exception as exc:
            self.close()
            if isinstance(exc, UserError):
                raise
            raise UserError("Cannot acquire PostgreSQL coordination ownership") from None

    def heartbeat(self, ready):
        if self.lost:
            return False
        try:
            if self.conn.execute(
                    """UPDATE runtime_coordinator SET ready=%s,deadline=clock_timestamp()+%s*interval '1 second'
                       WHERE singleton=1 AND instance=%s AND generation=%s AND backend_pid=pg_backend_pid()
                       AND deadline>clock_timestamp() AND EXISTS (SELECT 1 FROM pg_catalog.pg_locks
                       WHERE pid=pg_backend_pid() AND locktype='advisory' AND granted
                       AND classid=%s AND objid=%s AND objsubid=2)""",
                    (ready, self.ttl, self.instance, self.generation, *LOCK)).rowcount:
                return True
        except Exception:
            pass
        self.lost = True
        return False

    @contextmanager
    def transaction(self, pool):
        with pool.transaction(write=True) as db:
            if self.lost:
                raise DatabaseUnavailable("coordinator stopped")
            yield db
            # Serialize the commit with replacing the generation. Keep the shared
            # row lock only at the end, never across provider calls or long work.
            if self.lost or not db.execute(
                    _CURRENT + " AND c.instance=? AND c.generation=? FOR SHARE OF c",
                    (self.repo, *LOCK, self.instance, self.generation)).fetchone():
                self.lost = True
                raise DatabaseUnavailable("coordinator ownership lost")

    def close(self):
        self.lost = True
        if self.conn is not None:
            self.conn.close()
