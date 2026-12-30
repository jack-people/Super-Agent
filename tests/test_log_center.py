"""Public diagnostics remain scoped, bounded and useful without interaction-body permissions."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import uuid

from super_agent.application import log_center
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure import capture, journal


class LogCenter(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = Application(self.root, Config(), channels=[])
        self.addCleanup(lambda: self.app.close())
        self.scope = journal.Scope(self.app.store, uuid.uuid4().hex, "manual", "example/demo", "local-user")

    def logs(self, **args):
        def tag(data):
            return hashlib.sha256(json.dumps(data).encode()).hexdigest()
        return log_center.read(self.app, {k: [v] for k, v in args.items()}, sign=tag)

    def test_route_survives_restart_without_chat_text(self):
        result = self.app.engine.receive(dict(source="manual", external_id="hidden-id", kind="issue",
                                              thread_key="web:hidden", actor="local-user", repository="example/demo",
                                              addressed=True, text="开发 hidden-content"))
        before = self.logs(category="route", task_id=result["task_id"])["items"]
        self.assertEqual(before[0]["matched_rule"], "rules")
        self.assertIn("gate", before[0]["candidates"])
        self.assertNotIn("hidden", str(before))
        self.assertNotIn("local-user", str(before))
        self.app.close()
        self.app = Application(self.root, Config(), channels=[])
        self.assertEqual(self.app.engine.router.traces.snapshot(), [])
        self.assertEqual(self.logs(category="route")["items"], before)

    def test_model_retries_paging_and_expired_diagnostics(self):
        @capture.transport
        def run(client):
            self.app.traffic.clock = lambda: 0
            with self.assertRaises(HTTPError), capture.send(None, {"private": "hidden-input"}):
                raise HTTPError("unused", 429, "hidden-error", {}, None)
            self.app.traffic.clock = lambda: self.app.engine.config.model_cooldown_seconds + 1
            with capture.send(None, {}) as response:
                response.usage = {"input_tokens": 4, "output_tokens": 7}
                return "hidden-result"
        with journal.bind(self.scope):
            capture.invoke("planner", run, None)
        first = self.logs(category="model", limit="1")
        latest = first["items"][0]
        self.assertEqual((latest["attempt"], latest["inputs"], latest["outputs"]), (2, 4, 7))
        second = self.logs(category="model", limit="1", cursor=first["next_cursor"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(second["items"][0]["code"], "HTTP 429")
        self.assertEqual(self.logs(problems="1")["items"], second["items"])
        self.assertNotIn("hidden", str(first) + str(second))
        with self.app.store.tx() as db:
            db.execute("UPDATE interaction_contents SET expires_at='2000'")
        expired = self.logs(problems="1")["items"][0]
        self.assertNotIn("code", expired)
        self.assertTrue(expired["advice"])
        with self.app.store.tx() as db:
            db.execute("UPDATE interaction_contents SET expires_at='2999'")
            db.execute("UPDATE interaction_bodies SET body=? WHERE content_ref IN "
                       "(SELECT output_ref FROM model_call_attempts WHERE status='failed')",
                       (json.dumps({"http_status": 402}),))
        self.assertNotIn("code", self.logs(problems="1")["items"][0])

    def test_tool_task_and_channel_filter(self):
        with journal.bind(self.scope):
            self.scope.task = uuid.uuid4().hex
            capture.Tool("read_file", {"path": "hidden-path"}).finish({"code": "PATH_NOT_ALLOWED"})
            journal.note("execution.failed", {"error": "hidden-error"})
            self.scope.channel = "other"
            journal.note("execution.blocked", {})
            self.scope.channel = "manual"
            self.scope.repository = "other"
            journal.note("execution.blocked", {})
        rows = self.logs(task_id=self.scope.task, problems="1")["items"]
        self.assertEqual([i["category"] for i in rows], ["task", "tool"])
        self.assertEqual(rows[1]["code"], "PATH_NOT_ALLOWED")
        self.assertEqual(self.logs(status="blocked")["items"], [rows[1]])
        self.assertNotIn("hidden", str(rows))
        with self.assertRaises(UserError):
            self.logs(limit="51")
        with self.assertRaises(UserError):
            self.logs(actor="local-user")

    def test_inline_tool_preview_is_bounded_and_never_exposes_arguments_or_unknown_names(self):
        with journal.bind(self.scope):
            self.scope.task = uuid.uuid4().hex
            capture.invoke("executor", lambda: {})
            for index in range(8):
                tool = capture.Tool("hidden-name" if not index else "read_file", {"path": "hidden-path"})
                tool.start()
                tool.finish({"ok": True})
            self.scope.channel = "other"
            capture.Tool("write_file", {}).finish({})
        row = self.logs(category="model")["items"][0]
        self.assertEqual(row["action_count"], 8)
        self.assertEqual(len(row["actions"]), 6)
        self.assertEqual(row["actions"][0]["tool"], "unknown")
        self.assertNotIn("hidden", str(row))

    def test_delivery_failure_shows_diagnosis_without_file_names_or_raw_errors(self):
        with journal.bind(self.scope):
            journal.note("execution.blocked", {"result": {"block_reason": "evaluator_review_failed",
                         "changed_files": ['?? "hidden-file.md"']}, "error": "hidden-output"})
        data = self.logs(category="task")
        self.assertIn("只有文档", data["items"][0]["reason"])
        self.assertEqual(data["items"][0]["code"], "evaluator_review_failed")
        self.assertNotIn("hidden", str(data))

    def test_ambiguous_identity_sees_only_system_events(self):
        with journal.bind(self.scope):
            journal.note("execution.failed", {})
        self.app.monitor._record_changes(["service.started"])
        config = Config(allowed_actors=("local-user", "another"))
        with patch.object(self.app.engine, "config", config):
            data = self.logs()
        self.assertFalse(data["identity_bound"])
        self.assertEqual([item["category"] for item in data["items"]], ["service"])

    def test_service_changes_live_and_historical_alerts(self):
        monitor = self.app.monitor
        with patch.object(monitor, "_loop"), self.assertLogs("super_agent.application.health"):
            monitor.start()
            for _ in range(2):
                monitor._publish({"private": "hidden"}, {"model_payment_required": "warning"})
            self.assertEqual(len(self.logs(category="alert")["items"]), 1)
            with patch.object(self.app.store, "tx", side_effect=DatabaseUnavailable()):
                offline = self.logs()
            self.assertTrue(offline["unavailable"])
            self.assertIn("余额", offline["active"][0]["advice"])
            self.assertNotIn("hidden", str(offline))
            monitor._publish({}, {})
            monitor.close()
            monitor.close()
        alerts = self.logs(category="alert")
        self.assertEqual(alerts["active"], [])
        self.assertCountEqual([a["status"] for a in alerts["items"]], ["resolved", "open"])
        self.assertCountEqual([a["status"] for a in self.logs(category="service")["items"]], ["started", "stopped"])
