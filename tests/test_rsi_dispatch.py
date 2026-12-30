"""Run the real DirectModelExecutor offline. Only the human input is a test fixture."""
from pathlib import Path
import os
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from super_agent.application import execution_book as book
from super_agent.application.rsi_dispatch import dispatch
from super_agent.rsi import lab, policy
from super_agent.rsi.impact import TARGET
from super_agent.rsi.verification import FrozenGate
from super_agent.runtime.workspace_binding import read_repo_head


def calibration(wait_ms):
    # A known calibration input isolates grant and receipt tests from host scheduling.
    # All post-approval pairs still run through the real, timed EvaluationPipeline.
    return SimpleNamespace(timelines={
        side: {"window_ms": window, "events": [{"latency_ms": 30 + window} for _ in range(2)]}
        for side, window in (("A", 0), ("B", wait_ms))
    })


class LabTests(unittest.TestCase):
    dsn = None
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        lab_context = lab.laboratory(self.root, "operator", database_url=self.dsn)
        self.app = lab_context.__enter__()
        self.addCleanup(lab_context.__exit__, None, None, None)
        self.cfg = self.app.engine.config
        self.store = self.app.store
        self.commit = read_repo_head(self.cfg.workspace_root)
        with patch("super_agent.evaluation.batching_experiment.run_batching_wiring_experiment",
                   return_value=calibration(25)):
            self.m = lab.discover(self.app, "operator")
        self.rid = self.m["revision"]

    def approve(self):
        policy.approve(self.store, self.cfg, "operator", self.rid, book.digest(self.m),
                       "确认需求 " + book.label(self.m["plan"]))

    def test_no_latency_signal_does_not_open_an_experiment(self):
        with self.store.tx(write=False) as db:
            before = db.execute("SELECT count(*) AS n FROM rsi_revisions").fetchone()["n"]
        with patch("super_agent.evaluation.batching_experiment.run_batching_wiring_experiment",
                   return_value=calibration(0)):
            with self.assertRaisesRegex(ValueError, "未复现稀疏等待开销"):
                lab.discover(self.app, "operator")
        with self.store.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT count(*) AS n FROM rsi_revisions").fetchone()["n"], before)

    def test_grant_idempotency_and_revocation(self):
        with self.assertRaises(ValueError):
            dispatch(self.app.engine, self.rid)
        with self.assertRaises(ValueError):
            policy.approve(self.store, self.cfg, "operator", self.rid, book.digest(self.m), "确认")
        with self.assertRaises(ValueError):
            policy.approve(self.store, self.cfg, "operator", self.rid, "stale", "确认需求 " + book.label(self.m["plan"]))
        self.approve()
        self.approve()
        with ThreadPoolExecutor(2) as pool:
            tasks = list(pool.map(lambda _: dispatch(self.app.engine, self.rid), range(2)))
        self.assertEqual(tasks[0], tasks[1])
        policy.stop(self.store, "operator", self.rid)
        self.assertIsNone(self.app.engine.claim(worker_id="test-worker"))
        self.assertEqual(self.store.task(tasks[0])["task"]["status"], "failed")

    def test_same_level_scope_and_revoked_worker(self):
        self.approve()
        dispatch(self.app.engine, self.rid)
        task = self.app.engine.claim(worker_id="rsi-test")
        gate = FrozenGate(self.store, self.cfg, task)
        for path in ("examples/rsi/wrong.json", "super_agent/rsi/trials.py", "../bad", TARGET.upper()):
            with self.assertRaises(ValueError):
                gate.tool("write_file", dict(path=path, content=""))
        policy.stop(self.store, "operator", self.rid)
        with self.assertRaises(ValueError):
            gate.tool("write_file", dict(path=TARGET, content=""))

    def test_corrupt_bundle_and_manual_metrics_fail_closed(self):
        self.approve()
        with self.assertRaises(ValueError):
            self.app.rsi.evaluate(self.rid, {}, {})
        with self.store.tx() as db:
            db.execute("UPDATE rsi_bundles SET content='{}' WHERE digest=?", (self.m["bundle"],))
        with self.assertRaises(ValueError):
            dispatch(self.app.engine, self.rid)

    def test_missing_source_aborts_before_issue(self):
        self.approve()
        with self.store.tx() as db:
            db.execute("DELETE FROM rsi_observations WHERE event_id=?", (self.m["evidence"]["ref"],))
        with self.assertRaisesRegex(ValueError, "来源证据"):
            dispatch(self.app.engine, self.rid)
        with self.store.tx(write=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM rsi_task_link WHERE revision=?", (self.rid,)).fetchone())

    def test_expiry_and_illegal_post_approval_path(self):
        self.approve()
        with self.store.tx() as db:
            db.execute("UPDATE rsi_grants SET expires_at='2000-01-01' WHERE revision=?", (self.rid,))
        with self.assertRaises(ValueError):
            dispatch(self.app.engine, self.rid)

    def test_test_defect_needs_new_grant_and_new_bundle(self):
        self.approve()
        policy.stop(self.store, "operator", self.rid, "test_defect")
        updated = policy.prepare(self.store, self.cfg, "operator", self.commit, self.m["evidence"], self.rid)
        self.assertNotEqual(self.m["bundle"], updated["bundle"])
        self.assertNotEqual(self.m["plan"]["version"], updated["plan"]["version"])
        for rid in (updated["revision"], self.rid):
            with self.assertRaises(ValueError):
                dispatch(self.app.engine, rid)

    def test_dispatch(self):
        self.approve()
        tid, work = lab.execute(self.app, self.rid)
        self.assertEqual(dispatch(self.app.engine, self.rid), tid)
        self.assertTrue((work / TARGET).exists())
        self.assertFalse((Path(self.cfg.workspace_root) / TARGET).exists())
        with self.assertRaisesRegex(ValueError, "隔离实验"):
            with self.store.tx(write=False) as db:
                self.app.delivery._ticket(db, tid, "manual")
        with self.store.tx(write=False) as db:
            rows = db.execute("SELECT * FROM rsi_receipts WHERE revision=?", (self.rid,)).fetchall()
        self.assertEqual({r["phase"] for r in rows}, {"S01", "FINAL"})
        self.assertEqual(len({r["snapshot"] for r in rows}), 1)

    def test_protocol_runs_frozen_candidate(self):
        from super_agent.rsi import trials
        self.approve()
        tid, work = lab.execute(self.app, self.rid)
        report = trials.run(self.store, self.cfg, self.rid, tid, work)
        self.assertIn("validation", report["splits"], report)
        self.assertEqual(report["splits"]["validation"]["paired_runs"], 60)
        self.assertFalse(report["automatic_rollout"])
        self.assertEqual("sealed" in report["splits"], report["splits"]["validation"]["verdict"] == "passed")
        if report["verdict"] != "passed":
            with self.assertRaises(ValueError):
                lab.decide(self.app, self.rid, "operator", "recommend")
        lab.decide(self.app, self.rid, "operator", "retain")
        with self.assertRaises(ValueError):
            trials.run(self.store, self.cfg, self.rid, tid, work)


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_RSI_DISPATCH_DSN"), "requires isolated PostgreSQL")
class PostgresDispatch(LabTests):
    @classmethod
    def setUpClass(cls):
        from psycopg.conninfo import conninfo_to_dict
        cls.dsn = os.environ["SUPER_AGENT_TEST_RSI_DISPATCH_DSN"]
        if not conninfo_to_dict(cls.dsn)["dbname"].endswith("_test"):
            raise unittest.SkipTest("dedicated test database required")
