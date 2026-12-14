"""Live routing metadata, API isolation and fault recovery."""
import json
import tempfile
import threading
import unittest
import uuid
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.server import make_server


def event(key, text):
    return dict(source="manual", external_id=key, kind="issue", thread_key="web:private",
                actor="local-user", repository="example/demo", addressed=True, text=text)


class RouteTraceIntegration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = Application(self.root, Config(), channels=[])
        self.addCleanup(lambda: self.app.close())

    def test_authenticated_snapshot_is_newest_first_and_redacted(self):
        receive = self.app.engine.receive
        first = event("private-id", "开发 private-feature")
        receive(first)
        receive(first)
        self.app.engine.claim()
        receive(event("second", "补充：支持导出"))
        receive(event("third", "当前开发进度"))
        receive(dict(first, actor="outsider", external_id="fourth"))
        token = uuid.uuid4().hex
        server = make_server(self.app, 0, token)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        for headers, status in [({}, 401), ({"X-Super-Agent-Token": token}, 200)]:
            conn = HTTPConnection(*server.server_address, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", "/api/route-traces", headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, status)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            raw = response.read().decode()
            for private in ("private", "导出", "local-user", "outsider", "example/demo", token):
                self.assertNotIn(private, raw)
            if status == 401:
                self.assertNotIn("traces", json.loads(raw))
        rows = json.loads(raw)["traces"]
        self.assertEqual([row["matched_rule"] for row in rows],
                         ["gate", "interaction", "subscription", "duplicate", "rules"])
        self.assertEqual(rows[0]["decision"], "rejected")
        self.assertEqual((rows[1]["proposed"], rows[1]["decision"]), ("progress", "answered"))
        self.assertEqual(rows[2]["subscription_count"], 1)
        self.assertEqual(rows[3]["event_key"], rows[4]["event_key"])

    def test_model_timeout_and_bad_reply_do_not_expose_provider_text(self):
        class Gateway:
            def evaluate_trigger(self, *args):
                if self.timeout:
                    raise TimeoutError("private-error")
                return {"decision": "private-invalid"}

        gateway = Gateway()
        self.app.engine.router.evaluator.model_gateway = gateway
        for timeout, expected in [(True, "rules_fallback"), (False, "invalid_response")]:
            gateway.timeout = timeout
            self.app.engine.receive(event(str(timeout), "开发 private-demo"))
            row = self.app.engine.router.traces.snapshot()[-1]
            self.assertEqual(row["fallback_reason"], expected)
            self.assertEqual(row["model_calls"], 1)
            self.assertNotIn("private", str(row))

    def test_storage_failure_then_lost_ack_and_restart_deliver_once(self):
        request = event("retry", "开发导出功能")
        router = self.app.engine.router
        with patch.object(self.app.store, "lock_event_key", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                router.receive(request)
        self.assertEqual(router.traces.snapshot(), [])
        with self.assertRaises(TimeoutError):
            router.receive(request, on_admitted=unreachable)
        self.assertEqual(len(router.traces), 1)
        self.app.close()
        self.app = Application(self.root, Config(), channels=[])
        result = self.app.engine.receive(request)
        self.assertTrue(result["duplicate"])
        self.assertEqual(self.app.engine.router.traces.snapshot()[0]["matched_rule"], "duplicate")
        self.assertEqual(self.app.engine.claim()["id"], result["task_id"])
        self.assertIsNone(self.app.engine.claim())


def unreachable(_result):
    raise TimeoutError("acknowledgement lost")
