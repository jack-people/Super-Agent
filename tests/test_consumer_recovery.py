"""Independent background consumers. The process exercise requires an empty dedicated *_test database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from super_agent import journal_export, memory_admin
from super_agent.core import Application, Config, UserError
from super_agent.infrastructure import consumer_leases as leases, journal, memory_feed as feed, operational_metrics
from super_agent.runtime.background_consumers import BackgroundConsumers
from tests.test_journal_memory import Contract, proposals


def _abandon(folder, cfg, ready):
    """Exit without any release or shutdown callback after committing claims."""
    app = Application(Path(folder), cfg, database_url=os.environ["SUPER_AGENT_TEST_CONSUMERS_DSN"],
                      model_gateway=Mock())
    worker = app.memory_scheduler.pool.worker
    batch = worker._claim(worker.discover(1)[0])
    claimed = app.consumers.claim("export")
    if not batch or not claimed:
        raise RuntimeError("expected two claims")
    ready.send((batch, claimed.generation))
    ready.close()
    os._exit(0)


class Fixtures:
    complete = Contract.complete
    source = Contract.source
    rows = Contract.rows
    entries = Contract.entries
    worker_for = Contract.worker_for

    def setUp(self):
        Contract.setUp(self)
        cfg = replace(self.cfg, runtime_role="control-plane", dashboard_actor="local-user",
                      journal_export_enabled=True, timeline_export_access=True, consumer_batch_size=1,
                      consumer_lease_seconds=3)
        self.peer = Application(self.folder / "second" if self.dsn else self.folder, cfg,
                                database_url=self.dsn, model_gateway=self.gateway)
        self.addCleanup(self.peer.close)
        self.other = self.peer.memory_scheduler.pool.worker
        self.one = BackgroundConsumers(self.store, cfg, self.app.ledger)
        self.two = self.peer.consumers
        self.export = cfg

    def offset(self, key):
        return self.rows("SELECT * FROM consumer_offsets WHERE " + leases.KEY, key)[0]

    def expire(self, key):
        with self.store.tx() as db:
            db.execute("UPDATE consumer_offsets SET lease_until='2000' WHERE " + leases.KEY, key)

    def due(self, key):
        with self.store.tx() as db:
            db.execute("UPDATE consumer_offsets SET updated_at='2000-01-01T00:00:00+00:00' WHERE " + leases.KEY, key)

    def test_partition_takeover_fences_send_renew_and_publish(self):
        self.source()
        w = self.worker
        part, = w.discover(1)
        key = ("memory", w.mode, w.policy, part)
        old = w._claim(part)
        first = self.offset(key)
        self.assertFalse(self.other.discover(1))
        shadow = self.worker_for(shadow=True)
        shadow.process_task(part)
        self.assertFalse(self.entries(None))
        self.assertEqual(self.offset(("memory", shadow.mode, shadow.policy, part))["cursor"], 1)
        self.assertEqual(self.offset(key)["cursor"], 0)
        self.expire(key)
        self.assertEqual(self.other.discover(1), [part])
        batch = self.other._claim(part)
        self.assertGreater(self.offset(key)["lease_generation"], first["lease_generation"])
        with self.assertRaises(UserError):
            w._prepare(old)
        with self.assertRaises(UserError):
            w._prepare(batch)
        events, origins = self.other._prepare(batch)
        self.expire(key)
        with self.assertRaises(UserError), self.peer.store.tx() as db:
            feed.check_send(db, journal.Scope(self.peer.store, batch, "memory", self.repo, "local-user"))
        with self.assertRaises(UserError):
            self.other._renew(batch)
        self.assertFalse(w.discover(1))
        self.assertEqual(self.rows("SELECT state FROM memory_log_batches WHERE batch_id=?", (batch,))[0]["state"],
                         "review")
        self.source("Always prefer type hints.")
        self.assertEqual(w.process_task(part)["outcomes"], ["published"])
        with self.assertRaises(UserError):
            self.other._finish(batch, events, origins, {}, 1)
        self.assertEqual((len(self.calls), len(self.entries()), self.offset(key)["cursor"]), (1, 1, 1))
        memory_admin.resolve(self.store, self.repo, batch, "close")
        with self.assertRaises(UserError):
            memory_admin.resolve(self.store, self.repo, batch, "close")
        self.assertEqual(self.offset(key)["cursor"], 2)
        self.assertEqual(len(self.entries()), 1)

    def test_slow_call_renews_and_blocks_a_second_host(self):
        entered, release = Event(), Event()

        def slow(packet):
            entered.set()
            if not release.wait(12):
                raise RuntimeError("timeout")
            return proposals(packet)

        self.source()
        w = self.worker_for(decide=slow)
        w.lease = 1.5
        part, = w.discover(1)
        key = ("memory", w.mode, w.policy, part)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(w.process_task, part)
            try:
                self.assertTrue(entered.wait(5))
                first = self.offset(key)
                self.source("Always add annotations.")
                time.sleep(1.8)
                current = self.offset(key)
                self.assertGreater(current["lease_until"], first["lease_until"])
                self.assertEqual(current["lease_generation"], first["lease_generation"])
                self.assertFalse(self.other.discover(1))
                self.assertIsNone(self.other._claim(part))
            finally:
                release.set()
            self.assertEqual(result.result(timeout=5)["processed"], 1)
        self.assertEqual(self.other.process_task(part)["processed"], 1)
        self.assertEqual(self.offset(key)["cursor"], 2)

    def test_export_resume_late_event_access_and_no_body(self):
        project = self.app.projects.create_managed_project(
            repository=self.repo, owner="local-user", source="manual", display_name="fixture")["id"]
        a = self.source("private value", project=project)
        self.source(actor="second")
        old = self.one.claim("export")
        self.assertIsNone(self.two.claim("export"))
        self.expire(old.key)
        next_lease = self.two.claim("export")
        self.assertEqual(self.two.execute("export", next_lease), 1)
        with self.assertRaises(leases.LeaseLost):
            self.one.execute("export", old)
        first = journal_export.page(self.store, self.export, limit=1)
        self.assertEqual(first["items"][0]["interaction_id"], a)
        self.assertNotIn("private value", json.dumps(first))
        b = self.source()
        with self.store.tx() as db:
            db.execute("UPDATE interaction_events SET recorded_at='2000-01-01T00:00:00+00:00' WHERE interaction_id=?", (b,))
        for n in (1, 0):
            self.due(old.key)
            self.assertEqual(self.one.execute("export", self.one.claim("export")), n)
        second = journal_export.page(self.store, self.export, after=first["next"])
        self.assertEqual((second["next"], second["items"][0]["interaction_id"]), (2, b))
        with self.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (project,))
        page = journal_export.page(self.peer.store, self.export)
        self.assertEqual(page["items"], second["items"])
        self.assertEqual(self.offset(old.key)["cursor"], 2)
        other = replace(self.export, journal_export_destination="second")
        self.assertFalse(journal_export.page(self.store, other)["items"])
        with self.assertRaises(UserError):
            journal_export.page(self.store, self.cfg)

    def test_initial_probe_allows_only_one_missing_sample(self):
        monitor = self.app.monitor
        with self.store.tx() as db:
            db.execute("DELETE FROM consumer_results WHERE " + leases.KEY + " AND object_key='latest'",
                       leases.MONITOR_KEY)
        with patch.object(monitor, "thread", object()), self.store.tx(write=False) as db:
            for updated, warning in ((None, False), (1, True)):
                with patch.object(monitor, "updated", updated):
                    sample = operational_metrics._shared_journal(db, self.app)
                    issues = {}
                    monitor._warnings({"schema": True, "journal": sample}, issues)
                    self.assertEqual("journal_unavailable" in issues, warning)

    def test_cleanup_rolls_back_and_monitor_survives(self):
        identity = self.source()
        with self.store.tx() as db:
            db.execute("UPDATE interaction_contents SET expires_at='2000' WHERE interaction_id=?", (identity,))
        body = ("SELECT 1 FROM interaction_bodies b JOIN interaction_contents c ON b.content_ref=c.content_ref "
                "WHERE c.interaction_id=?")
        claim = self.one.claim("cleanup")
        monitor = self.two.claim("monitor")
        self.assertIsNone(self.two.claim("cleanup"))
        self.assertIsNone(self.one.claim("monitor"))
        with self.assertRaises(leases.LeaseLost):
            self.one.execute("cleanup", monitor)
        with patch.object(leases.Lease, "complete", side_effect=leases.LeaseLost()), self.assertRaises(leases.LeaseLost):
            self.one.execute("cleanup", claim)
        self.assertTrue(self.rows(body, (identity,)))
        self.assertEqual(self.offset(claim.key)["cursor"], 0)
        self.expire(claim.key)
        self.two.execute("cleanup", self.two.claim("cleanup"))
        self.assertFalse(self.rows(body, (identity,)))
        self.assertGreaterEqual(self.offset(claim.key)["cursor"], 1)
        self.expire(monitor.key)
        sample = self.one.execute("monitor", self.one.claim("monitor"))
        with self.assertRaises(leases.LeaseLost):
            self.two.execute("monitor", monitor)
        with patch.object(self.peer.monitor, "thread", object()), self.peer.store.tx(write=False) as db:
            self.assertEqual(operational_metrics._shared_journal(db, self.peer), sample)
        self.assertEqual(self.offset(monitor.key)["cursor"], 1)
        self.assertIsNone(self.two.claim("monitor"))
        self.assertIsNone(self.one.claim("cleanup"))

    def test_legacy_handover_fences_a_replaced_context_token(self):
        from super_agent.application.memory import MemoryService
        from super_agent.runtime.context.config import ContextSettings
        from super_agent.runtime.context.memory import ContextMemory
        from super_agent.runtime.context.storage import ContextStore
        from super_agent.runtime.memory_worker import MemoryExtractionWorker
        from tests.memory_support import bind_task

        memory_admin.switch(self.store, self.repo, "context", 1)
        context = ContextStore(self.store)
        service = MemoryService(self.store, self.cfg, self.folder, context_store=context)
        task = uuid4().hex
        bind_task(self.store, task, repo=self.repo, actor="local-user", project=None)
        info = ContextMemory(context, ContextSettings(enabled=True)).save(
            task, info_type="user_context", content="Always use type hints.", source_step="instruction",
            content_ref="user_prompt")
        context.append_memory_event(task, "input", info_id=info["id"], kind="user_context")

        def decide(packet):
            with self.store.tx() as db:
                db.execute("UPDATE ctx_memory_progress SET lease_token=? WHERE task_id=?", (uuid4().hex, task))
            return [{"source_event_seq": packet["events"][0]["seq"], "title": "type hints",
                     "content": "Always use type hints.", "scope": "resident"}]

        worker = MemoryExtractionWorker(service, worker_id="legacy", managed=True, decide=decide)
        with self.assertRaises(leases.LeaseLost):
            worker.process_task(task)
        self.assertFalse(self.entries(None))

    def test_export_transaction_rolls_back_and_rechecks_owner(self):
        self.source()
        lease = self.one.claim("export")
        with self.assertRaises(leases.LeaseLost):
            journal_export.publish(self.peer.store, self.export, lease)
        with patch.object(leases.Lease, "complete", side_effect=leases.LeaseLost()), self.assertRaises(leases.LeaseLost):
            self.one.execute("export", lease)
        self.assertFalse(journal_export.page(self.store, self.export)["items"])
        self.assertEqual(self.offset(lease.key)["cursor"], 0)
        self.expire(lease.key)
        self.assertEqual(self.two.execute("export", self.two.claim("export")), 1)
        self.assertEqual(journal_export.page(self.store, self.export)["next"], 1)

    def test_role_and_config_boundaries(self):
        for change in (dict(consumer_jobs=["monitor"] * 2), dict(consumer_jobs=["unknown"]),
                       dict(consumer_batch_size=True), dict(consumer_lease_seconds=0),
                       dict(journal_export_enabled=True), dict(journal_export_destination="../bad")):
            with self.assertRaises(UserError):
                Config(**change)
        self.assertNotIn("export", self.app.consumers.jobs)
        with self.assertRaises(UserError):
            Application(self.folder / "invalid", replace(self.cfg, runtime_role="consumer"), database_url=self.dsn)
        with self.assertRaises(UserError):
            Application(self.folder / "local", replace(self.export, runtime_role="consumer", consumer_jobs=["export"]))
        worker = Application(self.folder, replace(self.cfg, runtime_role="worker"), database_url=self.dsn,
                             model_gateway=self.gateway)
        self.addCleanup(worker.close)
        self.assertIsNone(worker.consumers)
        self.assertIsNone(worker.memory_scheduler)


class SQLiteConsumers(Fixtures, unittest.TestCase):
    dsn = None


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_CONSUMERS_DSN"), "requires a dedicated empty *_test database")
class PostgresConsumers(Fixtures, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = os.environ["SUPER_AGENT_TEST_CONSUMERS_DSN"]
        with psycopg.connect(cls.dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing non-test or non-empty database")

    def test_export_only_cli_needs_no_worker_or_local_ledger(self):
        identity = self.source()
        path = self.folder / "export.json"
        state = self.folder / "independent"
        path.write_text(json.dumps(dict(repository=self.repo, allowed_actors=["local-user"],
                                        consumer_jobs=["export"], timeline_export_access=True,
                                        journal_export_enabled=True)), encoding="utf-8")
        env = dict(os.environ, SUPER_AGENT_DATABASE_URL=self.dsn)
        args = ["--state-dir", str(state), "--config", str(path)]
        key = self.one.jobs["export"][0]
        with subprocess.Popen([sys.executable, "-B", "-m", "super_agent", "--role", "consumer", *args],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline and child.poll() is None:
                    if self.rows("SELECT 1 FROM consumer_offsets WHERE " + leases.KEY + " AND cursor>0", key):
                        break
                    time.sleep(0.1)
                self.assertIsNone(child.poll())
                result = subprocess.run([sys.executable, "-B", "-m", "super_agent.journal_export", *args],
                                        env=env, capture_output=True, check=True, timeout=25)
                self.assertEqual(json.loads(result.stdout)["items"][0]["interaction_id"], identity)
                self.assertFalse((state / "worker-budget.sqlite").exists())
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(8)
                    except subprocess.TimeoutExpired:
                        child.kill()

    def test_process_exit_resumes_memory_and_export_from_committed_position(self):
        from super_agent.infrastructure.postgres_budget import policy
        cfg = replace(self.export, runtime_role="consumer", consumer_jobs=("memory", "export", "reconcile"),
                      memory_background_interval_seconds=0.5, postgres_budget_ledger_id=str(uuid4()))
        with self.store.tx() as db:
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                       (cfg.postgres_budget_ledger_id, policy(cfg, cfg.executor_task_tokens)))
        self.addCleanup(self.deactivate_fixture, cfg.postgres_budget_ledger_id)
        first = self.source(kind="tool.started")
        lease = self.one.claim("export")
        self.one.execute("export", lease)
        self.due(lease.key)
        second = self.source()
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe(False)
        with reader, writer:
            child = ctx.Process(target=_abandon, args=(self.folder / "failed", cfg, writer))
            child.start()
            child.join(20)
            if child.is_alive():
                child.kill()
                child.join()
                self.fail("consumer did not exit")
            self.assertEqual(child.exitcode, 0)
            self.assertTrue(reader.poll(2))
            batch, generation = reader.recv()
        standby = Application(self.folder / "standby", cfg, database_url=self.dsn, model_gateway=self.gateway)
        self.addCleanup(standby.close)
        self.assertFalse(hasattr(standby, "workers"))
        reconcile = standby.consumers.claim("reconcile")
        self.expire(reconcile.key)
        with self.assertRaises(leases.LeaseLost):
            standby.consumers.execute("reconcile", reconcile)
        standby.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.entries() and self.offset(lease.key)["cursor"] >= 2:
                break
            time.sleep(0.1)
        standby.close()
        self.assertGreater(self.offset(lease.key)["lease_generation"], generation)
        self.assertIsNone(self.offset(reconcile.key)["lease_owner"])
        self.assertEqual((len(self.entries()), len(self.calls)), (1, 1))
        self.assertFalse(self.worker.discover(1))
        self.assertEqual(self.rows("SELECT state FROM memory_log_batches WHERE batch_id=?", (batch,))[0]["state"],
                         "retried")
        self.assertEqual(len(self.rows("SELECT 1 FROM model_usage WHERE budget_ledger_id=?",
                                       (cfg.postgres_budget_ledger_id,))), 1)
        page = journal_export.page(self.store, cfg, limit=2)
        self.assertEqual([item["interaction_id"] for item in page["items"]], [first, second])

    def deactivate_fixture(self, ledger):
        # Keep accounting references intact until the dedicated database is discarded.
        with self.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET state='staging' WHERE ledger_id=?", (ledger,))
