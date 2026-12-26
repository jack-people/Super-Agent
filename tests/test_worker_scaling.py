"""Concurrent Worker dispatch and stale effects. All inputs and model usage are synthetic."""
from contextlib import closing
from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure import execution_lease
from super_agent.runtime.context.checkpoint import CheckpointManager
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.models import Checkpoint, TaskState
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.executors import SimulatedExecutor
from super_agent.runtime.worker_budget import BudgetExceeded
from super_agent.watchdog.service import Watchdog


def settings(**options):
    base = dict(workers=1, step_delay=0, max_attempts=3, heartbeat_timeout=2,
                recovery_retry_base_seconds=0.1, watchdog_semantic_enabled=False,
                executor_input_usd_per_million=1, executor_output_usd_per_million=2)
    return Config(**{**base, **options})


def submit(app):
    key = uuid4().hex
    return app.engine.receive(dict(source="manual", external_id=key, kind="issue",
                                   repository=app.engine.config.repository, actor="local-user",
                                   addressed=True, text="Implement a counter and verify it",
                                   thread_key="web:" + key))["task_id"]


def wait_for(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting for worker state")


class WorkerLeaseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = Application(Path(temp.name), settings())
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.engine = self.app.engine
        self.task = submit(self.app)
        self.watchdog = Watchdog(self.store, self.engine.config, self.app.workers)

    def claim(self, slot=1):
        worker = self.app.workers.identity(slot)
        lease = execution_lease.Execution(self.store, worker, 20, self.app.workers._pulse)
        self.addCleanup(lease._stop.set)
        with lease.bind():
            claimed = self.engine.claim(worker)
        lease._stop.set()
        lease._thread.join()
        return lease, claimed

    def expire(self):
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET lease_until_ms=0 WHERE ticket_id=?", (self.task,))

    def test_tool_thread_observes_lease_and_cannot_publish_after_expiry(self):
        from super_agent.tools.dispatcher import ToolDispatcher
        owner, _ = self.claim()

        def check():
            with self.store.tx(write=False) as db:
                return execution_lease.owns(db, self.store, self.task, owner.assignment)

        def publish():
            with execution_lease.publication():
                return True

        with owner.bind():
            self.assertEqual(ToolDispatcher._run_with_timeout(check, (), 5), (True, None, False))
            self.expire()
            self.assertEqual(ToolDispatcher._run_with_timeout(check, (), 5), (False, None, False))
            result, error, timeout = ToolDispatcher._run_with_timeout(publish, (), 5)
            self.assertIsNone(result)
            self.assertIsInstance(error, execution_lease.ExecutionLost)
            self.assertFalse(timeout)
        self.assertEqual(ToolDispatcher._run_with_timeout(execution_lease.current, (), 5), (None, None, False))

    def test_expiry_is_final_before_reclaim_and_startup_preserves_peer(self):
        owner, task = self.claim()
        self.engine.recover()
        self.assertIsNone(self.engine.claim("another"))
        self.assertFalse(self.engine.heartbeat(self.task, owner.assignment))
        impostor = execution_lease.Execution(self.store, self.app.workers.identity(2), 20, None)
        impostor.task, impostor.assignment = self.task, owner.assignment
        with impostor.bind():
            self.assertFalse(self.engine.heartbeat(self.task, owner.assignment))
            self.assertIsNone(self.engine.finish(self.task, "failed", assignment_id=owner.assignment))
        with owner.bind():
            self.assertTrue(self.engine.heartbeat(self.task, owner.assignment))
            self.assertIsNone(self.engine.finish(self.task, "ready_for_review", workspace="other",
                                                 assignment_id=owner.assignment))
            self.expire()
            self.assertFalse(self.engine.heartbeat(self.task, owner.assignment))
            self.assertIsNone(self.engine.finish(self.task, "ready_for_review", assignment_id=owner.assignment))
            self.assertFalse(self.store.ack_assignment_events(owner.assignment, task["thread_id"], 500))
            with self.assertRaises(execution_lease.ExecutionLost):
                with execution_lease.publication():
                    self.fail("expired publication")
        self.assertEqual(self.store.task(self.task)["task"]["status"], "running")
        self.assertEqual(len(self.watchdog.inspect_once()), 1)
        self.assertFalse(self.watchdog.inspect_once())
        self.assertIsNone(self.store.task(self.task)["task"]["current_assignment_id"])

    def test_scan_must_recheck_and_stale_binding_cannot_block_successor(self):
        owner, task = self.claim()
        stale = self.store.running_assignments()[0]
        stale["lease_until_ms"] = 0
        with patch.object(self.store, "running_assignments", return_value=[stale]):
            self.assertEqual(self.watchdog.inspect_once(), [])
        ctx = ContextStore(self.store)
        with owner.bind():
            ctx.create_state(TaskState(task_id=self.task))
            self.assertTrue(ctx.claim_lease(self.task, owner.assignment, "2099", assignment=owner.assignment)["ok"])
            ctx.save_checkpoint(Checkpoint(self.task, 2, 7, owner.assignment, "2099", "digest", "snapshot",
                                           assignment=owner.assignment, epoch=1))
        manager = CheckpointManager(ctx, ContextSettings(), owner="second")
        self.assertEqual(manager.resume(self.task)["status"], "lease_held")
        self.expire()
        self.watchdog.inspect_once()
        resumed = manager.resume(self.task)
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(resumed["checkpoint"]["cursor"], 7)
        self.assertEqual(resumed["checkpoint"]["epoch"], 1)
        successor = wait_for(lambda: self.engine.claim("second"))
        self.assertTrue(ctx.claim_lease(self.task, "second", "2099", assignment=successor["assignment_id"])["ok"])
        with owner.bind():
            self.engine.dispatcher._block_after_claim(task, "late error")
            with self.assertRaises(execution_lease.ExecutionLost):
                ctx.record_event("too-late", self.task, "test", {})
        self.assertEqual(self.store.task(self.task)["task"]["current_assignment_id"], successor["assignment_id"])
        self.assertEqual(ctx.lease_state(self.task)["lease_owner"], "second")

    def test_workspace_and_snapshot_are_specific_to_assignment(self):
        owner, task = self.claim()
        workers = self.app.workers
        directory = workers.directory / owner.assignment[:2] / owner.assignment
        result = {"status": "ready_for_review", "workspace": str(directory)}
        with self.assertRaisesRegex(RuntimeError, "workspace owner"):
            workers._verify_workspace(task, directory, dict(result, workspace="foreign"))
        with self.assertRaisesRegex(RuntimeError, "artifact owner"):
            workers._verify_workspace(task, directory, dict(result, result=json.dumps({"artifact": "other"})))
        root = self.engine.router.artifacts.snapshots.root_dir
        data = dict(snapshot_id="snap-owned", snapshot_sha256="digest", snapshot_uri=str(root / "snap-owned.json"))
        with patch.object(self.engine.router.artifacts, "manifest", return_value={"request_id": self.task + ":old"}):
            with self.assertRaisesRegex(RuntimeError, "snapshot owner"):
                workers._verify_workspace(task, directory, dict(result, result=json.dumps(data)))
        directory.mkdir(parents=True)
        with owner.bind(), self.assertRaisesRegex(RuntimeError, "reused assignment workspace"):
            workers.execute(task)

    def test_lost_pause_and_cancel_are_not_retried(self):
        self.claim()
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='pausing' WHERE id=?", (self.task,))
        self.expire()
        self.watchdog.inspect_once()
        self.assertEqual(self.store.task(self.task)["task"]["status"], "paused")
        self.task = submit(self.app)
        self.claim()
        self.engine.tickets.cancel(self.task)
        self.expire()
        self.watchdog.inspect_once()
        self.assertEqual(self.store.task(self.task)["task"]["status"], "cancelled")

    def test_unconfirmed_process_is_not_run_twice(self):
        self.claim()
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET executor_type='local_process' WHERE ticket_id=?", (self.task,))
            db.execute("UPDATE tasks SET workspace='started' WHERE id=?", (self.task,))
        self.expire()
        self.watchdog.inspect_once()
        self.assertEqual(self.store.task(self.task)["task"]["status"], "blocked")
        self.assertIsNone(self.engine.claim("another"))

    def test_worker_ignores_another_repository(self):
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET repository='elsewhere' WHERE id=?", (self.task,))
        owner = self.app.workers.identity(1)
        with execution_lease.Execution(self.store, owner, 20, None).bind():
            self.assertIsNone(self.engine.claim(owner))
        self.assertEqual(self.store.task(self.task)["task"]["status"], "queued")

    def test_expired_context_cannot_be_resurrected_before_successor_claims(self):
        ctx = ContextStore(self.store)
        ctx.create_state(TaskState(task_id=self.task))
        claim = ctx.claim_lease(self.task, "old", "2000", assignment="expired")
        self.assertFalse(ctx.renew_lease(self.task, "old", "2099", expected_epoch=claim["epoch"],
                                         assignment="expired")["ok"])


def worker_process(root, key, mode, entered, release, stop):
    config = settings(runtime_role="worker", postgres_budget_ledger_id=key,
                      executor_daily_usd=0.000556 if mode == "race" else 0,
                      workers=2 if mode == "race" else 1)
    with closing(Application(root, config, os.environ["SUPER_AGENT_TEST_WORKER_DSN"])) as app:
        class Controlled(SimulatedExecutor):
            def execute(self, task, workspace, **callbacks):
                budget = app.ledger.worker(task["id"], config)
                try:
                    reserved = budget.reserve(100, 100)
                except BudgetExceeded as exc:
                    if mode != "race" or str(exc) != "daily_usd":
                        raise
                    reserved = None
                entered.put((task["id"], task["worker_id"], task["assignment_id"], reserved))
                if not release.wait(45):
                    raise TimeoutError("release")
                if reserved:
                    for _ in range(2):
                        budget.settle(reserved, {"prompt_tokens": 17, "completion_tokens": 4})
                if mode == "partition":
                    try:
                        budget.reserve(10, 10)
                    except execution_lease.ExecutionLost:
                        entered.put("stale reservation rejected")
                    return {"status": "ready_for_review", "result": '{"summary":"late"}'}
                return super().execute(task, workspace, **callbacks)

        app.workers.executor = Controlled(config)
        if mode == "partition":
            # Remain alive with an outstanding request, without refreshing the DB lease.
            app.workers._pulse = lambda session: True
        app.start()
        stop.wait(60)


class PostgresScalingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_WORKER_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires a dedicated empty PostgreSQL *_test database")
        import psycopg
        from super_agent.infrastructure.postgres_store import PostgresStore
        with psycopg.connect(cls.dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing non-test or non-empty database")
        cls.store = PostgresStore(cls.dsn)
        cls.addClassCleanup(cls.store.close)

    def prepare(self, race=False):
        from super_agent.infrastructure.postgres_budget import policy
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = str(uuid4())
        cfg = settings(postgres_budget_ledger_id=self.key, executor_daily_usd=0.000556 if race else 0)
        with self.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET state='frozen' WHERE state='active'")
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                       (self.key, policy(cfg, cfg.executor_task_tokens)))
        self.app = Application(self.root / "setup", replace(cfg, runtime_role="coordinator"), self.dsn)
        self.addCleanup(self.app.close)
        self.watchdog = Watchdog(self.app.store, cfg)
        self.mp = multiprocessing.get_context("spawn")
        self.entered = self.mp.Queue()
        self.addCleanup(self.entered.close)

    def spawn(self, mode):
        release, stop = self.mp.Event(), self.mp.Event()
        process = self.mp.Process(target=worker_process, args=(
            self.root / uuid4().hex, self.key, mode, self.entered, release, stop))
        process.start()

        def close():
            stop.set()
            release.set()
            process.join(15)
            if process.is_alive():
                process.terminate()
                process.join(5)
            self.assertEqual(process.exitcode, 0)
            process.close()

        self.addCleanup(close)
        return release

    def charges(self):
        with self.store.tx(write=False) as db:
            return db.execute("SELECT * FROM budget_entries WHERE ledger_id=? AND kind='charge'",
                              (self.key,)).fetchall()

    def done(self, task):
        state = self.store.task(task)["task"]
        self.assertIn(state["status"], ("queued", "running", "ready_for_review"), state["error"])
        return state if state["status"] == "ready_for_review" else None

    def test_four_slots_skip_locked_and_share_one_daily_quota(self):
        self.prepare(race=True)
        tasks = [submit(self.app) for _ in range(9)]
        # The separate store holds the queue head while four workers make progress.
        with self.store.tx() as db:
            head = self.store.next_queued_task(db)["id"]
            releases = [self.spawn("race"), self.spawn("race")]
            claims = [self.entered.get(timeout=30) for _ in range(4)]
            self.assertEqual(len({r[0] for r in claims}), 4)
            self.assertNotIn(head, [r[0] for r in claims])
            self.assertEqual(len({r[1] for r in claims}), 4)
            self.assertEqual(len({r[1].split(":")[3] for r in claims}), 2)
            self.assertEqual(sum(bool(r[3]) for r in claims), 1)
            self.assertEqual(len(self.charges()), 1)
            time.sleep(2.4)
            self.assertFalse(self.watchdog.inspect_once())
            self.assertTrue(all(row["lease_until_ms"] > row["db_ms"] for row in self.app.store.running_assignments()))
        for event in releases:
            event.set()
        wait_for(lambda: all(self.done(t) for t in tasks))
        for task in tasks:
            assignments = self.store.assignments(task)
            self.assertEqual(len(assignments), 1)
            self.assertIn(assignments[0]["id"], self.done(task)["workspace"])
        charges = self.charges()
        self.assertEqual(len(charges), 1)
        self.assertEqual((charges[0]["tokens"], charges[0]["status"]), (21, "settled"))

    def test_expired_worker_can_only_settle_its_own_original_request(self):
        self.prepare()
        self.app.start()
        task = submit(self.app)
        release = self.spawn("partition")
        _, first, old, old_key = self.entered.get(timeout=30)
        next_release = self.spawn("resume")
        _, second, new, new_key = self.entered.get(timeout=30)
        self.assertNotEqual(first, second)
        self.assertNotEqual(old, new)
        self.assertFalse(self.app.engine.heartbeat(task, old))
        with self.assertRaises(BudgetExceeded):
            self.app.ledger.worker(task, self.app.engine.config).settle(
                new_key, {"prompt_tokens": 110, "completion_tokens": 20})
        release.set()
        self.assertEqual(self.entered.get(timeout=10), "stale reservation rejected")
        self.assertEqual(self.store.task(task)["task"]["current_assignment_id"], new)
        next_release.set()
        state = wait_for(lambda: self.done(task))
        self.assertIn(new, state["workspace"])
        self.assertNotIn("late", json.loads(state["result"])["summary"])
        self.assertCountEqual([a["status"] for a in self.store.assignments(task)], ["interrupted", "succeeded"])
        self.assertCountEqual([(r["assignment_id"], r["attempt_id"], r["tokens"]) for r in self.charges()],
                              [(old, old_key, 21), (new, new_key, 21)])
        with self.store.tx(write=False) as db:
            artifacts = db.execute("SELECT assignment_id FROM artifacts WHERE ticket_id=?", (task,)).fetchall()
            self.assertEqual([r["assignment_id"] for r in artifacts], [new])

    def test_cross_node_quarantine_skips_only_affected_ticket_and_pins_billing_zone(self):
        from super_agent.domain.errors import UserError
        from super_agent.infrastructure.postgres_budget import PostgresLedger
        self.prepare()
        cfg = replace(self.app.engine.config, cross_node_enabled=True)
        ledger = PostgresLedger(self.app.store, cfg, self.root)
        self.assertEqual(ledger.verify_deployment()["timezone"], "UTC")
        with self.assertRaisesRegex(BudgetExceeded, "missing_execution_owner"):
            ledger.worker("no-owner", cfg).reserve(100, 20)
        first = submit(self.app)
        second = submit(self.app)
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET created_at='2000-01-01' WHERE id=?", (first,))
            db.execute("INSERT INTO budget_entries(ledger_id,attempt_id,call_id,task_id,kind,billing_day,"
                       "status,reserved_tokens,reserved_nano_usd) VALUES(?,?,?,?,'charge',current_date,"
                       "'pending',100,100)", (self.key, "lost", "lost", first))
            for state in ("pending", "unknown", "disputed", "released"):
                db.execute("UPDATE budget_entries SET status=?,disputed=? WHERE ledger_id=? AND attempt_id='lost'",
                           (state if state != "disputed" else "released", state == "disputed", self.key))
                for peek in (True, False):
                    selected = self.store.next_queued_task(db, repository=cfg.repository, ledger_id=self.key,
                                                           peek=peek)
                    self.assertEqual(selected["id"], first if state == "released" else second)
            db.execute("UPDATE tasks SET next_retry_at='2090-01-01T00:00:00.000+00:00' WHERE id=?", (first,))
            with patch("super_agent.infrastructure.postgres_store.now", return_value="2099-01-01"):
                self.assertEqual(self.store.next_queued_task(db, repository=cfg.repository, ledger_id=self.key)["id"],
                                 second)
            db.execute("UPDATE tasks SET status='cancelled' WHERE id IN (?,?)", (first, second))
            db.execute("UPDATE budget_ledgers SET timezone='Asia/Shanghai' WHERE ledger_id=?", (self.key,))
        with self.assertRaisesRegex(UserError, "timezone changed"):
            ledger.verify_deployment()

    def test_changed_ledger_policy_stops_claim_before_mutation(self):
        from super_agent.domain.errors import UserError
        self.prepare()
        task = submit(self.app)
        with self.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET policy='[]' WHERE ledger_id=?", (self.key,))
        owner = self.app.workers.identity(1)
        with execution_lease.Execution(self.app.store, owner, 20, None).bind():
            with self.assertRaisesRegex(UserError, "policy mismatch"):
                self.app.engine.claim(owner)
        self.assertEqual(self.store.task(task)["task"]["status"], "queued")
        self.assertFalse(self.store.assignments(task))
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (task,))
