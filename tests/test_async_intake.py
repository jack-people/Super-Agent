"""Async dashboard intake: immediate receipts and background routing."""
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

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
        self.started = threading.Event()
        self.release = threading.Event()
        self.fast_path = type("Gate", (), {"evaluate": staticmethod(lambda event, config: None)})()

    def evaluate(self, event, config, thread_context=None, project_memory=None):
        self.started.set()
        if not self.release.wait(10):
            raise RuntimeError("evaluator release timed out")
        return EventDecision("accepted", "slow evaluator accepted")


class FakeEngine:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def receive(self, event):
        self.started.set()
        if not self.release.wait(5):
            raise RuntimeError("release timed out")
        return {"duplicate": False, "decision": "accepted", "reason": "ok",
                "task_id": "task-1", "thread_id": "thread-1"}

    def receipt(self, source, external_id):
        return None


class InboxUnitTests(unittest.TestCase):
    def test_submit_returns_before_routing_and_duplicate_reuses_receipt(self):
        engine = FakeEngine()
        inbox = MessageInbox(engine)
        try:
            started = time.monotonic()
            receipt = inbox.submit(manual_event())
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(receipt["decision"], "received")
            self.assertEqual(receipt["status"], "processing")
            self.assertTrue(receipt["accepted"])
            self.assertTrue(receipt["receipt_id"])
            self.assertTrue(engine.started.wait(2))
            duplicate = inbox.submit(manual_event())
            self.assertEqual(duplicate["receipt_id"], receipt["receipt_id"])
            self.assertTrue(duplicate["duplicate"])
            with self.assertRaisesRegex(UserError, "different payload"):
                inbox.submit(manual_event(text="changed payload"))
            self.assertEqual(inbox.get(receipt["receipt_id"])["status"], "processing")
            engine.release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                done = inbox.get(receipt["receipt_id"])
                if done["status"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["decision"], "accepted")
            self.assertEqual(done["task_id"], "task-1")
        finally:
            inbox.close()

    def test_invalid_event_is_rejected_synchronously(self):
        inbox = MessageInbox(FakeEngine())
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
        scoped = manual_event(external_id="scoped-1", project_id="pA")
        status, receipt = self.request("/api/events", scoped, {"X-Super-Agent-Async": "1"})
        self.assertEqual(status, 202)
        receipt_id = receipt["receipt_id"]

        status, same = self.request(
            "/api/receipts/" + receipt_id + "?actor=local-user&project_id=pA", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(same["project_id"], "pA")

        status, cross = self.request(
            "/api/receipts/" + receipt_id + "?actor=local-user&project_id=pB", method="GET")
        self.assertEqual(status, 404)

        status, cross_actor = self.request(
            "/api/receipts/" + receipt_id + "?actor=someone-else&project_id=pA", method="GET")
        self.assertEqual(status, 404)

    def test_sync_events_endpoint_remains_unchanged(self):
        self.evaluator.release.set()
        status, result = self.request("/api/events", manual_event(external_id="sync-1"))
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "accepted")
        self.assertFalse(result["duplicate"])


if __name__ == "__main__":
    unittest.main()
