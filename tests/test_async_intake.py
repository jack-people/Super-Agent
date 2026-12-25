"""Async dashboard intake: immediate receipts and background routing."""
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from super_agent.application.engine import Engine
from super_agent.infrastructure.sqlite_store import Store
from super_agent.application.evaluation import EventDecision
from super_agent.application.inbox import MessageInbox
from super_agent.core import Application, Config, UserError
from super_agent.server import make_server


def manual_event(**overrides):
    data = {
        "source": "manual", "external_id": "manual-async-1",
        "repository": "example/demo", "actor": "local-user",
        "kind": "issue", "text": "Fix export failure",
        "addressed": True, "thread_key": "web:async-thread",
    }
    data.update(overrides)
    return data


class BlockingEvaluator:
    def __init__(self):
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.fast_path = type("Gate", (), {"evaluate": staticmethod(lambda event, config: None)})()

    def evaluate(self, event, config, thread_context=None, project_memory=None):
        self.calls += 1
        self.started.set()
        if not self.release.wait(10):
            raise RuntimeError("evaluator release timed out")
        return EventDecision("accepted", "slow evaluator accepted")


class InboxUnitTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.evaluator = BlockingEvaluator()
        self.engine = Engine(self.store, Config(), evaluator=self.evaluator)

    def test_submit_returns_before_routing_and_duplicate_reuses_receipt(self):
        inbox = MessageInbox(self.engine)
        try:
            started = time.monotonic()
            receipt = inbox.submit(manual_event())
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(receipt["decision"], "received")
            self.assertEqual(receipt["status"], "processing")
            self.assertTrue(receipt["accepted"])
            self.assertTrue(receipt["receipt_id"])
            self.assertTrue(self.evaluator.started.wait(2))
            duplicate = inbox.submit(manual_event())
            self.assertEqual(duplicate["receipt_id"], receipt["receipt_id"])
            self.assertTrue(duplicate["duplicate"])
            with self.assertRaisesRegex(UserError, "different payload"):
                inbox.submit(manual_event(text="changed payload"))
            self.assertEqual(inbox.get(receipt["receipt_id"])["status"], "processing")
            self.evaluator.release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                done = inbox.get(receipt["receipt_id"])
                if done["status"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["decision"], "accepted")
            self.assertEqual(self.store.task(done["task_id"])["task"]["status"], "queued")
        finally:
            inbox.close()

    def test_invalid_event_is_rejected_synchronously(self):
        inbox = MessageInbox(self.engine)
        try:
            with self.assertRaises(UserError):
                inbox.submit(manual_event(kind="unsupported"))
        finally:
            inbox.close()


class AsyncHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="super-agent-async-")
        self.evaluator = BlockingEvaluator()
        self.app = Application(
            Path(self.temporary.name),
            Config(step_delay=0, max_attempts=3, local_dashboard_access=True),
            evaluator=self.evaluator,
        )
        self.server = make_server(self.app, port=0, token="test-local-token-0123456789")
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def tearDown(self):
        try:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
            self.app.close()
        finally:
            self.temporary.cleanup()

    def request(self, path, data=None, headers=None, method="POST"):
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        body = json.dumps(data).encode() if data is not None else (b"{}" if method == "POST" else None)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, json.loads(content)
        finally:
            connection.close()

    def test_async_post_acknowledges_immediately_and_receipt_reports_result(self):
        started = time.monotonic()
        status, receipt = self.request("/api/events", manual_event(), {"X-Super-Agent-Async": "1"})
        elapsed = time.monotonic() - started
        self.assertEqual(status, 202)
        self.assertLess(elapsed, 1.0, "POST must not wait for routing")
        self.assertEqual(receipt["decision"], "received")
        self.assertEqual(receipt["status"], "processing")
        self.assertTrue(receipt["accepted"])
        receipt_id = receipt["receipt_id"]
        self.assertTrue(self.evaluator.started.wait(2), "background worker did not start routing")

        status, pending = self.request("/api/receipts/" + receipt_id, method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(pending["status"], "processing")

        status, found = self.request("/api/receipts?source=manual&external_id=manual-async-1", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(found["receipt_id"], receipt_id)

        self.evaluator.release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status, done = self.request("/api/receipts/" + receipt_id, method="GET")
            if done["status"] == "completed":
                break
            time.sleep(0.02)
        self.assertEqual(status, 200)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["decision"], "accepted")
        self.assertTrue(done["task_id"])
        self.assertTrue(done["thread_id"])
        self.assertEqual(self.app.store.task(done["task_id"])["task"]["status"], "queued")

        status, duplicate = self.request("/api/events", manual_event(), {"X-Super-Agent-Async": "1"})
        self.assertEqual(status, 202)
        self.assertEqual(duplicate["receipt_id"], receipt_id)
        self.assertEqual(duplicate["status"], "completed")
        self.assertTrue(duplicate["duplicate"])

        status, missing = self.request("/api/receipts/no-such-receipt", method="GET")
        self.assertEqual(status, 404)
        self.assertIn("error", missing)

    def test_t29_receipt_http_scope_filters_cross_project_lookup(self):
        """Stage E: /api/receipts must not expose a receipt across projects."""
        self.evaluator.release.set()
        project = self.app.projects.create_managed_project(
            repository="example/demo", owner="local-user", source="manual", display_name="A", request_id="pa")
        scoped = manual_event(external_id="scoped-1", project_id=project["id"])
        status, receipt = self.request("/api/events", scoped, {"X-Super-Agent-Async": "1"})
        self.assertEqual(status, 202)
        receipt_id = receipt["receipt_id"]

        status, same = self.request(
            "/api/receipts/" + receipt_id + "?actor=local-user&project_id=" + project["id"], method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(same["project_id"], project["id"])

        status, cross = self.request(
            "/api/receipts/" + receipt_id + "?actor=local-user&project_id=pB", method="GET")
        self.assertEqual(status, 404)

        status, cross_actor = self.request(
            "/api/receipts/" + receipt_id + "?actor=someone-else&project_id=" + project["id"], method="GET")
        self.assertEqual(status, 404)

    def test_same_key_changed_payload_and_unauthorized_scope(self):
        self.evaluator.release.set()
        event = manual_event()
        headers = {"X-Super-Agent-Async": "1"}
        self.assertEqual(self.request("/api/events", manual_event(project_id="unknown"), headers)[0], 404)
        self.assertEqual(self.request("/api/events", manual_event(actor="other"), headers)[0], 404)
        self.assertIsNone(self.app.inbox.find("manual", event["external_id"]))
        code, result = self.request("/api/events", event)
        self.assertEqual(code, 200)
        for options in (headers, {}):
            code, error = self.request("/api/events", manual_event(text="different"), options)
            self.assertEqual(code, 409)
            self.assertNotIn("task_id", error)
        code, same = self.request("/api/events", event, headers)
        self.assertEqual(code, 202)
        self.assertTrue(same["duplicate"])
        self.assertEqual(same["task_id"], result["task_id"])
        self.assertEqual(self.evaluator.calls, 1)

    def test_sync_wait_on_async_owner_is_bounded(self):
        self.app.inbox.sync_wait = 0.1
        event = manual_event()
        _, accepted = self.request("/api/events", event, {"X-Super-Agent-Async": "1"})
        try:
            self.assertTrue(self.evaluator.started.wait(2))
            status, pending = self.request("/api/events", event)
            self.assertEqual(status, 202)
            self.assertEqual(pending["receipt_id"], accepted["receipt_id"])
            self.assertTrue(pending["duplicate"])
            self.assertEqual(self.evaluator.calls, 1)
        finally:
            self.evaluator.release.set()

    def test_transaction_failure_never_acknowledges(self):
        with patch("super_agent.infrastructure.inbox_store.insert", side_effect=RuntimeError("not public")):
            status, response = self.request("/api/events", manual_event(), {"X-Super-Agent-Async": "1"})
        self.assertEqual(status, 500)
        self.assertNotIn("not public", str(response))
        self.assertEqual(self.evaluator.calls, 0)

    def test_async_retry_of_synchronous_request_shares_decision(self):
        event = manual_event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.request, "/api/events", event)
            try:
                self.assertTrue(self.evaluator.started.wait(3))
                status, receipt = self.request("/api/events", event, {"X-Super-Agent-Async": "1"})
                self.assertEqual((status, receipt["duplicate"], receipt["status"]), (202, True, "processing"))
            finally:
                self.evaluator.release.set()
            status, result = pending.result(timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(self.app.inbox.get(receipt["receipt_id"])["task_id"], result["task_id"])
        self.assertEqual(self.evaluator.calls, 1)

    def test_sync_events_endpoint_remains_unchanged(self):
        self.evaluator.release.set()
        status, result = self.request("/api/events", manual_event(external_id="sync-1"))
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "accepted")
        self.assertFalse(result["duplicate"])


if __name__ == "__main__":
    unittest.main()
