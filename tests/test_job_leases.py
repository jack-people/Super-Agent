"""Durable background job ownership, forced failover, and real process cancellation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent.bootstrap.application import Application
from super_agent.application.outbox import OutboxDispatcher
from super_agent.config import Config
from super_agent.domain.clock import now
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.job_admin import confirm_stopped
from super_agent.infrastructure.job_leases import LostJobLease
from super_agent.infrastructure.postgres_store import PostgresStore

ROOT = Path(__file__).resolve().parents[1]


def wait_for(probe, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := probe():
            return value
        time.sleep(0.05)
    raise AssertionError("job did not reach the expected state")


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def make_thread(app):
    key = uuid4().hex
    return app.engine.receive({"source": "manual", "external_id": key, "thread_key": "web:" + key,
                               "repository": app.engine.config.repository, "actor": "local-user",
                               "kind": "issue", "text": "@super-agent run checks", "addressed": True})["thread_id"]


def expire(store, job_id):
    with store.tx() as db:
        db.execute("UPDATE background_jobs SET lease_until_ms=1 WHERE id=?", (job_id,))


def host_fixture():
    root = Path(sys.argv[1])
    cfg = Config(runtime_role="coordinator", step_delay=0.5, job_lease_seconds=3, monitor_interval_seconds=1)
    app = Application(root, cfg, os.environ["SUPER_AGENT_DATABASE_URL"])
    try:
        app.start()
        print("active")
        wait_for(lambda: (root / "start").exists(), 60)
        app.jobs.start_job(sys.argv[2], simulated_steps=10)
        time.sleep(60)
    finally:
        app.close()


class LeaseContract:
    dsn = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config(runtime_role="coordinator", job_lease_seconds=3, step_delay=0.04,
                          monitor_interval_seconds=1, workers=1)
        self.app = self.open("owner")
        self.other = self.open("other")
        self.tid = make_thread(self.app)
        self.job = self.app.jobs
        self.store = self.app.store

    def open(self, name, cfg=None):
        app = Application(self.root / (name if self.dsn else "shared"), cfg or self.cfg, self.dsn)
        self.addCleanup(app.close)
        return app

    def parked(self, **kwargs):
        with patch.object(self.job, "_launch") as launch:
            row = self.job.start_job(self.tid, **kwargs)
        return row["id"], launch.call_args.args[0]

    def test_registration_is_atomic_and_limits_are_shared(self):
        for value in [True, 0, 2, 3601]:
            with self.assertRaises(UserError):
                replace(self.cfg, job_lease_seconds=value)
        with (patch.object(self.store, "write_realtime_event", side_effect=DatabaseUnavailable()),
              patch.object(self.job, "_launch") as launch, self.assertRaises(DatabaseUnavailable)):
            self.job.start_job(self.tid)
        launch.assert_not_called()
        self.assertEqual(self.job.list_jobs(thread_id=self.tid), [])
        job_id, lease = self.parked(notify_thread=False)
        self.other.jobs.max_jobs_per_thread = 1
        with self.assertRaises(UserError):
            self.other.jobs.start_job(self.tid)
        self.assertFalse(self.job.leases.heartbeat(lease))
        self.assertEqual(self.other.jobs.recover_interrupted(), 0)
        row = self.other.jobs.get_job(job_id)
        self.assertEqual(row["generation"], 1)
        self.assertEqual(row["lease_until_ms"] - row["heartbeat_ms"], 3000)
        self.job.leases.finish(lease, "cancelled")

    def test_expiry_race_fences_old_output_heartbeat_result_and_legacy_upsert(self):
        job_id, old = self.parked(simulated_steps=2, notify_thread=False)
        prior = self.job.get_job(job_id)
        self.job.leases.output(old, "first", 1)
        expire(self.store, job_id)
        with self.assertRaises(LostJobLease):
            self.job.leases.heartbeat(old)
        # Both connections race on the same expired generation.
        barrier = threading.Barrier(2)

        def attempt(manager):
            barrier.wait(timeout=5)
            return manager, manager.leases.claim_expired()

        with ThreadPoolExecutor(2) as pool:
            winners = [(m, c) for m, c in pool.map(attempt, (self.job, self.other.jobs)) if c]
        self.assertEqual(len(winners), 1)
        manager, (lease, job) = winners[0]
        self.assertEqual(lease.generation, 2)
        self.assertEqual(job["completed_steps"], 1)
        with self.assertRaises(LostJobLease):
            self.job.leases.output(old, "stale", 2)
        with self.assertRaises(LostJobLease):
            self.job.leases.finish(old, "failed")
        manager._launch(lease, job)
        wait_for(lambda: self.job.get_job(job_id)["status"] == "completed")
        self.store.upsert_background_job(dict(prior, status="failed"))
        final = self.job.get_job(job_id)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["output_lines"], ["first", "[job step 2/2] background check completed"])
        with self.store.tx(write=False) as db:
            names = [r["event_type"] for r in db.execute(
                "SELECT event_type FROM realtime_events WHERE thread_id=? AND event_type LIKE ? ORDER BY seq", (self.tid, "job.%"))]
        self.assertEqual(names, ["job.started", "job.output", "job.recovered", "job.output", "job.completed"])

    def test_expiry_during_event_write_rolls_back_progress_and_alerts(self):
        job_id, lease = self.parked(notify_thread=False)
        original = self.store.write_realtime_event
        clock = self.job.leases._time

        def delay_commit(*args):
            result = original(*args)
            tick.return_value = 2**60
            tick.side_effect = None
            return result

        with (patch.object(self.job.leases, "_time", side_effect=clock) as tick,
              patch.object(self.store, "write_realtime_event", side_effect=delay_commit),
              self.assertRaises(LostJobLease)):
            self.job.leases.output(lease, "uncommitted", 1)
        self.assertEqual(self.job.get_job(job_id)["completed_steps"], 0)
        expire(self.store, job_id)
        self.app.monitor.refresh()
        self.assertIn("job_expired", self.app.monitor.active)
        self.other.jobs.cancel_job(job_id)
        self.other.jobs.recover_interrupted()
        self.app.monitor.refresh()
        self.assertNotIn("job_expired", self.app.monitor.active)
        self.assertEqual(self.job.get_job(job_id)["output_lines"], [])

    def test_callback_handoff_rollback_retry_and_no_duplicates(self):
        job_id, lease = self.parked(simulated_steps=1)
        self.job.leases.output(lease, "done", 1)
        self.assertTrue(self.job.leases.finish(lease, "completed", 0))
        inbox = self.other.inbox
        insert = inbox.insert_job_result

        def fail_after_insert(db, job):
            insert(db, job)
            raise DatabaseUnavailable()

        with patch.object(inbox, "insert_job_result", side_effect=fail_after_insert):
            with self.assertRaises(DatabaseUnavailable):
                self.other.jobs.leases.relay_one(inbox)
        self.assertEqual(self.job.get_job(job_id)["callback_state"], "pending")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda app: app.jobs.leases.relay_one(app.inbox), [self.app, self.other]))
        self.assertEqual(self.job.get_job(job_id)["callback_state"], "queued")
        self.assertTrue(inbox.run_once())
        self.assertFalse(inbox.run_once())
        with self.store.tx(write=False) as db:
            for table in ("message_inbox", "events"):
                self.assertEqual(db.execute("SELECT count(*) AS n FROM " + table + " WHERE external_id=?",
                                            ("job-done-" + job_id,)).fetchone()["n"], 1)

    def test_cancel_intent_survives_takeover_and_orphans_stay_unclaimed(self):
        job_id, _ = self.parked()
        pending = self.other.jobs.cancel_job(job_id)
        self.assertTrue(pending["cancel_requested"])
        self.assertEqual(pending["status"], "running")
        self.assertIsNone(pending["finished_at"])
        expire(self.store, job_id)
        legacy_id = uuid4().hex
        self.store.upsert_background_job({"id": legacy_id, "thread_id": self.tid})
        self.assertEqual(self.other.jobs.recover_interrupted(), 1)
        self.assertEqual(self.job.get_job(job_id)["status"], "cancelled")
        self.assertEqual(self.job.get_job(job_id)["callback_state"], "off")
        self.assertTrue(self.job.get_job(legacy_id)["recovery_required"])
        self.assertEqual(self.job.get_job(legacy_id)["generation"], 0)
        with self.assertRaises(UserError):
            self.other.jobs.cancel_job(legacy_id)
        confirm_stopped(self.store, legacy_id, 0, str(uuid4()))
        self.assertEqual(self.job.get_job(legacy_id)["status"], "interrupted")
        with self.assertRaises(UserError):
            confirm_stopped(self.store, legacy_id, 0, str(uuid4()))

    def test_remote_process_cancel_and_lost_process_never_replayed(self):
        self.job.config = replace(self.cfg, executor_mode="local_process", workspace_root=str(self.root),
                                  executor_command=(sys.executable,))
        marker = self.root / "invocations"
        command = [sys.executable, "-u", "-c",
                   "import sys,time;open(sys.argv[1],'a').write('x');print('ready');time.sleep(30)", str(marker)]
        job_id = self.job.start_job(self.tid, command=command)["id"]
        wait_for(lambda: self.job.get_job(job_id)["output_lines"])
        initial = self.job.get_job(job_id)["heartbeat_ms"]
        with self.assertRaises(UserError):
            confirm_stopped(self.store, job_id, 1, str(uuid4()))
        wait_for(lambda: self.other.jobs.get_job(job_id)["heartbeat_ms"] > initial)
        self.assertTrue(self.other.jobs.cancel_job(job_id)["cancel_requested"])
        wait_for(lambda: self.other.jobs.get_job(job_id)["status"] == "cancelled")
        job_id = self.job.start_job(self.tid, command=command)["id"]
        wait_for(lambda: self.job.get_job(job_id)["output_lines"])
        expire(self.store, job_id)
        self.assertEqual(self.other.jobs.recover_interrupted(), 1)
        wait_for(lambda: not self.job.has_active_jobs())
        self.assertEqual(self.job.get_job(job_id)["status"], "needs_review")
        self.assertIsNone(self.job.get_job(job_id)["finished_at"])
        self.app.monitor.refresh()
        self.assertIn("job_review", self.app.monitor.active)
        self.assertEqual(marker.read_text(), "xx")
        self.assertEqual(self.other.jobs.recover_interrupted(), 0)
        with self.assertRaises(UserError):
            confirm_stopped(self.store, job_id, 1, str(uuid4()))
        confirm_stopped(self.store, job_id, 2, str(uuid4()))
        self.assertEqual(self.job.get_job(job_id)["status"], "interrupted")

    def test_retry_backoff_and_revoked_callback_do_not_reopen_execution(self):
        from super_agent.infrastructure.traffic import Overloaded
        job_id, lease = self.parked(simulated_steps=1)
        self.job.leases.output(lease, "done", 1)
        self.job.leases.finish(lease, "completed", 0)
        inbox = self.other.inbox
        insert = inbox.insert_job_result

        def refuse_after_insert(db, row):
            insert(db, row)
            raise Overloaded(503)

        with patch.object(inbox, "insert_job_result", side_effect=refuse_after_insert):
            self.assertTrue(self.job.leases.relay_one(inbox))
            self.assertFalse(self.job.leases.relay_one(inbox))
        with self.store.tx() as db:
            self.assertIsNone(db.execute("SELECT receipt_id FROM message_inbox WHERE external_id=?",
                                         ("job-done-" + job_id,)).fetchone())
            db.execute("UPDATE background_jobs SET callback_due_ms=0 WHERE id=?", (job_id,))
        self.other.engine.config = replace(self.cfg, allowed_actors=("different-user",),
                                           dashboard_actor="different-user")
        self.assertTrue(self.job.leases.relay_one(inbox))
        result = self.job.get_job(job_id)
        self.assertEqual(result["callback_state"], "needs_review")
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(result["callback_receipt_id"])


class SQLiteJobs(LeaseContract, unittest.TestCase):
    def test_legacy_schema_upgrade_keeps_unowned_job_and_admin_requires_confirmation(self):
        import sqlite3
        from super_agent import job_admin
        from super_agent.infrastructure.job_leases import migrate
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE background_jobs(id TEXT PRIMARY KEY,status TEXT)")
            db.execute("INSERT INTO background_jobs VALUES('historical','running')")
            migrate(db, "sqlite")
            migrate(db, "sqlite")
            record = db.execute("SELECT * FROM background_jobs").fetchone()
            self.assertEqual(record["status"], "running")
            self.assertEqual(record["generation"], 0)
            self.assertIsNone(record["lease_until_ms"])
        legacy_id = uuid4().hex
        self.store.upsert_background_job({"id": legacy_id, "thread_id": self.tid})
        args = ["--state-dir", str(self.app.state_dir), "--job-id", legacy_id, "--generation", "0",
                "--evidence-id", str(uuid4())]
        # Replacing os.environ in place can drop empty Git configuration entries
        # in Windows subprocesses. Isolate just the admin module's lookup.
        with (patch.object(job_admin, "os", SimpleNamespace(environ={})),
              patch("sys.stderr"), patch("sys.stdout")):
            with self.assertRaises(SystemExit):
                job_admin.main(args)
            self.assertTrue(self.job.get_job(legacy_id)["recovery_required"])
            job_admin.main(args + ["--confirm-stopped"])
        self.assertEqual(self.job.get_job(legacy_id)["status"], "interrupted")

    def open(self, name, cfg=None):
        if name == "other":
            # Distinct local role locks, same SQLite file.
            cfg = replace(self.cfg, runtime_role="control-plane")
        return super().open(name, cfg)


@unittest.skipUnless(os.environ.get("SUPER_AGENT_TEST_JOB_DSN"), "requires an empty PostgreSQL jobs *_test database")
class PostgresJobs(LeaseContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = os.environ["SUPER_AGENT_TEST_JOB_DSN"]
        with psycopg.connect(cls.dsn) as db:
            if not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM pg_tables WHERE schemaname='public' LIMIT 1").fetchone():
                raise RuntimeError("use an empty dedicated database")
        PostgresStore(cls.dsn).close()

    def test_stalled_session_loses_generation_even_before_disconnect(self):
        self.app.start()
        owner = self.store.coordinator
        with self.other.store.tx() as db:
            db.execute("UPDATE runtime_coordinator SET deadline=clock_timestamp()-interval '1 second'")
        self.other.start()
        self.assertGreater(self.other.store.coordinator.generation, owner.generation)
        self.assertFalse(owner.heartbeat(True))
        with self.assertRaises(DatabaseUnavailable):
            with self.store.tx() as db:
                db.execute("UPDATE threads SET title='late' WHERE id=?", (self.tid,))
        self.assertNotEqual(self.other.store.thread(self.tid)["thread"]["title"], "late")

    def test_lost_delivery_ack_is_not_sent_again_by_new_coordinator(self):
        self.app.start()
        oid = uuid4().hex
        with self.store.tx() as db:
            db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) "
                       "VALUES(?,'job',?,'{}','published',?)", (oid, self.tid, now()))
        delivery_id, _ = self.store.enqueue_outbound_delivery(
            outbox_id=oid, ticket_id=None, thread_id=self.tid, channel="probe", milestone="job",
            dedupe_key=oid, payload_json="{}", rendered_body="ok", status="pending")
        sent = []

        def deliver(item):
            sent.append(item["id"])
            # Simulate owner loss between remote acceptance and the local confirmation.
            self.store.coordinator.conn.close()
            self.other.start()
            return SimpleNamespace(delivered=True)

        channel = SimpleNamespace(name="probe", deliver=deliver)
        with self.assertRaises(DatabaseUnavailable):
            OutboxDispatcher(self.store, channels=[channel])._pump_channel_deliveries()
        self.assertEqual(OutboxDispatcher(self.other.store, channels=[channel])._pump_channel_deliveries(), 0)
        self.assertEqual(sent, [delivery_id])
        self.assertIn(delivery_id, [row["id"] for row in self.other.store.notifications(status="dead_letter")])

    def test_standby_promotes_and_resumes_after_real_host_kill(self):
        path = self.root / "settings.json"
        path.write_text(json.dumps({"monitor_interval_seconds": 1, "job_lease_seconds": 3,
                                    "step_delay": 0.12, "workers": 1}), encoding="utf-8")
        env = dict(os.environ, SUPER_AGENT_DATABASE_URL=self.dsn, PYTHONUTF8="1")

        def run(name, args):
            out = self.root / (name + ".log")
            with out.open("wb") as stream:
                host = subprocess.Popen([sys.executable, "-B", "-u", *args], cwd=ROOT, env=env,
                                        stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.addCleanup(stop, host)

            def log():
                self.assertIsNone(host.poll(), name + " exited")
                return out.read_text(encoding="utf-8", errors="replace")
            return host, log

        code = "import sys; sys.path.insert(0,'tests'); from test_job_leases import host_fixture; host_fixture()"
        first, logs = run("first", ["-c", code, str(self.root / "active"), self.tid])
        wait_for(lambda: "active" in logs(), 30)
        _, standby = run("next", ["-m", "super_agent", "--config", str(path), "--role", "coordinator",
                                  "--state-dir", str(self.root / "standby"), "--standby"])
        wait_for(lambda: "Waiting for PostgreSQL" in standby(), 30)
        (self.root / "active" / "start").touch()

        def progress():
            jobs = self.job.list_jobs(thread_id=self.tid)
            return jobs and jobs[0]["completed_steps"] and jobs[0]

        running = wait_for(progress)
        self.assertEqual(running["generation"], 1)
        self.assertNotIn("role=coordinator", standby())
        stop(first)
        wait_for(lambda: "role=coordinator" in standby())
        wait_for(lambda: self.job.get_job(running["id"])["status"] == "completed")
        wait_for(lambda: len(self.store.thread(self.tid)["events"]) == 2)
        result = self.job.get_job(running["id"])
        self.assertEqual(result["generation"], 2)
        self.assertEqual(result["output_lines"], [f"[job step {i}/10] background check completed"
                                                  for i in range(1, 11)])
        self.assertEqual(result["callback_state"], "queued")
        self.assertTrue(result["callback_receipt_id"])
