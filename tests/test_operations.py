"""Fault and overload checks with isolated state and no external model or alarm calls."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from super_agent.core import Application, Config, UserError
from super_agent.infrastructure import capture, journal
from super_agent.infrastructure.dependency_probe import DependencyStatus, DOCKER, MODEL_SERVICE
from super_agent.infrastructure.traffic import Overloaded, Request, Traffic, bind_project
from tests import test_fastapi as web


class Operations(unittest.TestCase):
    setUp = web.WebTests.setUp
    request = web.WebTests.request
    launch = web.WebTests.launch

    def runtime(self, **kwargs):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = Application(Path(temp.name), Config(**kwargs))
        self.addCleanup(app.close)
        return app

    def codes(self, app):
        return {a["code"] for a in app.monitor.alerts()["active"]}

    def test_no_io_probes_alert_privacy_recovery_both_adapters(self):
        for backend in ("legacy", "fastapi"):
            server, app = self.launch(backend, local=True)

            def get(path, expected=200, auth=False):
                status, body, headers = self.request(server, path, headers=self.auth if auth else {})
                self.assertEqual(status, expected, (backend, path))
                self.assertNotIn(self.secret, str(body))
                if expected == 503:
                    self.assertEqual(headers.get("Retry-After"), "1")
                return body

            get("/health/ready", 503)
            for path in ("/api/metrics", "/api/alerts", "/api/metrics?scope=runtime", "/api/metrics/history"):
                get(path, 401)
            app.monitor.refresh()
            self.assertEqual(get("/health/ready"), {"ready": True})
            with patch.object(app.store, "tx", side_effect=OSError(self.secret)) as acquire:
                with self.assertLogs("super_agent.application.health") as logs:
                    app.monitor.refresh()
                    app.monitor.refresh()
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn(self.secret, str(logs.output))
                acquire.reset_mock()
                self.assertEqual(get("/health/live"), {"live": True})
                get("/health/ready", 503)
                get("/api/metrics?scope=runtime", auth=True)
                self.assertEqual(get("/api/alerts", auth=True)["active"][0]["code"], "database_unavailable")
                acquire.assert_not_called()
            app.monitor.refresh()
            get("/health/ready")
            self.assertEqual(get("/api/alerts", auth=True)["history"][-1]["state"], "resolved")
            app.monitor.updated -= 1000
            get("/health/ready", 503)

    def test_backlog_replay_after_rejection_and_drain(self):
        headers = {**self.auth, "X-Super-Agent-Async": "1"}
        for backend in ("legacy", "fastapi"):
            server, app = self.launch(backend)
            config = replace(app.engine.config, inbox_max_pending=1)
            with patch.object(app.engine, "config", config), patch.object(app.inbox, "wake"):
                def send(event):
                    return self.request(server, "/api/events", event, headers)
                event = dict(web.EVENT, external_id="more", thread_key="web:more")
                first = send(web.EVENT)[1]["receipt_id"]
                status, _, reply = send(event)
                self.assertEqual(status, 503)
                self.assertEqual(reply.get("Retry-After"), "1")
                self.assertEqual(first, send(web.EVENT)[1]["receipt_id"])
                self.assertEqual(200, self.request(server, "/api/receipts/" + first, headers=headers)[0])
                self.assertEqual(app.traffic.snapshot()["events"]["duplicate_hits"], 1)
                self.assertTrue(app.inbox.run_once())
                result = app.inbox.get(first)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(send(event)[0], 503)  # The accepted task is still queued.
                path = "/api/tasks/" + result["task_id"] + "/cancel"
                self.assertEqual(self.request(server, path, {}, headers)[0], 200)
                self.assertEqual(send(event)[0], 202)
                app.monitor.refresh()
                self.assertIn("queue_rejections", self.codes(app))
                self.assertNotIn("journal_incomplete", self.codes(app))

    def test_stream_capacity_and_release(self):
        server, app = self.launch()
        app.traffic.config = replace(app.engine.config, http_streams_per_client=1)
        task = app.engine.receive(web.EVENT)["task_id"]
        url = "/api/tasks/" + task + "/stream"
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", url, headers=self.auth)
            response = conn.getresponse()
            self.assertEqual(response.readline().strip(), b"event: snapshot")
            self.assertEqual(app.monitor.snapshot()["sse_connections"], 1)
            status, _, headers = self.request(server, url + "?max_events=0", headers=self.auth)
            self.assertEqual((status, headers.get("Retry-After")), (429, "1"))
            self.assertEqual(self.request(server, "/api/tasks", headers=self.auth)[0], 200)
            response.close()
        finally:
            conn.close()
        until = monotonic() + 4
        while app.monitor.snapshot()["sse_connections"] and monotonic() < until:
            sleep(0.02)
        self.assertEqual(app.monitor.snapshot()["sse_connections"], 0)
        self.assertEqual(self.request(server, url + "?max_events=0", headers=self.auth)[0], 200)

    def test_storage_schema_and_dependency_by_role(self):
        app = self.runtime()
        worker = self.runtime(runtime_role="worker")
        offline = [DependencyStatus(name, True, False, self.secret, 1) for name in (DOCKER, MODEL_SERVICE)]
        for instance in (app, worker):
            with patch.object(instance.dependency_probe, "statuses", return_value=offline):
                instance.monitor.refresh()
                self.assertEqual(instance.monitor.ready(), instance is app)
                self.assertIn("model_service_unavailable", self.codes(instance))
                self.assertFalse(instance.traffic.executor_available)
                self.assertNotIn(self.secret, str(instance.monitor.snapshot()))
        receipt = app.inbox.accept(web.EVENT)
        with patch("super_agent.application.health.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            app.monitor.refresh()
            self.assertFalse(app.monitor.ready())
            self.assertIn("storage_low", self.codes(app))
            self.assertTrue(app.inbox.accept(web.EVENT)["duplicate"])
            with self.assertRaises(Overloaded):
                app.inbox.accept(dict(web.EVENT, external_id="another"))
        with app.store.tx() as db:
            db.execute("PRAGMA user_version=10")
        app.monitor.refresh()
        self.assertIn("schema_mismatch", self.codes(app))
        with app.store.tx() as db:
            db.execute("PRAGMA user_version=11")
        app.monitor.refresh()
        self.assertTrue(app.monitor.ready())
        self.assertTrue(app.traffic.executor_available)
        self.assertEqual(receipt["receipt_id"], app.inbox.get(receipt["receipt_id"])["receipt_id"])

    def test_physical_sends_payment_pause_and_half_open(self):
        app = self.runtime()
        tick = [0]
        traffic = app.traffic
        traffic.clock = lambda: tick[0]
        provider = Mock(side_effect=[HTTPError("unused", 402, self.secret, {}, None),
                                     {"usage": {"prompt_tokens": 17, "completion_tokens": 4}}])
        with journal.bind(journal.Scope(app.store, self.secret, "manual")):
            with self.assertRaises(HTTPError):
                capture.invoke("memory", provider)
            with self.assertRaises(Overloaded):
                capture.invoke("memory", provider)
            self.assertEqual(provider.call_count, 1)
            app.monitor.refresh()
            self.assertTrue(app.monitor.ready())
            self.assertIn("model_payment_required", self.codes(app))
            self.assertIn("model_paused", self.codes(app))
            capture.invoke("summary", lambda: {})
            tick[0] += 61
            permit = traffic.before_model("memory")
            with self.assertRaises(Overloaded):
                traffic.before_model("memory")
            traffic.cancel_trial(permit)
            capture.invoke("memory", provider)
        app.monitor.refresh()
        self.assertNotIn("model_paused", self.codes(app))
        stats = app.monitor.snapshot()
        self.assertNotIn(self.secret, str(stats))
        self.assertEqual(stats["memory_cost"]["manual"], {
            "attempts": 2, "unknown_usage": 1, "input_tokens": 17, "output_tokens": 4})
        self.assertEqual(stats["sample"]["journal"]["missing_attempts"], 0)
        with app.store.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM model_call_attempts").fetchone()[0], 3)

    def test_alerts_missing_bodies_stale_heartbeat_and_transition(self):
        app = self.runtime()
        with app.store.tx() as db:
            scope = journal.Scope(app.store, self.secret, "manual")
            with patch.object(journal, "_encode", side_effect=OSError(self.secret)):
                scope.event(db, "attempt.started", "unmatched", {"opaque": self.secret})
            old = journal.stamp(-300)
            db.execute("INSERT INTO worker_nodes VALUES(?, 'all', 1, 'alive', ?, ?)", (self.secret, old, old))
        app.traffic.count("worker_lease_failures")
        app.monitor.refresh()
        self.assertTrue({"journal_incomplete", "heartbeat_late", "worker_lease_failures"} <= self.codes(app))
        sample = app.monitor.snapshot()["sample"]["journal"]
        self.assertEqual((sample["missing_attempts"], sample["missing_bodies"]), (1, 1))
        self.assertNotIn(self.secret, str(app.monitor.snapshot()))

    def test_operation_limits_percentiles_and_replenishment(self):
        for options in ({"http_read_per_minute": True}, {"monitor_error_percent": 101}, {"inbox_max_pending": 0}):
            with self.assertRaises(UserError):
                Config(**options)
        tick = [0.0]
        traffic = Traffic(Config(http_max_per_project=1, http_submit_per_minute=2), clock=lambda: tick[0])
        first = Request(traffic, "POST", "/api/events", "internal")
        first.admit("one")
        bind_project(self.secret)
        try:
            for method, path in (("POST", "/api/events"), ("GET", "/api/tasks"), ("POST", "/api/tasks/t/cancel")):
                other = Request(traffic, method, path, "internal")
                try:
                    other.admit("two")
                    if path == "/api/events":
                        with self.assertRaises(Overloaded):
                            bind_project(self.secret)
                    else:
                        bind_project(self.secret)
                    other.status = 200
                finally:
                    other.close()
            tick[0] += 1
        finally:
            first.close()
        stats = traffic.snapshot()["http"]["internal.submit"]
        self.assertEqual(stats["latency_ms"], {"p50": 0, "p95": 1000, "p99": 1000})
        self.assertEqual(stats["error_percent"], 50)
        self.assertEqual(traffic.snapshot()["events"]["concurrency_rejections_project"], 1)
        for i in range(3):
            request = Request(traffic, "POST", "/api/events", "internal")
            try:
                if i == 1:
                    with self.assertRaises(Overloaded) as caught:
                        request.admit("one")
                    self.assertEqual(caught.exception.retry_after, 29)
                    self.assertEqual(traffic.snapshot()["events"]["rate_rejections_client"], 1)
                    self.assertNotIn(self.secret, str(traffic.snapshot()["events"]))
                    tick[0] += 61
                else:
                    request.admit("one")
            finally:
                request.close()
        self.assertFalse(traffic.active)

    def test_error_burst_and_delayed_queue_expire(self):
        app = self.runtime()
        tick = [0]
        app.traffic.clock = lambda: tick[0]
        for _ in range(10):
            span = Request(app.traffic, "GET", "/api/tasks", "internal")
            span.admit("client")
            tick[0] += 4
            span.close()
        app.inbox.accept(web.EVENT)
        with app.store.tx() as db:
            db.execute("UPDATE message_inbox SET created_at=?", (journal.stamp(-300),))
        app.monitor.refresh()
        self.assertTrue({"http_errors", "http_slow", "backlog"} <= self.codes(app))
        tick[0] += 61
        self.assertTrue(app.inbox.run_once())
        app.monitor.refresh()
        self.assertFalse({"http_errors", "http_slow", "backlog"} & self.codes(app))

    def test_shadow_cost_isolated_from_publish_and_repeated_ticks(self):
        from super_agent.runtime.context.config import ContextSettings
        from super_agent.runtime.context.memory import ContextMemory
        from super_agent.runtime.memory_worker import MemoryExtractionWorker

        app = self.runtime(context_management_enabled=True)
        context = app.context_store
        memory = ContextMemory(context, ContextSettings(enabled=True))
        for kind in ("user_context", "memory_injected"):
            info = memory.save("unit", info_type=kind, content=self.secret)
            context.append_memory_event("unit", kind, info_id=info["id"], kind=kind)

        def decide(packet):
            capture.invoke("memory", lambda: {"usage": {"input_tokens": 7, "output_tokens": 2}})
            return []

        worker = MemoryExtractionWorker(app.memory, worker_id="sample", decide=decide, dry_run=True)
        worker.process_task("unit")
        worker.process_task("unit")
        stats = app.traffic.snapshot()
        self.assertEqual(stats["memory_cost"], {"shadow": {"attempts": 1, "input_tokens": 7, "output_tokens": 2}})
        self.assertEqual(stats["events"]["memory_shadow_evidence"], 1)
        self.assertEqual(stats["events"]["memory_shadow_ineligible_information_type"], 1)
        self.assertNotIn(self.secret, str(stats))

    def test_monitor_lifecycle(self):
        app = self.runtime(monitor_interval_seconds=1)
        app.start()
        until = monotonic() + 5
        while not app.monitor.ready() and monotonic() < until:
            sleep(0.02)
        self.assertTrue(app.monitor.ready(), app.monitor.alerts())
        app.monitor.close()
        self.assertFalse(app.monitor.ready())
        self.assertFalse(app.monitor.thread.is_alive())

    @unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_OPERATIONS_DSN"), "requires a dedicated empty *_test database")
    def test_postgres_atomic_last_slot_and_ledger_freeze(self):
        import psycopg
        from super_agent.infrastructure.postgres_budget import policy
        from super_agent.infrastructure.postgres_store import PostgresStore

        dsn = os.environ["SUPER_AGENT_TEST_OPERATIONS_DSN"]
        with psycopg.connect(dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                self.fail("refusing non-test or non-empty database")
        key = str(uuid4())
        cfg = Config(postgres_budget_ledger_id=key, inbox_max_pending=1)
        store = PostgresStore(dsn)
        try:
            with store.tx() as db:
                db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                           (key, policy(cfg, cfg.executor_task_tokens)))
        finally:
            store.close()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        apps = [Application(Path(temp.name) / name, cfg, database_url=dsn) for name in ("a", "b")]
        for app in apps:
            self.addCleanup(app.close)
        barrier = Barrier(2)

        def submit(index):
            barrier.wait(5)
            try:
                return apps[index].inbox.accept(dict(web.EVENT, thread_key=f"web:t{index}", external_id=f"k{index}"))
            except Overloaded as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, [0, 1]))
        self.assertEqual(results.count(503), 1)
        receipt = next(r for r in results if isinstance(r, dict))
        app = apps[0]
        app.monitor.refresh()
        self.assertIn("backlog", self.codes(app))
        self.assertTrue(app.monitor.ready(), app.monitor.alerts())
        with app.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET state='frozen'")
        app.monitor.refresh()
        self.assertIn("ledger_unavailable", self.codes(app))
        self.assertFalse(app.monitor.ready())
        self.assertTrue(app.inbox.get(receipt["receipt_id"])["accepted"])
        provider = Mock(return_value={"usage": {"prompt_tokens": 5, "completion_tokens": 3}})
        with journal.bind(journal.Scope(app.store, uuid4().hex, "manual")):
            with self.assertRaises(Overloaded):
                capture.invoke("router", provider)
            provider.assert_not_called()
            with app.store.tx() as db:
                db.execute("UPDATE budget_ledgers SET state='active'")
            app.monitor.refresh()
            self.assertTrue(app.monitor.ready(), app.monitor.alerts())
            capture.invoke("router", provider)
        provider.assert_called_once()
        app.monitor.refresh()
        self.assertEqual(app.monitor.sample["journal"]["missing_attempts"], 0)
        self.assertEqual(app.monitor.sample["budget"]["pending"], 0)
        self.assertEqual(app.store.database_metrics()["active"], 0)
