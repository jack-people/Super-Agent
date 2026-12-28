"""A webhook report belongs to its originating dashboard draft, not to the chat."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.adapters.feishu import FeishuAppClient, normalize_message
from super_agent.application import feishu_reports, requirements
from super_agent.application.engine import Engine
from super_agent.application.outbox import OutboxDispatcher
from super_agent.application.projects import ProjectService
from super_agent.infrastructure.sqlite_store import Store
from super_agent.ports.channels import DeliveryReceipt
from tests.test_execution_book import StubPlanner, proposal, v2_config
from tests.test_feishu import message


class Webhook:
    name = "feishu"

    def __init__(self):
        self.cards = []

    def deliver(self, delivery):
        self.cards.append(json.loads(delivery["payload_json"])["feishu_card"])
        return DeliveryReceipt(delivered=True)


class ReportReplies(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = v2_config(allowed_actors=["local-user", "feishu:ou_owner", "feishu:ou_other"],
                             dashboard_actor="local-user", feishu_enabled=True, feishu_bot_open_id="ou_bot",
                             feishu_allowed_chats=["oc_team", "oc_else"], outbound_channels=["feishu"],
                             feishu_report_replies={"feishu:ou_owner": "oc_team"}, workspace_root=str(root))
        self.store = Store(root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.engine = Engine(self.store, self.cfg)
        self.planner = StubPlanner([])
        self.engine.router.planner = self.planner
        self.projects = ProjectService(self.store, self.cfg, root)
        self.webhook = Webhook()
        self.outbox = OutboxDispatcher(self.store, config=self.cfg, channels=[self.webhook])

    def draft(self, name, *, deliver=True):
        project = self.projects.create_managed_project(repository=self.cfg.repository, owner="local-user",
                                                       source="manual", display_name=name, request_id=name)
        event = dict(source="manual", external_id=name, actor="local-user", kind="issue", addressed=True,
                     repository=self.cfg.repository, project_id=project["id"], thread_key="web:" + name, text="开发导出")
        self.planner.responses.append(dict(proposal(), questions=["格式？", "范围？"]))
        result = self.engine.receive(event)
        if deliver:
            self.outbox.dispatch_once()
        report = self.store.thread(result["thread_id"])["events"][-1]["requirement_report"]
        return event, result["thread_id"], report["label"]

    def incoming(self, text="1、表格\n2、全量", mid="om_new", root=None):
        return dict(normalize_message(message(mid, root), self.cfg), text=text)

    def test_new_mention_revises_same_draft_and_only_web_owner_can_approve(self):
        web, thread, version = self.draft("Export")
        self.assertIn("Export", self.webhook.cards[0]["header"]["title"]["content"])
        self.assertIn(version, self.webhook.cards[0]["elements"][0]["content"])
        self.planner.responses.append(proposal())
        event = self.incoming()
        result = self.engine.receive(event)
        self.assertEqual(result["thread_id"], thread)
        self.assertEqual(result["project_id"], web["project_id"])
        self.assertIsNone(result["task_id"])
        self.assertTrue(self.engine.receive(event)["duplicate"])
        self.assertEqual(len(self.planner.calls), 2)
        model_input = json.loads(self.planner.calls[-1]["user"])
        self.assertEqual(model_input["project"], "")
        self.assertEqual(requirements.label(model_input["previous"]), version)
        self.assertIn(event["text"], model_input["request"])
        entry = self.store.thread(thread)["events"][-1]
        self.assertEqual(entry["source"], "feishu")
        self.assertEqual(entry["actor"], event["actor"])
        self.assertEqual(entry["report_owner"], web["actor"])
        label = entry["requirement_report"]["label"]
        self.assertTrue(label.startswith("V2-"))
        self.outbox.dispatch_once()
        self.assertIn("控制台", self.webhook.cards[-1]["elements"][0]["content"])
        self.assertNotIn("通过请回复", self.webhook.cards[-1]["elements"][0]["content"])
        approval = "确认需求 " + label
        denied = self.engine.receive(self.incoming(approval, "om_approval"))
        self.assertIsNone(denied["task_id"])
        approved = self.engine.receive(dict(web, kind="comment", external_id="web-approval", text=approval))
        self.assertEqual(approved["decision"], "accepted")
        self.assertEqual(approved["project_id"], web["project_id"])
        self.assertEqual(approved["thread_id"], thread)

    def test_two_projects_require_a_reference_and_older_card_wins_over_recency(self):
        web, first, version = self.draft("First")
        _, second, other = self.draft("Second")
        ambiguous = self.engine.receive(self.incoming())
        self.assertIn("多份", ambiguous["final_answer"])
        self.assertIsNone(ambiguous["thread_id"])
        self.assertEqual(len(self.planner.calls), 2)
        with patch.object(FeishuAppClient, "quoted_report", return_value=None):
            unknown = self.engine.receive(self.incoming("表格", "om_unknown", "om_card"))
            self.assertIn("无法核实", unknown["final_answer"])
        with patch.object(FeishuAppClient, "quoted_report", return_value=version):
            conflict = self.engine.receive(self.incoming("回复 " + other + " 表格", "om_bad", "om_card"))
            self.assertIn("不同", conflict["final_answer"])
            self.planner.responses.append(proposal())
            result = self.engine.receive(self.incoming("表格，全量", "om_yes", "om_card"))
        self.assertEqual(result["thread_id"], first)
        self.assertEqual(result["project_id"], web["project_id"])
        self.assertEqual(len(self.store.thread(second)["events"]), 1)
        expired = self.engine.receive(self.incoming("回复 " + version + " 文本", "om_old"))
        self.assertIn("已更新", expired["final_answer"])
        self.planner.responses.append(proposal())
        result = self.engine.receive(self.incoming("回复 " + other + " 文本", "om_second"))
        self.assertEqual(result["thread_id"], second)

    def test_scope_and_completed_delivery_required(self):
        web, _, version = self.draft("Pending", deliver=False)
        event = self.incoming("回复 " + version + " 表格")
        resolve = feishu_reports.resolve
        self.assertEqual(resolve(self.store, self.cfg, event), feishu_reports.STALE)
        self.outbox.dispatch_once()
        self.assertIsNone(resolve(self.store, replace(self.cfg, feishu_report_replies={}), event))
        self.assertIsNone(resolve(self.store, self.cfg, dict(event, actor="feishu:ou_other")))
        self.assertIsNone(resolve(self.store, self.cfg, dict(event, thread_key="feishu:oc_else:om_new")))
        self.assertIsNone(resolve(self.store, self.cfg, dict(event, text="开发一个独立工具")))
        self.assertIsNone(resolve(self.store, self.cfg, dict(event, addressed=False)))
        self.assertIsInstance(resolve(self.store, self.cfg, event), feishu_reports.Target)
        with self.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (web["project_id"],))
        self.assertEqual(resolve(self.store, self.cfg, event), feishu_reports.STALE)

    def test_late_result_cannot_overwrite_a_revised_report(self):
        _, thread, _ = self.draft("Changing")
        def archive(*args, **kw):
            with self.store.tx() as db:
                db.execute("UPDATE projects SET status='archived'")
            return json.dumps(proposal(), ensure_ascii=False)
        with patch.object(self.planner, "complete_text", side_effect=archive):
            stale = self.engine.receive(self.incoming())
        self.assertIn("已更新", stale["final_answer"])
        self.assertEqual(len(self.store.thread(thread)["events"]), 1)
        self.assertFalse(self.store.tasks())

    def test_native_feishu_topic_keeps_its_own_context(self):
        self.draft("Other")
        self.planner.responses.extend([dict(proposal(), questions=["如何筛选？"]), proposal()])
        root = self.engine.receive(self.incoming("另一个需求", "om_native"))
        with patch.object(FeishuAppClient, "quoted_report") as read:
            result = self.engine.receive(self.incoming("1、保留全部", "om_reply", "om_native"))
        read.assert_not_called()
        self.assertEqual(result["thread_id"], root["thread_id"])
        self.assertNotIn("project_id", result)

    def test_quote_must_be_same_chat_and_bot_card(self):
        client = FeishuAppClient()
        item = dict(chat_id="oc_team", message_id="om_card", msg_type="interactive",
                    sender={"sender_type":"app"}, body={"content":"需求分析报告 V1-0123456789"})
        with patch.object(client, "_access_token", return_value=""), patch("urllib.request.urlopen"), \
                patch("json.load", return_value={"code":0,"data":{"items":[item]}}):
            self.assertEqual(client.quoted_report("oc_team", "om_card"), "V1-0123456789")
            self.assertIsNone(client.quoted_report("oc_else", "om_card"))
            item["sender"]["sender_type"] = "user"
            self.assertIsNone(client.quoted_report("oc_team", "om_card"))
