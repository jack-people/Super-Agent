"""Synchronous, transaction-scoped PostgreSQL leases for one application runtime."""
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from math import ceil
import re
from threading import Condition, local, get_ident
from time import monotonic

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from ..domain.errors import DatabaseUnavailable
from .postgres_ha import confirmed_commit, inspect_primary


def _summary(samples):
    ordered = sorted(samples)
    return {f"p{p}": round(ordered[ceil(len(ordered) * p / 100) - 1], 3) if ordered else 0
            for p in (50, 95, 99)}


class Transaction:
    """Only the borrowing thread may issue SQL, and only during its lease."""

    def __init__(self, connection, write, pool):
        self.connection = connection
        self.write = write
        self._owner = get_ident()
        self._pool = pool
        self.replication = None

    def execute(self, statement, params=()):
        if self._owner != get_ident() or self.connection is None:
            raise RuntimeError("transaction is not active on this thread")
        sql = statement.replace("?", "%s")
        if not re.search(r"pg_advisory_xact_lock|\bFOR (?:NO KEY )?(?:UPDATE|SHARE)\b", sql, re.I):
            return self.connection.execute(sql, params)
        start = monotonic()
        try:
            return self.connection.execute(sql, params)
        finally:
            self._pool.sample("locking_query_ms", start)


class PostgresPool:
    def __init__(self, dsn, config):
        self._local = local()
        self._state = Condition()
        self._closed = False
        self._config = config
        self._counts = Counter()
        self._samples = {key: deque(maxlen=512) for key in ("acquire_ms", "transaction_ms", "locking_query_ms")}
        self._timeout = config.postgres_pool_timeout_seconds
        self._shutdown = config.postgres_pool_close_timeout_seconds
        self._statement = config.postgres_statement_timeout_ms
        self._lock = config.postgres_lock_timeout_ms
        self._pool = ConnectionPool(
            conninfo=dsn, open=False, name="super-agent",
            min_size=config.postgres_pool_min_size, max_size=config.postgres_pool_max_size,
            max_waiting=config.postgres_pool_max_waiting, timeout=self._timeout,
            kwargs=dict(autocommit=True, row_factory=dict_row, prepare_threshold=None,
                        target_session_attrs="read-write", connect_timeout=max(2, ceil(self._timeout))),
            check=self._check, reset=self._reset,
        )
        self._pool.open()

    @staticmethod
    def _check(conn):
        # A demoted former primary might still accept connections and SELECT 1.
        if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "off":
            conn.close()
            raise psycopg.OperationalError("writable database required")

    @staticmethod
    def _reset(conn):
        # Remove session settings, temp objects and advisory locks before the next borrower.
        conn.execute("DISCARD ALL")

    def sample(self, key, start):
        elapsed = (monotonic() - start) * 1000
        with self._state:
            self._samples[key].append(elapsed)

    def metrics(self):
        stats = self._pool.get_stats()
        with self._state:
            result = dict(backend="postgresql", pooled=True, closed=self._closed,
                          max_waiting=self._pool.max_waiting, acquire_timeout_seconds=self._timeout,
                          statement_timeout_ms=self._statement, lock_timeout_ms=self._lock)
            for key in ("pool_min", "pool_max", "pool_size", "pool_available", "requests_waiting",
                        "requests_num", "requests_queued", "connections_num", "connections_errors",
                        "connections_lost", "returns_bad"):
                result[key] = stats.get(key, 0)
            for key in ("active", "reads", "writes", "committed", "rolled_back", "commit_unknown",
                        "acquire_timeouts", "rejected", "statement_timeouts", "lock_timeouts",
                        "deadlocks", "disconnects", "serialization_failures", "ha_rejections"):
                result[key] = self._counts[key]
            result.update({name: _summary(values) for name, values in self._samples.items()})
            return result

    @staticmethod
    def _ensure_open(conn):
        if conn.closed:
            raise psycopg.OperationalError("database connection lost")
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            # COMMIT on a transaction with a swallowed statement error would silently roll back.
            raise RuntimeError("database transaction was aborted or ended prematurely")

    def in_transaction(self):
        return getattr(self._local, "active", None) is not None

    @contextmanager
    def read(self):
        active = getattr(self._local, "active", None)
        if active is not None:
            yield active
        else:
            with self.transaction(write=False) as db:
                yield db

    @contextmanager
    def transaction(self, *, write=True, timeout=None):
        active = getattr(self._local, "active", None)
        if active is not None:
            if write and not active.write:
                raise RuntimeError("cannot promote a read-only transaction")
            # Psycopg creates a savepoint inside an existing transaction.
            with active.connection.transaction():
                yield active
                self._ensure_open(active.connection)
            return

        start = monotonic()
        try:
            conn = self._pool.getconn(timeout=min(timeout, self._timeout) if timeout is not None else self._timeout)
        except (PoolTimeout, TooManyRequests, PoolClosed) as exc:
            with self._state:
                self._counts["acquire_timeouts" if isinstance(exc, PoolTimeout) else "rejected"] += 1
            raise DatabaseUnavailable("database connection unavailable") from None
        finally:
            self.sample("acquire_ms", start)

        started = monotonic()
        outcome = "rolled_back"
        committing = False
        db = Transaction(conn, write, self)
        with self._state:
            self._counts["active"] += 1
            self._counts["writes" if write else "reads"] += 1
        try:
            guarded = write and self._config.postgres_ha_system_id
            guard = confirmed_commit(conn, lambda: committing) if guarded else nullcontext()
            with guard, conn.transaction():
                if not write:
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                conn.execute("SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                             (str(self._statement), str(self._lock)))
                db.replication = self._replication(conn, write)
                self._local.active = db
                try:
                    yield db
                    self._ensure_open(conn)
                    if guarded:
                        self._replication(conn, True, refresh=True)
                finally:
                    del self._local.active
                    db.connection = None
                committing = True
            outcome = "committed"
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            failure = {"55P03": "lock_timeouts", "57014": "statement_timeouts",
                       "40P01": "deadlocks", "40001": "serialization_failures"}.get(exc.sqlstate, "disconnects")
            if committing and failure == "disconnects":
                outcome = "commit_unknown"
            with self._state:
                self._counts[failure] += 1
            # Only checkout may replace a stale connection automatically. Never replay business SQL.
            raise DatabaseUnavailable("database transaction unavailable") from None
        finally:
            self.sample("transaction_ms", started)
            try:
                self._pool.putconn(conn)
            finally:
                with self._state:
                    self._counts[outcome] += 1
                    self._counts["active"] -= 1
                    self._state.notify_all()

    def _replication(self, conn, write, *, refresh=False):
        try:
            return inspect_primary(conn, self._config, require_sync=write, refresh=refresh)
        except DatabaseUnavailable:
            with self._state:
                self._counts["ha_rejections"] += 1
            raise

    def close(self):
        deadline = monotonic() + self._shutdown
        with self._state:
            if self._closed:
                return
            self._closed = True
        # Reject waiters now. Checked-out connections close on return, even after this deadline.
        self._pool.close(timeout=self._shutdown)
        with self._state:
            if getattr(self._local, "active", None) is None:
                self._state.wait_for(lambda: not self._counts["active"], max(0, deadline - monotonic()))
