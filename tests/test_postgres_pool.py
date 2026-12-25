"""Pool contracts. Integration cases run only in an explicitly selected disposable database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure.store_factory import create_store


class SettingsTests(unittest.TestCase):
    def test_invalid_pool_limits_and_sqlite_independence(self):
        for values in (dict(postgres_pool_min_size=-1), dict(postgres_pool_max_size=0),
                       dict(postgres_pool_min_size=3, postgres_pool_max_size=2),
                       dict(postgres_pool_max_waiting=0), dict(postgres_pool_timeout_seconds=float("nan")),
                       dict(postgres_pool_close_timeout_seconds=float("inf")),
                       dict(postgres_statement_timeout_ms=True), dict(postgres_lock_timeout_ms=0)):
            with self.subTest(values), self.assertRaises(UserError):
                Config(**values)
        with TemporaryDirectory() as folder:
            store = create_store(Path(folder))
            try:
                with store.tx() as db:
                    db.execute("INSERT INTO rsi_metrics VALUES(?,?,?)", ("test", "now", "{}"))
                    self.assertEqual(store.metrics_history()[0]["id"], "test")
                self.assertEqual(store.metrics_snapshot()["database"], {"backend": "sqlite", "pooled": False})
            finally:
                store.close()


class PostgresPoolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_POSTGRES_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires a dedicated PostgreSQL *_test database")
        from psycopg.conninfo import conninfo_to_dict
        if not conninfo_to_dict(cls.dsn).get("dbname", "").lower().endswith("_test"):
            raise unittest.SkipTest("refusing a non-test database")

    def open(self, **options):
        from super_agent.infrastructure.postgres_store import PostgresStore
        cfg = replace(Config(postgres_pool_max_size=2), **options)
        store = PostgresStore(self.dsn, config=cfg)
        self.addCleanup(store.close)
        return store

    @staticmethod
    def pid(db):
        return db.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]

    def test_independent_connections_repeatable_read_and_read_only(self):
        import psycopg
        store = self.open()
        key = uuid.uuid4().hex
        def insert():
            with store.tx() as db:
                db.execute("INSERT INTO rsi_metrics VALUES(?,?,?)", (key, "now", "{}"))
                return self.pid(db)
        with ThreadPoolExecutor(1) as executor, store.tx(write=False) as db:
            pid = self.pid(db)
            self.assertNotEqual(pid, executor.submit(insert).result(timeout=8))
            self.assertIsNone(db.execute("SELECT id FROM rsi_metrics WHERE id=?", (key,)).fetchone())
            with self.assertRaises(RuntimeError):
                with store.tx():
                    self.fail("read transaction upgraded")
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                with store.tx(write=False) as nested:
                    nested.execute("DELETE FROM rsi_metrics WHERE id=?", (key,))
            self.assertEqual(self.pid(db), pid)
        with store.tx() as db:
            self.assertEqual(db.execute("DELETE FROM rsi_metrics WHERE id=?", (key,)).rowcount, 1)
        with self.assertRaises(RuntimeError):
            self.pid(db)

    def test_single_slot_nested_rollback_and_no_uncommitted_visibility(self):
        store = self.open(postgres_pool_max_size=1)
        key = uuid.uuid4().hex
        with self.assertRaises(KeyboardInterrupt), store.tx() as db:
            db.execute("INSERT INTO rsi_metrics VALUES(?,?,?)", (key, "9999", json.dumps({"key": key})))
            self.assertIn(key, [row["id"] for row in store.metrics_history()])
            with self.assertRaises(ValueError), store.tx() as nested:
                self.assertIs(db, nested)
                nested.execute("DELETE FROM rsi_metrics WHERE id=?", (key,))
                raise ValueError("savepoint only")
            self.assertIn(key, [row["id"] for row in store.metrics_history()])
            raise KeyboardInterrupt()
        self.assertNotIn(key, [row["id"] for row in store.metrics_history()])
        stats = store.database_metrics()
        self.assertEqual(stats["active"], 0)
        self.assertEqual(stats["rolled_back"], 1)
        self.assertNotIn(key, json.dumps(stats))

    def test_saturation_lock_statement_timeouts_and_reuse(self):
        store = self.open(postgres_pool_timeout_seconds=1, postgres_lock_timeout_ms=100,
                          postgres_statement_timeout_ms=800)
        def lock():
            with store.tx() as db:
                store.lock_thread_key(db, "pool-contention")
        def read():
            return store.tasks()
        with ThreadPoolExecutor(2) as executor, store.tx() as db:
            store.lock_thread_key(db, "pool-contention")
            with self.assertRaises(DatabaseUnavailable):
                executor.submit(lock).result(timeout=5)
            ready, release = threading.Event(), threading.Event()
            def occupy():
                with store.tx():
                    ready.set()
                    release.wait(6)
            future = executor.submit(occupy)
            try:
                self.assertTrue(ready.wait(4))
                with self.assertRaises(DatabaseUnavailable):
                    executor.submit(read).result(timeout=4)
            finally:
                release.set()
                future.result(timeout=4)
        with self.assertRaises(DatabaseUnavailable), store.tx() as db:
            db.execute("SELECT pg_sleep(2)")
        lock()
        stats = store.database_metrics()
        for key in ("acquire_timeouts", "lock_timeouts", "statement_timeouts"):
            self.assertEqual(stats[key], 1)
        self.assertEqual(stats["active"], 0)
        self.assertLessEqual(stats["pool_size"], 2)
        self.assertGreater(stats["acquire_ms"]["p99"], 0)

    def test_disconnect_during_write_is_not_replayed_and_idle_connection_replaced(self):
        import psycopg
        store = self.open(postgres_pool_max_size=1)
        key = uuid.uuid4().hex
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            def terminate(pid):
                self.assertTrue(admin.execute("SELECT pg_terminate_backend(%s, 3000)", (pid,)).fetchone()[0])
            with self.assertRaises(DatabaseUnavailable), store.tx() as db:
                db.execute("INSERT INTO rsi_metrics VALUES(?,?,?)", (key, "now", "{}"))
                terminate(self.pid(db))
                self.pid(db)
            with store.tx() as db:
                self.assertIsNone(db.execute("SELECT id FROM rsi_metrics WHERE id=?", (key,)).fetchone())
                idle = self.pid(db)
            terminate(idle)
            with store.tx() as db:
                self.assertNotEqual(idle, self.pid(db))
        self.assertGreaterEqual(store.database_metrics()["disconnects"], 1)

    def test_commit_acknowledgement_lost_requires_reconciliation(self):
        import psycopg
        store = self.open(postgres_pool_max_size=1)
        key = uuid.uuid4().hex
        transaction = psycopg.Connection.transaction

        @contextmanager
        def lose_ack(conn):
            with transaction(conn) as tx:
                yield tx
            # The server has committed. Simulate loss of the reply to the caller.
            conn.close()
            raise psycopg.OperationalError("lost acknowledgement")

        before = store.database_metrics()
        with patch.object(psycopg.Connection, "transaction", lose_ack):
            with self.assertRaises(DatabaseUnavailable), store.tx() as db:
                db.execute("INSERT INTO rsi_metrics VALUES(?,?,?)", (key, "now", "{}"))
        after = store.database_metrics()
        self.assertEqual(after["commit_unknown"], before["commit_unknown"] + 1)
        self.assertEqual(after["rolled_back"], before["rolled_back"])
        self.assertEqual(after["writes"], before["writes"] + 1)
        with store.tx() as db:
            self.assertEqual(db.execute("DELETE FROM rsi_metrics WHERE id=?", (key,)).rowcount, 1)

    def test_read_only_session_is_replaced_before_business_sql(self):
        from super_agent.infrastructure.postgres_pool import PostgresPool
        check = PostgresPool._check
        demote = threading.Event()
        old = []

        def simulate_demotion(conn):
            if demote.is_set():
                demote.clear()
                old.append(conn.info.backend_pid)
                conn.execute("SET default_transaction_read_only = on")
            check(conn)

        with patch.object(PostgresPool, "_check", staticmethod(simulate_demotion)):
            store = self.open(postgres_pool_max_size=1)
            demote.set()
            with store.tx() as db:
                self.assertEqual(len(old), 1)
                self.assertNotEqual(self.pid(db), old[0])
                self.assertEqual(db.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"], "off")

    def test_pool_waiter_limit_and_no_stale_session_state(self):
        store = self.open(postgres_pool_max_size=1, postgres_pool_max_waiting=1)
        with ThreadPoolExecutor(2) as executor:
            with store.tx() as db:
                db.execute("SET application_name = 'test-session-only'")
                with self.assertRaises(RuntimeError):
                    executor.submit(self.pid, db).result(timeout=2)
                waiting = executor.submit(store.tasks)
                deadline = time.monotonic() + 2
                while not store.database_metrics()["requests_waiting"] and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(store.database_metrics()["requests_waiting"], 1)
                with self.assertRaises(DatabaseUnavailable):
                    executor.submit(store.events).result(timeout=2)
            waiting.result(timeout=4)
        with store.tx() as db:
            self.assertNotEqual(db.execute("SHOW application_name").fetchone()["application_name"], "test-session-only")
        self.assertEqual(store.database_metrics()["rejected"], 1)

    def test_swallowed_statement_failure_does_not_report_a_commit(self):
        import psycopg
        store = self.open(postgres_pool_max_size=1)
        commits = store.database_metrics()["committed"]
        with self.assertRaises(RuntimeError), store.tx() as db:
            with self.assertRaises(psycopg.errors.DivisionByZero):
                db.execute("SELECT 1/0")
        self.assertEqual(store.database_metrics()["committed"], commits)
        store.tasks()

    def test_failed_startup_releases_pool(self):
        from super_agent.infrastructure.postgres_store import PostgresStore
        pools = []
        def fail(store):
            pools.append(store._pool)
            raise RuntimeError("simulate startup failure")
        with patch.object(PostgresStore, "_migrate", fail), self.assertRaises(RuntimeError):
            PostgresStore(self.dsn)
        self.assertTrue(pools[0].metrics()["closed"])

    def test_sse_does_not_hold_only_connection_and_metrics_remain_available(self):
        from super_agent.core import Application
        from super_agent.server import make_server

        key = uuid.uuid4().hex
        token = secrets.token_hex(20)
        cfg = Config(repository="demo/" + key, allowed_actors=("local-user",), postgres_pool_max_size=1,
                     postgres_pool_timeout_seconds=1)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = Application(Path(temp.name), cfg, database_url=self.dsn)
        self.addCleanup(app.close)
        task = app.engine.receive(dict(source="manual", actor="local-user", repository=cfg.repository,
                                       external_id=key, kind="issue", addressed=True, thread_key="web:" + key,
                                       text="Add protocol tests"))["task_id"]
        for backend in ("fastapi", "legacy"):
            server = make_server(app, 0, token, backend=backend)
            self.addCleanup(server.server_close)
            if backend == "fastapi":
                server.start()
            else:
                thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
                thread.start()
                self.addCleanup(thread.join, 3)
                self.addCleanup(server.shutdown)

            def get(path):
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                self.addCleanup(conn.close)
                conn.request("GET", path, headers={"X-Super-Agent-Token": token})
                response = conn.getresponse()
                self.addCleanup(response.close)
                return response

            stream = get(f"/api/tasks/{task}/stream")
            self.assertEqual(stream.status, 200)
            self.assertEqual(stream.readline().strip(), b"event: snapshot")
            self.assertEqual(app.store.database_metrics()["active"], 0)
            app.monitor.refresh()
            self.assertEqual(get("/health/ready").status, 200)
            self.assertEqual(get("/api/tasks").status, 200)
            with app.store.tx():
                before = app.store.database_metrics()["requests_num"]
                self.assertEqual(get("/health/live").status, 200)
                self.assertEqual(get("/health/ready").status, 503)
                cached = json.loads(get("/api/metrics?scope=runtime").read())["runtime"]
                self.assertFalse(cached["ready"])
                self.assertGreaterEqual(cached["sse_connections"], 1)
                self.assertEqual(get("/api/alerts").status, 200)
                body = get("/api/metrics?scope=database").read()
                stats = json.loads(body)["database"]
                self.assertEqual((stats["active"], stats["requests_num"]), (1, before))
                for value in (key, token, self.dsn, "SELECT"):
                    self.assertNotIn(value.encode(), body)
                failure = get("/api/tasks")
                self.assertEqual(failure.status, 503)
                self.assertEqual(failure.getheader("Retry-After"), "1")
                self.assertNotIn(self.dsn.encode(), failure.read())
            self.assertEqual(get("/health/ready").status, 200)
            self.assertTrue(json.loads(get("/api/metrics").read())["database"]["acquire_timeouts"])
            self.assertTrue(app.dependency_probe._check_postgres(1).healthy)
            stream.close()

    def test_close_is_bounded_and_rejects_new_borrowers(self):
        store = self.open(postgres_pool_close_timeout_seconds=0.25)
        with ThreadPoolExecutor(1) as executor, store.tx() as db:
            start = time.monotonic()
            executor.submit(store.close).result(timeout=3)
            self.assertLess(time.monotonic() - start, 2)
            with self.assertRaises(DatabaseUnavailable):
                executor.submit(store.tasks).result(timeout=2)
            self.pid(db)
        store.close()
        self.assertTrue(store.database_metrics()["closed"])
        self.assertEqual(store.database_metrics()["active"], 0)
