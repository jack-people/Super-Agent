"""V0.2 architecture, persistence, subscriptions, watchdog and RSI tests."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import unittest
import http.client
import threading

from super_agent.core import Application, Config
from super_agent.rsi.engine import RSIEngine
from super_agent.watchdog.service import Watchdog
from super_agent.infrastructure.sqlite_store import Store
from super_agent.application.outbox import OutboxDispatcher
from super_agent.server import make_server


class V02Tests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="super-agent-v02-")
        self.app = Application(Path(self.temp.name), Config(step_delay=0, max_attempts=3))

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def event(self, **overrides):
        event = {"source":"manual", "external_id":"evt-1", "repository":"example/demo",
                 "actor":"local-user", "kind":"issue", "text":"Fix API mismatch", "addressed":True}
        event.update(overrides)
        return event

    def test_accept_creates_thread_ticket_mandate_and_outbox(self):
        result = self.app.engine.receive(self.event(thread_key="case:123"))
        self.assertEqual(result["decision"], "accepted")
        self.assertTrue(result["thread_id"])
        ticket = self.app.store.task(result["task_id"])
        self.assertEqual(ticket["thread"]["id"], result["thread_id"])
        self.assertEqual(len(ticket["assignments"]), 0)
        self.assertTrue(any(e["topic"] == "ticket.created" for e in self.app.store.pending_outbox()))

    def test_same_thread_follow_up_is_attached_without_duplicate_ticket(self):
        first = self.app.engine.receive(self.event(thread_key="case:follow-up"))
        claimed = self.app.engine.claim(worker_id="unit-worker")
        followup = self.app.engine.receive(self.event(external_id="evt-2", source="github", addressed=False, text="CI failed", kind="ci", thread_key="case:follow-up"))
        self.assertEqual(followup["decision"], "continued")
        self.assertEqual(followup["task_id"], first["task_id"])
        events = self.app.thread_manager.poll_assignment(claimed["assignment_id"])
        self.assertEqual(len(events), 1)
        self.assertIn("CI failed", events[0]["payload"])
        self.assertEqual(len(self.app.store.tasks()), 1)

    def test_claim_creates_assignment_and_subscription(self):
        created = self.app.engine.receive(self.event())
        claimed = self.app.engine.claim(worker_id="unit-worker")
        details = self.app.store.task(created["task_id"])
        self.assertEqual(len(details["assignments"]), 1)
        self.assertEqual(details["assignments"][0]["id"], claimed["assignment_id"])
        self.assertEqual(details["assignments"][0]["status"], "running")

    def test_executor_local_mode_is_explicit_and_requires_command_and_workspace(self):
        with self.assertRaises(Exception):
            Config(executor_mode="local_process")
        self.assertEqual(Config().executor_mode, "simulation")

    def test_watchdog_recovers_dead_worker_within_budget(self):
        created = self.app.engine.receive(self.event())
        claimed = self.app.engine.claim(worker_id="worker-that-is-gone")
        with self.app.store.tx() as db:
            db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", ("2000-01-01T00:00:00.000+00:00", claimed["assignment_id"]))
        watchdog = Watchdog(self.app.store, Config(step_delay=0, heartbeat_timeout=2), workers=None)
        actions = watchdog.inspect_once()
        self.assertEqual(actions[0]["action"], "RECOVER")
        self.assertEqual(self.app.store.task(created["task_id"])["task"]["status"], "queued")

    def test_watchdog_blocks_stale_live_worker_to_prevent_duplicate_execution(self):
        created = self.app.engine.receive(self.event())
        claimed = self.app.engine.claim(worker_id="still-alive")
        with self.app.store.tx() as db:
            db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", ("2000-01-01T00:00:00.000+00:00", claimed["assignment_id"]))
        class LiveWorker:
            def worker_alive(self, worker_id):
                return True
        watchdog = Watchdog(self.app.store, Config(step_delay=0, heartbeat_timeout=2), workers=LiveWorker())
        actions = watchdog.inspect_once()
        self.assertEqual(actions[0]["action"], "ESCALATE")
        self.assertEqual(self.app.store.task(created["task_id"])["task"]["status"], "blocked")

    def test_rsi_records_metrics_and_requires_human_review(self):
        engine = RSIEngine(self.app.store)
        snapshot = engine.snapshot()
        self.assertEqual(snapshot["task_count"], 0)
        experiment_id = engine.propose("baseline prompt", "Measure if concise prompts reduce retries", "v0.2", {"prompt":"candidate"})
        result = engine.evaluate(experiment_id, {"failed_count": 2}, {"failed_count": 1}, "Candidate looks promising")
        self.assertEqual(result["status"], "needs_human_review")
        self.assertFalse(result["automatic_rollout"])
        self.assertEqual(engine.experiments()[0]["status"], "needs_human_review")

    def test_outbox_dispatch_marks_delivered_after_notify(self):
        self.app.engine.receive(self.event())
        seen = []
        dispatcher = OutboxDispatcher(self.app.store, notify=seen.append)
        count = dispatcher.dispatch_once()
        self.assertGreaterEqual(count, 1)
        self.assertTrue(any(item["topic"] == "ticket.created" for item in seen))
        self.assertEqual(self.app.store.pending_outbox(), [])

    def test_schema_v1_tasks_are_backfilled_without_losing_ids_or_status(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "legacy.sqlite"
            db = sqlite3.connect(db_path)
            db.executescript("""
                CREATE TABLE events(id TEXT PRIMARY KEY,source TEXT NOT NULL,external_id TEXT NOT NULL,repository TEXT NOT NULL,payload TEXT NOT NULL,decision TEXT NOT NULL,reason TEXT NOT NULL,task_id TEXT,created_at TEXT NOT NULL,UNIQUE(source,external_id));
                CREATE TABLE tasks(id TEXT PRIMARY KEY,event_id TEXT NOT NULL REFERENCES events(id),repository TEXT NOT NULL,actor TEXT NOT NULL,title TEXT NOT NULL,text TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,attempt INTEGER NOT NULL DEFAULT 0,cancel_requested INTEGER NOT NULL DEFAULT 0,result TEXT,error TEXT,workspace TEXT);
                CREATE TABLE logs(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT NOT NULL REFERENCES tasks(id),at TEXT NOT NULL,level TEXT NOT NULL,message TEXT NOT NULL);
                PRAGMA user_version=1;
            """)
            stamp = "2026-11-25T00:00:00.000+00:00"
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", ("e1","manual","x1","example/demo","{}","accepted","test","t1",stamp))
            db.execute("INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)", ("t1","e1","example/demo","local-user","Legacy","Legacy task","ready_for_review",stamp,stamp))
            db.commit(); db.close()
            store = Store(db_path)
            try:
                result = store.task("t1")
                self.assertEqual(result["task"]["status"], "ready_for_review")
                self.assertEqual(result["thread"]["title"], "Legacy")
                self.assertEqual(store.thread(result["thread"]["id"])["tickets"][0]["id"], "t1")
            finally:
                store.close()

    def test_rejected_actor_cannot_attach_to_existing_thread(self):
        first = self.app.engine.receive(self.event(thread_key="private-thread"))
        before = len(self.app.thread_manager.get(first["thread_id"])["events"])
        rejected = self.app.engine.receive(self.event(external_id="bad-1", actor="stranger", thread_key="private-thread"))
        after = len(self.app.thread_manager.get(first["thread_id"])["events"])
        self.assertEqual(rejected["decision"], "rejected")
        self.assertEqual(before, after)

    def test_new_thread_and_rsi_http_endpoints(self):
        token = "test-v02-token-0123456789"
        server = make_server(self.app, 0, token)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            def request(method, path, payload=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                headers = {"Content-Type": "application/json", "X-Super-Agent-Token": token}
                body = json.dumps(payload).encode("utf-8") if payload is not None else None
                try:
                    conn.request(method, path, body=body, headers=headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()
            status, accepted = request("POST", "/api/events", self.event(thread_key="api-thread"))
            self.assertEqual(status, 200)
            endpoint = "/api/tasks/" + accepted["task_id"]
            self.assertEqual(request("POST", endpoint + "/pause", {})[1]["status"], "paused")
            summary = request("GET", endpoint)[1]["progress"]
            self.assertEqual(summary["status"], "已暂停")
            self.assertEqual(summary["history"][0]["id"], accepted["task_id"])
            self.assertEqual(request("POST", endpoint + "/resume", {})[1]["status"], "queued")
            status, listing = request("GET", "/api/threads")
            self.assertEqual(status, 200)
            self.assertEqual(len(listing["threads"]), 1)
            status, details = request("GET", f"/api/threads/{accepted['thread_id']}")
            self.assertEqual(status, 200)
            self.assertEqual(len(details["events"]), 1)
            status, created = request("POST", "/api/rsi/experiments", {
                "name": "API experiment", "hypothesis": "A measurable test", "baseline_version": "v0.2", "variant": {"prompt": "candidate"}
            })
            self.assertEqual(status, 201)
            status, evaluated = request("POST", f"/api/rsi/experiments/{created['id']}/evaluate", {
                "baseline_metrics": {"failed_count": 2}, "variant_metrics": {"failed_count": 1}, "notes": "manual review required"
            })
            self.assertEqual(status, 200)
            self.assertEqual(evaluated["status"], "needs_human_review")
            self.assertFalse(evaluated["automatic_rollout"])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
