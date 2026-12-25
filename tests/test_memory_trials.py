"""Independent memory trial consumption, with no provider or real user data."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
import uuid
from tests.memory_support import bind_task

from super_agent.application.memory import MemoryService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.memory import ContextMemory
from super_agent.runtime.context.memory_trials import HISTORY_LIMIT, MAX_ATTEMPTS
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.memory_worker import (
    MemoryBackgroundScheduler, MemoryDecisionError, MemoryExtractionWorker, MemoryWorkerPool,
)


class MemoryTrialTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = "task"
        self.service = self.connect()
        self.context = self.service.context_store
        self.calls = []

    def connect(self):
        db = Store(self.root / "state.sqlite")
        self.addCleanup(db.close)
        return MemoryService(db, Config(repository="demo/test"), self.root, context_store=ContextStore(db))

    def append(self, event, *, task=None, kind="user_context"):
        context = self.context
        task = task or self.task
        info = ContextMemory(context, ContextSettings(enabled=True)).save(
            task, info_type=kind, content="synthetic evidence " + event)
        return context.append_memory_event(task, event, info_id=info["id"], kind=kind)

    def decide(self, packet):
        self.calls.append([e["seq"] for e in packet["events"]])
        return []

    def worker(self, *, service=None, decide=None, **options):
        return MemoryExtractionWorker(service or self.service, worker_id="same-owner",
                                      decide=decide or self.decide, dry_run=True, **options)

    def scheduler(self, worker, limit=1):
        scheduler = MemoryBackgroundScheduler(
            MemoryWorkerPool(worker), context_store=worker.context_store, max_tasks_per_tick=limit)
        self.addCleanup(scheduler.shutdown)
        return scheduler

    def read(self, query):
        with self.context.tx(write=False) as db:
            return [dict(row) for row in db.execute(query).fetchall()]

    def progress(self):
        return self.read("SELECT * FROM ctx_memory_trial_progress")[0]

    def test_idle_ticks_restart_same_event_and_new_evidence(self):
        self.append("one")
        before = self.read("SELECT * FROM ctx_memory_progress")
        scheduler = self.scheduler(self.worker())
        first = scheduler.run_once()[0].result(timeout=5)
        self.assertEqual(first["outcome"], "no_candidate")
        self.assertEqual(first["processed"], 0)
        for _ in range(10):
            self.assertEqual(scheduler.run_once(), [])
        scheduler.shutdown()
        self.service.store.close()
        self.service = self.connect()
        self.context = self.service.context_store
        worker = self.worker()
        scheduler = self.scheduler(worker)
        self.assertEqual(self.append("one"), 1)
        self.assertEqual(scheduler.run_once(), [])
        self.assertFalse(worker.process_task(self.task)["events"])
        self.assertEqual(before, self.read("SELECT * FROM ctx_memory_progress"))
        self.assertEqual(self.read("SELECT status FROM ctx_memory_events"), [{"status": "pending"}])
        self.append("two")
        scheduler.run_once()[0].result(timeout=5)
        self.assertEqual(self.calls, [[1], [2]])
        self.assertEqual(scheduler.discover_task_ids(), [])

    def test_candidate_is_not_published_or_copied_to_result_and_live_can_publish(self):
        bind_task(self.service.store, self.task, repo="demo/test")
        self.append("one")
        decide = Mock(return_value=[{"source_event_seq": 1, "title": "sample", "content": "trial body",
                                     "scope": "resident", "owner_id": "alice", "subject_id": "alice"}])
        worker = self.worker(decide=decide)
        self.assertEqual(worker.process_task(self.task)["outcome"], "candidate")
        self.assertFalse(worker.process_task(self.task)["events"])
        self.assertEqual(decide.call_count, 1)
        self.assertEqual(self.read("SELECT * FROM memory_entries"), [])
        results = self.read("SELECT * FROM ctx_memory_trial_results")
        self.assertEqual(len(results), 1)
        self.assertNotIn("trial body", str(results))
        self.assertNotIn("synthetic evidence", str(results))
        live = MemoryExtractionWorker(self.service, worker_id="live", decide=decide)
        self.assertEqual(live.process_task(self.task)["processed"], 1)
        self.assertEqual(live.process_task(self.task)["processed"], 0)
        self.assertEqual(decide.call_count, 2)
        self.assertEqual(self.read("SELECT status FROM memory_entries"), [{"status": "approved"}])

    def test_skipped_tail_and_filtered_batches_do_not_starve_other_tasks(self):
        self.append("one")
        self.append("two", kind="memory_injected")
        self.context.append_memory_event(self.task, "missing", info_id="absent")
        self.append("four", kind="system_notice")
        self.append("independent", task="zzz")
        worker = self.worker(limit=2)
        scheduler = self.scheduler(worker)
        self.assertEqual(scheduler.run_once()[0].result(timeout=5)["last_seq"], 2)
        self.assertEqual(scheduler.discover_task_ids(), ["zzz"])
        scheduler.run_once()[0].result(timeout=5)
        empty = scheduler.run_once()[0].result(timeout=5)
        self.assertEqual((empty["outcome"], empty["last_seq"]), ("filtered", 4))
        self.assertEqual(len(empty["skipped"]), 2)
        self.assertEqual(scheduler.discover_task_ids(), [])
        self.assertEqual(self.calls, [[1], [1]])
        live = MemoryExtractionWorker(self.service, worker_id="live", decide=self.decide, limit=2)
        self.assertEqual(live.process_task(self.task)["last_seq"], 2)
        self.assertEqual(live.process_task(self.task)["last_seq"], 4)
        self.assertEqual(self.calls, [[1], [1], [1]])
        self.assertEqual(self.scheduler(live).discover_task_ids(), ["zzz"])

    def test_new_policy_bounded_replay_and_incremental_processing(self):
        for i in range(HISTORY_LIMIT + 5):
            self.append(str(i))
        self.worker().process_task(self.task)
        self.assertEqual(len(self.calls[0]), HISTORY_LIMIT + 5)
        other = self.worker(policy_version="v2")
        other.process_task(self.task)
        self.assertEqual(self.calls[1], self.calls[0][-HISTORY_LIMIT:])
        self.assertFalse(self.worker().process_task(self.task)["events"])
        self.assertFalse(other.process_task(self.task)["events"])
        self.append("new")
        self.worker().process_task(self.task)
        other.process_task(self.task)
        self.assertEqual(self.calls[2:], [[HISTORY_LIMIT + 6]] * 2)

    def test_upgrade_legacy_processing_preserves_live_lease_and_bounds_history(self):
        for i in range(HISTORY_LIMIT + 4):
            self.append(str(i))
        live = self.context.claim_memory_events(self.task, "old", limit=50)
        with self.context.tx() as db:
            db.execute("DROP TABLE ctx_memory_trial_results")
            db.execute("DROP TABLE ctx_memory_trial_progress")
            db.execute("DELETE FROM ctx_schema_version WHERE version=5")
        before = self.read("SELECT * FROM ctx_memory_progress")
        upgraded = self.connect()
        self.worker(service=upgraded).process_task(self.task)
        self.assertEqual(self.calls, [list(range(5, HISTORY_LIMIT + 5))])
        self.assertEqual(self.scheduler(self.worker(service=self.connect())).discover_task_ids(), [])
        self.assertEqual(before, self.read("SELECT * FROM ctx_memory_progress"))
        self.assertTrue(self.context.complete_memory_events(self.task, "old", len(live), live[0]["lease_token"]))

    def test_history_budget_never_drops_new_evidence(self):
        self.append("old")
        self.worker().process_task(self.task)
        self.append("new")
        worker = self.worker(policy_version="v2")
        with patch("super_agent.runtime.memory_worker.HISTORY_EVIDENCE_BYTES", 1):
            self.assertEqual(worker.process_task(self.task)["skipped"], [{"seq": 1, "reason": "history_budget"}])
            self.assertEqual(worker.process_task(self.task)["last_seq"], 2)
        self.assertEqual(self.calls, [[1], [2]])

    def test_concurrent_claim(self):
        self.append("one")
        barrier = Barrier(2)
        workers = [self.worker(), self.worker(service=self.connect())]

        def run(worker):
            barrier.wait(timeout=5)
            return worker.process_task(self.task)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, workers))
        self.assertEqual(sum(bool(r["events"]) for r in results), 1)
        self.assertEqual(self.calls, [[1]])

    def test_lease_loss_before_and_after_send(self):
        self.append("one")
        worker = self.worker()
        trials = worker.trials
        old = trials.claim(self.task, "same-owner", limit=1, lease_seconds=30)[0]
        self.assertFalse(worker.process_task(self.task)["events"])
        with self.context.tx() as db:
            db.execute("UPDATE ctx_memory_trial_progress SET lease_until=''")
        new = trials.claim(self.task, "other", limit=1, lease_seconds=30)[0]
        with self.assertRaises(RuntimeError):
            trials.start_call(self.task, old["lease_token"])
        trials.start_call(self.task, new["lease_token"])
        with self.context.tx() as db:
            db.execute("UPDATE ctx_memory_trial_progress SET lease_until=''")
        self.assertFalse(worker.process_task(self.task)["events"])
        self.assertEqual(self.progress()["state"], "needs_review")
        with self.assertRaises(RuntimeError):
            trials.finish(self.task, new["lease_token"], "no_candidate", {})
        self.assertFalse(trials.resolve(self.task, old["lease_token"], retry=True))
        self.append("later")
        self.assertTrue(trials.resolve(self.task, new["lease_token"], retry=True))
        worker.process_task(self.task)
        self.assertEqual(self.calls, [[1]])
        worker.process_task(self.task)
        self.assertEqual(self.calls, [[1], [2]])

    def test_retry_backoff_and_exhaustion(self):
        self.append("one")
        fail = Mock(side_effect=MemoryDecisionError("malformed response"))
        worker = self.worker(decide=fail)
        scheduler = self.scheduler(worker)
        for _ in range(MAX_ATTEMPTS):
            with self.assertRaises(MemoryDecisionError):
                worker.process_task(self.task)
            self.assertEqual(scheduler.discover_task_ids(), [])
            self.assertFalse(worker.process_task(self.task)["events"])
            with self.context.tx() as db:
                db.execute("UPDATE ctx_memory_trial_progress SET retry_at=''")
        self.assertEqual(self.progress()["state"], "needs_review")
        self.assertEqual(self.progress()["cursor"], 0)
        self.assertEqual(fail.call_count, MAX_ATTEMPTS)
        self.assertEqual(scheduler.run_once(), [])

    def test_result_and_cursor_roll_back_together_on_storage_failure(self):
        self.append("one")
        worker = self.worker()
        # Interrupt the second write after the result insert. Recovery must not
        # infer that the provider failed to receive the first request.
        with self.context.tx() as db:
            db.execute("CREATE TRIGGER stop_trial BEFORE UPDATE OF cursor ON ctx_memory_trial_progress "
                       "WHEN NEW.cursor>OLD.cursor BEGIN SELECT RAISE(ABORT, 'interrupt'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupt"):
            worker.process_task(self.task)
        self.assertEqual(self.progress()["cursor"], 0)
        self.assertEqual(self.read("SELECT * FROM ctx_memory_trial_results"), [])
        with self.context.tx() as db:
            db.execute("DROP TRIGGER stop_trial")
            db.execute("UPDATE ctx_memory_trial_progress SET lease_until=''")
        self.worker(service=self.connect()).process_task(self.task)
        self.assertEqual(self.progress()["state"], "needs_review")
        self.assertEqual(self.calls, [[1]])

    def test_unknown_response_is_held_until_reconciled(self):
        self.append("one")
        fail = Mock(side_effect=TimeoutError("synthetic transport failure"))
        worker = self.worker(decide=fail)
        with self.assertRaises(TimeoutError):
            worker.process_task(self.task)
        row = self.progress()
        self.assertEqual(row["state"], "needs_review")
        self.append("two")
        self.assertEqual(self.scheduler(worker).run_once(), [])
        self.assertFalse(worker.process_task(self.task)["events"])
        self.assertEqual(fail.call_count, 1)
        self.assertTrue(worker.trials.resolve(self.task, row["lease_token"], retry=False))
        self.worker().process_task(self.task)
        self.assertEqual(self.calls, [[2]])

    def test_bootstrap_shadow_and_non_publishing_active_are_both_trials(self):
        for mode, auto in (("shadow", True), ("active", False)):
            with self.subTest(mode=mode):
                cfg = Config(repository="demo/test", context_management_enabled=True,
                             memory_background_enabled=True, memory_background_owner_id="alice",
                             memory_background_source="context",
                             memory_background_mode=mode, memory_auto_publish_enabled=auto)
                gateway = Mock()
                gateway.complete_text.return_value = '{"decisions":[]}'
                app = Application(self.root / mode, cfg, model_gateway=gateway)
                try:
                    self.context = app.context_store
                    self.append("one")
                    scheduler = app.memory_scheduler
                    self.assertTrue(scheduler.pool.worker.dry_run)
                    scheduler.run_once()[0].result(timeout=5)
                    self.assertEqual(scheduler.run_once(), [])
                    self.assertEqual(gateway.complete_text.call_count, 1)
                    self.assertEqual(self.read("SELECT cursor FROM ctx_memory_progress"), [{"cursor": 0}])
                finally:
                    app.close()


@unittest.skipUnless(os.environ.get("SUPER_AGENT_TEST_POSTGRES_DSN"), "requires isolated PostgreSQL")
class PostgresMemoryTrialTests(unittest.TestCase):
    def test_competing_connections_and_restart(self):
        from psycopg.conninfo import conninfo_to_dict
        from super_agent.infrastructure.postgres_store import PostgresStore

        dsn = os.environ["SUPER_AGENT_TEST_POSTGRES_DSN"]
        if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
            self.skipTest("use a dedicated *_test database")

        def connect():
            store = PostgresStore(dsn)
            self.addCleanup(store.close)
            return MemoryService(store, Config(repository="demo/test"), Path("."), context_store=ContextStore(store))

        task = uuid.uuid4().hex
        services = [connect(), connect()]
        context = services[0].context_store
        info = ContextMemory(context, ContextSettings(enabled=True)).save(
            task, info_type="user_context", content="synthetic evidence")
        context.append_memory_event(task, "one", info_id=info["id"])
        decide = Mock(return_value=[])
        barrier = Barrier(2)

        def run(service):
            worker = MemoryExtractionWorker(service, worker_id="pg-trial", dry_run=True, decide=decide)
            barrier.wait(timeout=5)
            return worker.process_task(task)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, services))
        worker = MemoryExtractionWorker(connect(), worker_id="new", dry_run=True, decide=decide)
        self.assertNotIn(task, worker.trials.discover(100))
        self.assertFalse(worker.process_task(task)["events"])
        self.assertEqual(decide.call_count, 1)
        context.append_memory_event(task, "two", info_id=info["id"])
        self.assertEqual(worker.process_task(task)["last_seq"], 2)
        live = MemoryExtractionWorker(services[1], worker_id="live", decide=decide)
        self.assertEqual(live.process_task(task)["processed"], 2)
        self.assertEqual(live.process_task(task)["processed"], 0)
        self.assertEqual(decide.call_count, 3)
