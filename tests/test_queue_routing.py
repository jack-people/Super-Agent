"""Parallel routing and best-effort signalling, using synthetic messages only."""
from dataclasses import replace
from unittest.mock import Mock
import os
import threading
import time
import unittest

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure.traffic import Overloaded, Traffic
from tests import test_persistent_inbox as receipts


class Settings(unittest.TestCase):
    def test_bounds(self):
        for n in (True, 0, 17, "2"):
            with self.assertRaises(UserError):
                Config(inbox_routing_concurrency=n)
        with self.assertRaises(UserError):
            Config(postgres_queue_notifications=1)


class Routing(receipts.ReceiptFixture):
    def wait_complete(self, rid):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            row = self.other.get(rid)
            if row["status"] == "completed":
                return
            time.sleep(0.05)
        self.fail("receipt did not complete")

    def test_poll_recovers_a_missed_signal_and_workers_only_see_committed_tasks(self):
        cfg = replace(self.config, inbox_routing_concurrency=1, postgres_queue_notifications=False)
        self.first.engine.config = cfg
        self.first.store.queue_wake = signals = Mock()
        seen = []
        woke = threading.Event()

        def observe():
            seen.extend(self.rows("SELECT id FROM tasks WHERE repository=?", cfg.repository))
            woke.set()

        signals.publish.side_effect = observe
        self.first.start()
        self.assertEqual(len(self.first._threads), 1)
        # accept alone deliberately skips the process-local wake-up.
        rid = self.other.accept(self.event())["receipt_id"]
        self.assertTrue(woke.wait(10))
        self.wait_complete(rid)
        self.assertEqual(seen, [{"id": self.other.get(rid)["task_id"]}])
        self.assertEqual(signals.publish.call_count, 1)

    def test_a_blocked_topic_does_not_block_another_or_allow_overtaking(self):
        entered, release = threading.Event(), threading.Event()
        evaluate = self.evaluator.evaluate

        def slow(event, *args, **kwargs):
            if event["external_id"] == self.tag + "1":
                entered.set()
                if not release.wait(20):
                    raise TimeoutError()
            return evaluate(event, *args, **kwargs)

        self.evaluator.evaluate = slow
        a = self.first.accept(self.event())["receipt_id"]
        b = self.first.accept(self.event("2"))["receipt_id"]
        c = self.first.accept(self.event("3", thread_key="web:other-" + self.tag))["receipt_id"]
        self.first.start()
        self.first.start()
        self.assertTrue(self.first.running)
        self.assertEqual(len(self.first._threads), self.config.inbox_routing_concurrency)
        try:
            self.assertTrue(entered.wait(5))
            self.wait_complete(c)
            self.assertIsNone(self.other.repository.claim(b))
            self.assertEqual(self.rows("SELECT status,generation FROM message_inbox WHERE receipt_id=?", b),
                             [{"status": "queued", "generation": 0}])
        finally:
            release.set()
        self.wait_complete(a)
        self.wait_complete(b)
        self.first.close()
        self.assertFalse(any(t.is_alive() for t in self.first._threads))
        self.assertEqual(self.evaluator.calls.count(self.tag + "1"), 1)

    def test_capacity_rejects_without_leaking_receipt_or_source_versions(self):
        # The actor quota spans repositories, including tasks from earlier tests.
        actor = "actor-" + self.tag
        cfg = replace(self.config, inbox_client_max_pending=1, allowed_actors=(actor, "bob"), dashboard_actor=actor)
        self.first.engine.config = cfg
        self.first.store.traffic = Traffic(cfg)
        original = self.first.accept(self.event(actor=actor))
        self.assertEqual(original["receipt_id"], self.first.accept(self.event(actor=actor))["receipt_id"])
        with self.assertRaises(Overloaded) as cm:
            self.first.accept(self.event("2", actor=actor, thread_key=None))
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(len(self.rows("SELECT * FROM message_inbox WHERE repository=?", cfg.repository)), 1)
        self.assertEqual(len(self.rows("SELECT * FROM interaction_events WHERE repository=?", cfg.repository)), 1)
        self.assertEqual(len(self.rows(
            "SELECT * FROM interaction_versions JOIN interaction_events USING(interaction_id) WHERE repository=?",
            cfg.repository)), 2)
        self.first.accept(self.event("3", actor="bob", thread_key=None))


class SQLiteRouting(Routing, unittest.TestCase):
    def open_store(self):
        return receipts.Store(self.path)


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_QUEUE_DSN"), "requires an empty PostgreSQL *_test database")
class PostgresRouting(receipts.PostgresFixture, Routing, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = os.environ["SUPER_AGENT_TEST_QUEUE_DSN"]
        with psycopg.connect(cls.dsn) as db:
            if not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone():
                raise RuntimeError("refusing non-test or non-empty database")

    def test_stale_transaction_snapshot_cannot_admit(self):
        from psycopg.conninfo import make_conninfo
        self.dsn = make_conninfo(self.dsn, options="-c default_transaction_isolation=repeatable\\ read")
        inbox = self.connect()
        inbox.store.traffic = Traffic(self.config)
        with self.assertRaises(Overloaded) as raised:
            inbox.accept(self.event())
        self.assertEqual(raised.exception.status, 503)
        self.assertFalse(self.rows("SELECT * FROM message_inbox WHERE repository=?", self.config.repository))

    def test_notifications_reconnect_and_channels_do_not_cross(self):
        import psycopg
        from super_agent.application.inbox import ServiceIntake

        inbox, task = threading.Event(), threading.Event()
        api, coord, worker = (self.open_store() for _ in range(3))
        for store in (api, coord, worker):
            self.addCleanup(store.close)
        api_cfg = replace(self.config, runtime_role="api")
        api.start_queue_wake(self.dsn, replace(api_cfg, postgres_queue_notifications=False))
        self.assertIsNone(api.queue_wake)
        api.start_queue_wake(self.dsn, api_cfg)
        coord.start_queue_wake(self.dsn, replace(self.config, runtime_role="coordinator"), inbox)
        self.assertTrue(inbox.wait(5))
        inbox.clear()
        with psycopg.connect(self.dsn, autocommit=True) as db:
            # Only the fixture's one listener exists in this dedicated database.
            pid, = db.execute("SELECT pid FROM pg_stat_activity WHERE datname=current_database() "
                              "AND application_name='sa-queue-listen'").fetchone()
            self.assertTrue(db.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone()[0])
            self.assertTrue(inbox.wait(8))
            inbox.clear()
        worker.start_queue_wake(self.dsn, replace(self.config, runtime_role="worker"), task)
        self.assertTrue(task.wait(5))
        task.clear()
        ServiceIntake(api, api_cfg).wake()
        self.assertTrue(inbox.wait(5))
        self.assertFalse(task.is_set())
        inbox.clear()
        coord.queue_wake.publish()
        self.assertTrue(task.wait(5))
        self.assertFalse(inbox.is_set())
        for store in (api, coord, worker):
            store.queue_wake.close()
            self.assertFalse(any(t.is_alive() for t in store.queue_wake._threads))
