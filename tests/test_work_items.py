import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.adapters.models import CallableModelGateway
from super_agent.application.engine import Engine
from super_agent.application.evaluation import EvaluationPipeline
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store


class WorkItemTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "routing.sqlite"
        self.config = Config(allowed_actors=["feishu:ou_owner", "feishu:ou_other", "alice"],
                             github_identities={"feishu:ou_owner": "alice"})
        self.seq = 0
        self.open_store()

    def open_store(self, gateway=None):
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.engine = Engine(self.store, self.config, evaluator=EvaluationPipeline(model_gateway=gateway))

    def send(self, text, thread="a", **changes):
        self.seq += 1
        event = dict(source="feishu", actor="feishu:ou_owner", repository="example/demo",
                     text=text, external_id=str(self.seq), addressed=True, kind="issue",
                     thread_key="feishu:oc_team:" + thread)
        return self.engine.receive(dict(event, **changes))

    def finish(self, status="blocked"):
        task = self.engine.claim()
        self.engine.finish_managed(task["id"], status, result=json.dumps({"snapshot_id": "sample"}))

    def test_questions_never_reach_subscription(self):
        first = self.send("开发象棋游戏")
        claimed = self.engine.claim()
        for text in ("帮我看看象棋做到哪了", "另外，象棋进度怎么样了", "给我看看象棋进度",
                     "检查一下象棋进度", "象棋现在能玩了吗", "上次那个游戏做到哪了"):
            result = self.send(text)
            self.assertIn(first["task_id"], result["final_answer"], text)
            self.assertIsNone(result["task_id"])
        self.assertEqual(self.store.poll_assignment_events(claimed["assignment_id"]), [])
        self.assertEqual(self.send("开发进度条怎么实现？")["decision"], "clarify")

    def test_ambiguity_merge_alias_and_scope(self):
        a = self.send("开发象棋游戏")
        self.finish()
        b = self.send("开发象棋教程", "b")
        self.finish()
        self.assertIn("多个", self.send("象棋进度", "c")["final_answer"])
        self.assertEqual(self.send("继续象棋", "c")["decision"], "clarify")
        merge = f"确认合并任务 {b['task_id']} 到 {a['task_id']}"
        self.assertNotIn("work_id", self.send(merge, "c", actor="feishu:ou_other"))
        self.assertNotIn("work_id", self.send(merge, thread_key="feishu:oc_else:c"))
        self.assertEqual(self.send(merge, "c")["work_id"], a["work_id"])
        self.send("确认关联任务 " + b["task_id"] + " 别名 对弈", "c")
        self.store.close()
        self.open_store()
        self.assertEqual(self.send("对弈进度", "d")["work_id"], a["work_id"])
        self.assertEqual(self.send("继续对弈", "d")["work_id"], a["work_id"])
        self.assertEqual(self.send("继续 " + a["task_id"], "e")["decision"], "clarify")

    def test_only_mapped_account_can_link_github(self):
        item = self.send("开发棋盘", source="github", actor="alice", thread_key="github:example/demo#7")
        self.finish()
        self.assertNotIn("work_id", self.send("棋盘进度"))
        link = "确认关联任务 " + item["task_id"]
        self.assertNotIn("work_id", self.send(link, actor="feishu:ou_other"))
        self.assertEqual(self.send(link)["work_id"], item["task_id"])
        self.assertEqual(self.send("当前进度")["work_id"], item["task_id"])
        self.assertNotIn("work_id", self.send("当前进度", "else"))
        self.assertEqual(self.send("继续棋盘")["decision"], "clarify")

    def test_conditional_actions_fail_closed(self):
        first = self.send("开发象棋")
        self.finish()
        for text in ("象棋进度？如果已验收，就继续开发", "象棋进度？如果能玩，就增加悔棋"):
            result = self.send(text)
            self.assertIn(first["task_id"], result["final_answer"])
            self.assertIsNone(result["task_id"])
        yes = self.send("象棋进度？如果已阻断，就继续开发")
        self.assertEqual(yes["decision"], "reopened")

    def test_explicit_restart_reuses_goal_without_stale_artifacts(self):
        first = self.send("开发象棋")
        task = self.engine.claim()
        self.engine.finish_managed(task["id"], "blocked", result=json.dumps({"changed_files": []}))
        denied = self.send("继续象棋", "b")
        self.assertEqual(denied["decision"], "clarify")
        self.assertIn("按原需求重新开始", denied["clarification_prompt"])
        restarted = self.send("那就重新开始，增加悔棋", "b")
        self.assertEqual(restarted["work_id"], first["work_id"])
        claimed = self.engine.claim()
        self.assertFalse(claimed["resume_required"])
        self.assertIsNone(claimed["previous_worktree"])
        self.assertIn("开发象棋", claimed["router_plan"])
        self.assertIn("增加悔棋", claimed["text"])

    def test_malformed_model_cannot_trigger_rule_dispatch(self):
        reply = {"intent": "develop", "decision": "progress", "reason": "conflict", "confidence": 1}
        self.engine.router.evaluator = EvaluationPipeline(model_gateway=CallableModelGateway(lambda *_: reply))
        self.assertEqual(self.send("实现导出")["decision"], "clarify")
        self.assertFalse(self.store.tasks())

    def test_intent_model_confidence_and_no_write_guard(self):
        reply = {"intent": "develop", "reason": "request", "confidence": 0.2}
        self.engine.router.evaluator = EvaluationPipeline(model_gateway=CallableModelGateway(lambda *_: reply))
        self.assertEqual(self.send("实现导出")["decision"], "clarify")
        reply["confidence"] = 0.98
        self.assertEqual(self.send("先别改代码，给我方案")["decision"], "clarify")
        self.assertEqual(self.send("开发进度条怎么实现？")["decision"], "clarify")
        self.assertFalse(self.store.tasks())
        self.assertEqual(self.send("实现导出")["decision"], "accepted")
        reply.update(intent="progress", subject="导出")
        self.assertIn("排队中", self.send("给个近况", "b")["final_answer"])
        self.assertEqual(len(self.store.tasks()), 1)
