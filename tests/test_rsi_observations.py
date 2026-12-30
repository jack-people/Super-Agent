"""Metadata-only reflection and lease fencing, with the same contract on both stores."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure import journal
from super_agent.rsi import observations
from super_agent.runtime.background_consumers import BackgroundConsumers


class ObservationTests(unittest.TestCase):
    dsn = None

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(repository="lab/" + uuid4().hex, consumer_jobs=("rsi",))
        self.app = Application(Path(tmp.name), self.cfg, database_url=self.dsn)
        self.addCleanup(self.app.close)
        self.store = self.app.store

    def task(self):
        uid = uuid4().hex
        result = self.app.engine.receive(dict(source="manual", external_id=uid, repository=self.cfg.repository,
                                              actor="local-user", kind="issue", thread_key="test:" + uid,
                                              text="请开发合批功能", addressed=True))
        self.assertTrue(result.get("task_id"), result)
        return self.app.engine.claim(worker_id="test-worker")

    def test_nudge_is_not_a_receipt_and_late_outcome_does_not_duplicate(self):
        task = self.task()
        with self.store.tx() as db:
            scope = journal.task_scope(db, self.store, task["id"], task["assignment_id"])
            scope.event(db, "watchdog.nudge", uuid4().hex, {"private": "never copy this text"})
        consumer = BackgroundConsumers(self.store, self.cfg, None)
        lease = consumer.claim("rsi")
        self.assertGreater(consumer.execute("rsi", lease), 0)
        self.assertFalse(consumer.claim("rsi"))
        with self.store.tx(write=False) as db:
            row = db.execute("SELECT facts FROM rsi_observations WHERE task_id=? AND kind='watchdog.nudge'",
                             (task["id"],)).fetchone()
        self.assertEqual(json.loads(row["facts"])["receipt"], "unknown")
        self.assertNotIn("never copy", row["facts"])
        self.app.engine.finish(task["id"], "ready_for_review", assignment_id=task["assignment_id"])
        observations.consume(self.store, self.cfg)
        self.assertEqual(observations.consume(self.store, self.cfg), 0)
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE id=?", (task["id"],))
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.findings(self.cfg, "local-user")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "accepted")
        self.assertTrue(results[0]["evidence"]["first_pass"])
        self.assertFalse(self.app.rsi.findings(replace(self.cfg, allowed_actors=("other",)), "local-user"))
        self.assertFalse(self.app.rsi.findings(self.cfg, "local-user", "other"))
        self.assertFalse(self.app.rsi.findings(self.cfg, "other"))

    def test_expired_lease_investigates_without_recovery(self):
        task = self.task()
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET lease_until_ms=1 WHERE id=?", (task["assignment_id"],))
        observations.consume(self.store, self.cfg)
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["category"], "investigate_interruption")
        self.assertEqual(results[0]["route"], "investigate")
        self.assertEqual(self.store.task(task["id"])["task"]["status"], "running")

    def test_repeated_failures_cluster_by_independent_task(self):
        for _ in range(3):
            task = self.task()
            self.app.engine.finish(task["id"], "failed", error="private", assignment_id=task["assignment_id"])
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual([(p["independent_tasks"], p["route"]) for p in results], [(3, "investigate")])
        self.assertNotIn("private", json.dumps(results))
        self.assertFalse(self.app.engine.claim(worker_id="test-worker"))


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_RSI_DSN"), "requires isolated RSI database")
class PostgresObservations(ObservationTests):
    @classmethod
    def setUpClass(cls):
        from psycopg.conninfo import conninfo_to_dict
        cls.dsn = os.environ["SUPER_AGENT_TEST_RSI_DSN"]
        if not conninfo_to_dict(cls.dsn)["dbname"].endswith("_test"):
            raise unittest.SkipTest("dedicated test database required")
