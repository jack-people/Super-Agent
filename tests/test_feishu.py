import json
import http.client
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import threading
from unittest.mock import patch

from super_agent.adapters.feishu import FeishuAppChannel, FeishuAppClient, FeishuInbox, normalize_message
from super_agent.adapters.models import CallableModelGateway
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.server import make_server


def message(mid="om_first", root=None, actor="ou_owner", chat_type="group"):
    return {
        "header": {"event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": actor}},
            "message": {
                "message_id": mid, "root_id": root, "chat_id": "oc_team",
                "chat_type": chat_type, "message_type": "text",
                "content": json.dumps({"text": "@_user_1 fix CSV export"}),
                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}}],
            },
        },
    }


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            allowed_actors=["feishu:ou_owner"], feishu_allowed_chats=["oc_team"],
            feishu_bot_open_id="ou_bot", outbound_channels=["local_sink", "feishu_app"],
            feishu_enabled=True, step_delay=0,
        )

    def test_authorization_mentions_and_thread_continuity(self):
        event = normalize_message(message(), self.config)
        self.assertEqual(event["text"], "fix CSV export")
        self.assertEqual(event["thread_key"], "feishu:oc_team:om_first")
        followup = normalize_message(message("om_reply", "om_first"), self.config)
        self.assertEqual(followup["thread_key"], event["thread_key"])
        self.assertEqual(followup["kind"], "comment")
        self.assertIsNone(normalize_message(message(actor="ou_outsider"), self.config))
        for field, value in (("mentions", []), ("chat_id", "oc_outsider"), ("message_type", "image")):
            data = message()
            data["event"]["message"][field] = value
            self.assertIsNone(normalize_message(data, self.config))
        data = message()
        data["event"]["sender"]["sender_type"] = "app"
        self.assertIsNone(normalize_message(data, self.config))
        data = message()
        data["event"]["message"]["mentions"][0]["id"]["open_id"] = "ou_other"
        self.assertIsNone(normalize_message(data, self.config))
        direct = message(chat_type="p2p")
        direct["event"]["message"]["mentions"] = []
        self.assertIsNotNone(normalize_message(direct, self.config))

    def test_compact_card_does_not_expose_operational_details(self):
        from super_agent.application.reporting import ReportFormatter, RestrainedReportingPolicy
        for state in ("failed", "paused", "blocked", "ready_for_review", "inspection_completed"):
            event = {"topic": "ticket.status_changed", "id": "evt"}
            payload = {"status": state, "ticket_id": "private-id", "thread_key": "private-thread",
                       "title": "棋盘开发", "branch": "internal-branch", "error": "connection failed /private",
                       "changed_files": ["private-file"], "summary": "private summary"}
            decision = RestrainedReportingPolicy().evaluate(event, payload)
            self.assertTrue(decision.should_notify)
            envelope, _ = ReportFormatter.format_notification(decision, event, payload)
            content = envelope["feishu_card"]["elements"][0]["content"]
            self.assertNotIn("private", content)
            self.assertNotIn("internal-branch", content)
            self.assertTrue(content)

    def test_durable_inbox_replay_and_duplicate(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.sqlite"
            inbox = FeishuInbox(path)
            event = normalize_message(message(), self.config)
            inbox.put(event)
            inbox.put(event)
            self.assertEqual(inbox.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 1)
            inbox.close()
            inbox = FeishuInbox(path)
            with patch("super_agent.adapters.feishu.time.time", return_value=0):
                self.assertFalse(inbox.dispatch_once(lambda _: (_ for _ in ()).throw(ConnectionError())))
            received = []
            receipts = []

            def route(event):
                self.assertTrue(inbox.dispatch_once(receipts.append, receipt=True))
                received.append(event)

            self.assertTrue(inbox.dispatch_once(route))
            self.assertFalse(inbox.dispatch_once(route))
            self.assertFalse(inbox.dispatch_once(receipts.append, receipt=True))
            self.assertEqual(received, [event])
            self.assertEqual(receipts, [event])
            inbox.close()

    def test_clarification_followup_and_outbox_reply_to_origin(self):
        replies = []

        class Client:
            def reply(self, message_id, card, dedupe):
                replies.append((message_id, card, dedupe))
                return {"data": {"message_id": "om_result"}}

        def evaluate(_prompt, slow_input):
            if slow_input.event["kind"] == "issue":
                return {"decision": "clarify", "reason": "missing scope", "clarification_prompt": "Which CSV?"}
            return {"decision": "accepted", "reason": "scope complete"}

        with TemporaryDirectory() as tmp:
            channel = FeishuAppChannel(Client())
            app = Application(Path(tmp), self.config, model_gateway=CallableModelGateway(evaluate), channels=[channel])
            try:
                first_event = normalize_message(message(), self.config)
                first = app.engine.receive(first_event)
                app.outbox.dispatch_once()
                self.assertEqual(first["decision"], "clarify")
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0][0], "om_first")
                self.assertIn("Which CSV?", json.dumps(replies[0][1]))
                duplicate = app.engine.receive(first_event)
                app.outbox.dispatch_once()
                self.assertTrue(duplicate["duplicate"])
                self.assertEqual(len(replies), 1)
                followup = normalize_message(message("om_reply", "om_first"), self.config)
                accepted = app.engine.receive(followup)
                self.assertEqual(accepted["thread_id"], first["thread_id"])
                claimed = app.engine.claim()
                app.engine.finish_managed(claimed["id"], "ready_for_review", result=json.dumps({"summary": "CSV fixed"}))
                app.outbox.dispatch_once()
                self.assertEqual(len(replies), 2)
                self.assertEqual(replies[1][0], "om_first")
                self.assertEqual(len(app.store.tasks()), 1)
            finally:
                app.close()

    def test_app_channel_skips_other_origins(self):
        channel = FeishuAppChannel()
        self.assertTrue(channel.deliver({"payload_json": '{"thread_key":"web:other"}'}).delivered)

    def test_missing_authorization_fails_config(self):
        with self.assertRaises(ValueError):
            Config(feishu_enabled=True)

    def test_webhook_reports_can_accompany_application_intake(self):
        config = Config(
            feishu_enabled=True, allowed_actors=["feishu:ou_owner"],
            feishu_allowed_chats=["oc_team"], outbound_channels=["local_sink", "feishu"],
        )
        self.assertTrue(config.feishu_enabled)
        with self.assertRaises(ValueError):
            Config(
                feishu_enabled=True, allowed_actors=["feishu:ou_owner"],
                feishu_allowed_chats=["oc_team"], outbound_channels=["local_sink"],
            )

    def test_reply_uses_cached_token_and_stable_uuid(self):
        client = FeishuAppClient()
        client.app_id = "cli_test"
        client.secret = "test-secret"
        responses = [
            {"tenant_access_token": "test-token", "expire": 7200},
            {"data": {"message_id": "om_sent"}},
            {"data": {"message_id": "om_sent"}},
        ]
        with patch.object(client, "_post", side_effect=responses) as post:
            client.reply("om_first", {"header": {}}, "stable-dedupe")
            client.reply("om_first", {"header": {}}, "stable-dedupe")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args_list[1].args[1]["uuid"], post.call_args_list[2].args[1]["uuid"])
        self.assertEqual(post.call_args_list[1].args[0], "im/v1/messages/om_first/reply")

    def test_http_intake_auth_scope_and_idempotent_delivery(self):
        with TemporaryDirectory() as tmp:
            app = Application(Path(tmp), self.config)
            token = "feishu-http-test-token-123"
            server = make_server(app, 0, token)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(path, event, authenticated=True):
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                headers = {"Content-Type": "application/json"}
                if authenticated:
                    headers["X-Super-Agent-Token"] = token
                try:
                    connection.request("POST", path, json.dumps(event), headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                event = normalize_message(message(), self.config)
                self.assertEqual(post("/api/feishu/events", event, False)[0], 401)
                self.assertEqual(post("/api/events", event)[0], 400)
                self.assertEqual(post("/api/feishu/events", dict(event, source="manual"))[0], 400)
                self.assertEqual(post("/api/feishu/events", dict(event, thread_key="feishu:oc_other:om_first"))[0], 400)
                denied = post("/api/feishu/events", dict(event, actor="feishu:ou_outsider", external_id="om_denied"))
                self.assertEqual(denied[1]["decision"], "rejected")
                status, result = post("/api/feishu/events", event)
                self.assertEqual(status, 200)
                self.assertEqual(result["decision"], "accepted")
                self.assertTrue(post("/api/feishu/events", event)[1]["duplicate"])
                self.assertEqual(len(app.store.tasks()), 1)
                app.engine.config = replace(self.config, feishu_enabled=False)
                self.assertEqual(post("/api/feishu/events", event)[0], 404)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
                app.close()
