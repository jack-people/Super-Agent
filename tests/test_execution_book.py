"""B1/B2: v2 execution book normalization, approval, planner isolation and routing."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application import execution_book as book
from super_agent.application import requirements
from super_agent.application.engine import Engine
from super_agent.application.evaluation import EvaluationPipeline
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure.sqlite_store import Store


def proposal():
    """Three dependency-ordered steps with four cases (section 2 example shape)."""
    return {
        "goal": "发送消息后仍能继续输入",
        "current": "发送动作会锁住输入框",
        "scope": "网页普通消息与追问，保留原同步接口",
        "delivery": "网页改动及交互回归测试",
        "questions": [],
        "requirements": [
            {"id": "R1", "text": "发送后立即释放输入框", "criteria": [
                {"id": "C1", "method": "test", "verify": "延迟首条响应再输入第二条",
                 "expected": "第二条可以在首条响应前提交"}]},
            {"id": "R2", "text": "后台结果正确归属", "criteria": [
                {"id": "C2", "method": "test", "verify": "两次提交后切换会话再放行后台",
                 "expected": "结果只出现在原会话一次"},
                {"id": "C3", "method": "test", "verify": "断开响应后按原事件查询",
                 "expected": "恢复后只出现一份结果"}]},
        ],
        "cases": [
            {"id": "T1", "criterion": "C1", "preconditions": ["已认证", "可控制首条响应"],
             "actions": ["挂起首次请求", "提交消息甲", "输入并提交消息乙"],
             "expected": "解除挂起前已收到两次不同提交", "evidence": "提交次数和事件标识断言",
             "profile": "python_unittest"},
            {"id": "T2", "criterion": "C1", "preconditions": ["已认证"],
             "actions": ["暂停首个网络响应", "发送后键入第二条"],
             "expected": "首条可见，输入框可用，第二条能发出", "evidence": "页面行为断言",
             "profile": "python_unittest"},
            {"id": "T3", "criterion": "C2", "preconditions": ["同一会话可连发两条"],
             "actions": ["同一会话连发两条", "切到另一会话后放行后台"],
             "expected": "结果仅在原会话各出现一次", "evidence": "会话和事件关联断言",
             "profile": "dashboard_dom"},
            {"id": "T4", "criterion": "C3", "preconditions": ["服务已接受后断开响应"],
             "actions": ["断开响应", "再恢复连接", "按原事件 ID 查询"],
             "expected": "查询原回执，无额外提交", "evidence": "网络请求及结果计数",
             "profile": "python_unittest"},
        ],
        "steps": [
            {"id": "P2", "objective": "实现输入框释放、消息展示和回执更新",
             "requires": ["P1"], "artifacts": ["web/index.html"], "case_ids": ["T2", "T3"]},
            {"id": "P1", "objective": "实现异步受理和按事件查询",
             "requires": [], "artifacts": ["web/index.html", "tests/test_dashboard.cjs"],
             "case_ids": ["T1"]},
            {"id": "P3", "objective": "补齐断线恢复并运行回归",
             "requires": ["P2"], "artifacts": ["tests/test_dashboard.cjs"], "case_ids": ["T4"]},
        ],
    }


def v2_config(**overrides):
    values = dict(
        repository="example/demo", allowed_actors=["local-user"],
        executor_mode="direct_model", executor_review_enabled=True,
        context_management_enabled=True, evaluator_mode="model_gateway",
        evaluator_endpoint="https://evaluator.example/v1", evaluator_model="deepseek-flash",
        evaluator_api_key_env="SA_TEST_EVAL_KEY",
        executor_endpoint="https://worker.example/v1", executor_api_key_env="SA_TEST_WORKER_KEY",
        executor_model="deepseek-flash", planner_model="deepseek-v4-pro",
        verifier_model="deepseek-flash", workspace_root="/tmp/workspace",
        step_delay=0, task_timeout=60, mandate_permissions=("workspace.read", "workspace.write"),
    )
    values.update(overrides)
    return Config(**values)


class StubPlanner:
    model_name = "stub-planner"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def complete_text(self, system_prompt, user_prompt, *, max_tokens=384):
        self.calls.append({"system": system_prompt, "user": user_prompt, "max_tokens": max_tokens})
        if not self.responses:
            raise AssertionError("planner ran out of scripted responses")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return json.dumps(nxt, ensure_ascii=False) if isinstance(nxt, dict) else nxt


class ExecutionBookNormalizationTests(unittest.TestCase):
    def test_planner_model_cannot_be_reused_after_approval(self):
        with self.assertRaises(UserError):
            v2_config(verifier_model="deepseek-v4-pro")
        with self.assertRaises(UserError):
            v2_config(executor_model="deepseek-v4-pro", verifier_model="deepseek-flash")

    def test_flash_is_allowed_for_post_approval_paths(self):
        cfg = v2_config(executor_model="deepseek-flash", verifier_model="deepseek-v4-flash")
        from super_agent.config import post_approval_model
        self.assertEqual(post_approval_model(cfg), "deepseek-v4-flash")

    def test_proposal_normalizes_ids_topology_digest_and_render(self):
        plan = book.normalize(proposal(), 1, "event-1")
        self.assertEqual(plan["schema_version"], 2)
        self.assertEqual([step["id"] for step in plan["steps"]], ["S01", "S02", "S03"])
        self.assertEqual([step["requires"] for step in plan["steps"]], [[], ["S01"], ["S02"]])
        self.assertEqual(plan["steps"][0]["case_ids"], ["TC01"])
        self.assertEqual(plan["steps"][1]["case_ids"], ["TC02", "TC03"])
        self.assertEqual(plan["steps"][2]["case_ids"], ["TC04"])
        self.assertEqual([case["id"] for case in plan["cases"]], ["TC01", "TC02", "TC03", "TC04"])
        self.assertEqual([ac["id"] for ac in plan["criteria"]], ["AC01", "AC02", "AC03"])
        self.assertEqual(plan["criteria"][0]["requirement"], "REQ01")
        self.assertEqual(plan["cases"][2]["criterion"], "AC02")
        self.assertEqual(plan["version"], book.plan_digest(plan))
        self.assertEqual(plan["version"], book.digest({k: v for k, v in plan.items() if k != "version"}))
        book.validate_plan(plan)
        text = book.render(plan)
        for marker in ("任务执行书 " + book.label(plan), "## 实施步骤", "## 测试用例",
                       "S02", "TC03", "AC02", "REQ02", "解除挂起前已收到两次不同提交",
                       "确认需求 " + book.label(plan)):
            self.assertIn(marker, text)
        # Re-normalizing the canonical record is deterministic.
        again = book.normalize(proposal(), 1, "event-1")
        self.assertEqual(again["version"], plan["version"])

    def test_invalid_documents_are_rejected_with_locatable_reasons(self):
        def broken(mutator):
            data = copy.deepcopy(proposal())
            mutator(data)
            return data

        cases = {
            "cycle": (lambda d: d["steps"][0]["requires"].append("P3"), "依赖环"),
            "unknown-step": (lambda d: d["steps"][0]["requires"].append("P9"), "未知引用"),
            "self-dependency": (lambda d: d["steps"][1]["requires"].append("P1"), "自身"),
            "duplicate-case": (lambda d: d["cases"].append(dict(d["cases"][0])), "重复编号"),
            "uncovered-requirement": (lambda d: d["requirements"].append({"id": "R9", "text": "无标准", "criteria": []}), "验收标准"),
            "criterion-without-case": (lambda d: d["cases"].pop(3), "缺少可执行用例"),
            "case-without-expected": (lambda d: d["cases"][0].update(expected=""), "expected"),
            "forged-approval": (lambda d: d.update(approved=True), "不得提供审批"),
            "forged-evidence": (lambda d: d["cases"][0].update(evidence_results=["passed"]), "不得提供审批"),
            "path-traversal": (lambda d: d["steps"][1]["artifacts"].append("../secret.txt"), "越界"),
            "unknown-profile": (lambda d: d["cases"][0].update(profile="shell_anything"), "不支持的检查方式"),
            "orphan-case": (lambda d: d["cases"].append({
                "id": "T9", "criterion": "C1", "preconditions": [], "actions": ["x"],
                "expected": "y", "evidence": "z", "profile": "inspect"}), "未归属任何步骤"),
            "unknown-case-ref": (lambda d: d["steps"][0]["case_ids"].append("T9"), "未知引用"),
        }
        for name, (mutator, needle) in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(book.ExecutionBookError) as ctx:
                    book.normalize(broken(mutator), 1, "event-1")
                self.assertIn(needle, str(ctx.exception))

    def test_oversized_document_is_rejected_not_truncated(self):
        data = copy.deepcopy(proposal())
        big = "很长的验收说明" * 80  # 560 chars, within per-field limit
        for index in range(40):
            data["cases"].append({
                "id": f"X{index}", "criterion": "C1", "preconditions": [big, big],
                "actions": [big, big], "expected": big, "evidence": big, "profile": "inspect",
            })
            data["steps"][1]["case_ids"].append(f"X{index}")
        with self.assertRaises(book.ExecutionBookError) as ctx:
            book.normalize(data, 1, "event-1")
        self.assertIn("字节上限", str(ctx.exception))

    def test_approval_binds_reply_and_digest(self):
        plan = book.normalize(proposal(), 1, "event-1")
        state = {"status": "approved", "plan": plan, "reply": "确认需求 " + book.label(plan)}
        self.assertIs(book.approved(state), plan)
        tampered = copy.deepcopy(state)
        tampered["plan"]["cases"][0]["expected"] = "被篡改"
        self.assertIsNone(book.approved(tampered))
        self.assertIsNone(book.approved(dict(state, reply="确认需求 V1-0000000000")))
        self.assertIsNone(book.approved(dict(state, status="draft")))
        with_question = copy.deepcopy(state)
        with_question["plan"]["questions"] = ["需要确认"]
        with_question["plan"]["version"] = book.plan_digest(with_question["plan"])
        with_question["reply"] = "确认需求 " + book.label(with_question["plan"])
        self.assertIsNone(book.approved(with_question))

    def test_v1_parser_remains_default_without_planner_model(self):
        cfg = v2_config(planner_model="")
        self.assertFalse(requirements.v2_enabled(cfg))
        legacy = {"goal": "g", "current": "c", "scope": "s", "delivery": "d", "questions": [],
                  "requirements": [{"text": "r", "criteria": [
                      {"expected": "e", "method": "test", "verify": "v"}]}]}
        plan = requirements.build_report(cfg, legacy, 1, "event-1")
        self.assertNotIn("schema_version", plan)
        self.assertEqual(plan["requirements"][0]["id"], "REQ01")

    def test_rollback_keeps_approved_v2_book_valid(self):
        plan = book.normalize(proposal(), 1, "event-1")
        # Disabling the feature only stops new v2 tasks; stored books keep their digest.
        self.assertFalse(requirements.v2_enabled(v2_config(planner_model="")))
        book.validate_plan(plan)
        self.assertEqual(book.plan_digest(plan), plan["version"])
        self.assertEqual(book.label(plan), "V1-" + plan["version"][:10])

    def test_planner_config_requires_complete_composition(self):
        for overrides, missing in [
            (dict(executor_mode="simulation", workspace_root=""), "executor_mode=direct_model"),
            (dict(executor_review_enabled=False), "executor_review_enabled=true"),
            (dict(context_management_enabled=False), "context_management_enabled=true"),
            (dict(evaluator_mode="rules"), "evaluator_mode=model_gateway"),
            (dict(evaluator_endpoint=""), "evaluator_endpoint"),
            (dict(evaluator_model=""), "evaluator_model"),
        ]:
            with self.subTest(missing=missing):
                with self.assertRaises(UserError) as ctx:
                    v2_config(**overrides)
                self.assertIn(missing, str(ctx.exception))


class PlannerRoutingTests(unittest.TestCase):
    def event(self, text, **overrides):
        base = {"source": "manual", "external_id": "e-1", "repository": "example/demo",
                "actor": "local-user", "kind": "issue", "text": text, "addressed": True}
        base.update(overrides)
        return base

    def test_planner_gateway_uses_evaluator_endpoint_and_key_only(self):
        cfg = v2_config()
        gateway = requirements.planner_gateway(cfg)
        self.assertEqual(gateway.model_name, "deepseek-v4-pro")
        self.assertEqual(gateway.endpoint, "https://evaluator.example/v1")
        self.assertEqual(gateway.api_key_env, "SA_TEST_EVAL_KEY")
        self.assertNotEqual(gateway.endpoint, cfg.executor_endpoint)
        self.assertNotEqual(gateway.api_key_env, cfg.executor_api_key_env)
        self.assertEqual(requirements.planner_gateway(cfg).config.executor_model, "deepseek-flash")

    def test_route_draft_modify_confirm_and_no_planner_call_after_approval(self):
        cfg = v2_config()
        planner = StubPlanner([proposal(), proposal()])
        first = requirements.route(cfg, self.event("实现发送后继续输入"), None, "ev-1", "work", planner=planner)
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(first.model, "worker-planner")
        state = first.requirements
        self.assertEqual(state["status"], "draft")
        self.assertEqual(state["plan"]["schema_version"], 2)
        self.assertIn("确认需求 " + book.label(state["plan"]), first.clarification_prompt)
        # An old/mismatched confirmation must be rejected without a planner call.
        wrong = requirements.route(cfg, self.event("确认需求 V1-0000000000"), state, "ev-2", "work", planner=planner)
        self.assertEqual(wrong.decision, "clarify")
        self.assertEqual(len(planner.calls), 1)
        # A modification produces a new draft; the old confirmation stops matching.
        second = requirements.route(cfg, self.event("补充：切换会话后结果不能串入"), state, "ev-3", "work",
                                    planner=planner)
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(second.requirements["plan"]["number"], 2)
        self.assertIn("previous", json.loads(planner.calls[1]["user"]))
        stale = requirements.route(cfg, self.event("确认需求 " + book.label(state["plan"])),
                                   second.requirements, "ev-4", "work", planner=planner)
        self.assertEqual(stale.decision, "clarify")
        # Exact confirmation of the latest draft succeeds and never calls the planner again.
        reply = "确认需求 " + book.label(second.requirements["plan"])
        approved = requirements.route(cfg, self.event(reply), second.requirements, "ev-5", "work",
                                      planner=planner)
        self.assertEqual(approved.decision, "accepted")
        self.assertEqual(len(planner.calls), 2)
        plan = requirements.approved(approved.requirements)
        self.assertIsNotNone(plan)
        self.assertEqual(approved.requirements["workflow"]["schema_version"], 2)
        self.assertEqual(approved.requirements["workflow"]["approval_event"], "ev-5")
        self.assertEqual(approved.requirements["workflow"]["steps"],
                         {"S01": "pending", "S02": "pending", "S03": "pending"})
        # A second confirm of the now-approved record cannot approve again.
        again = requirements.route(cfg, self.event(reply), approved.requirements, "ev-6", "work", planner=planner)
        self.assertEqual(again.decision, "answered")
        self.assertEqual(len(planner.calls), 2)

    def test_invalid_proposal_keeps_no_confirmable_draft_and_reports_stage(self):
        cfg = v2_config()
        bad = proposal()
        bad["steps"][0]["requires"].append("P3")
        planner = StubPlanner([bad])
        result = requirements.route(cfg, self.event("实现发送后继续输入"), None, "ev-1", "work", planner=planner)
        self.assertEqual(result.decision, "clarify")
        self.assertEqual(result.requirements["status"], "invalid")
        self.assertNotIn("确认需求", result.clarification_prompt)
        self.assertIn("依赖环", result.clarification_prompt)
        self.assertEqual(result.planning_errors[0]["code"], "INVALID_EXECUTION_BOOK")

    def test_questions_hold_draft_unconfirmable_until_answered(self):
        cfg = v2_config()
        with_question = proposal()
        with_question["questions"] = ["是否需要支持多标签页同时发送？"]
        planner = StubPlanner([with_question, proposal()])
        first = requirements.route(cfg, self.event("实现发送后继续输入"), None, "ev-1", "work", planner=planner)
        self.assertEqual(first.requirements["workflow"]["phase"], "needs_clarification")
        self.assertIn("请先补充以下信息", first.clarification_prompt)
        confirm = requirements.route(cfg, self.event("确认需求 " + book.label(first.requirements["plan"])),
                                     first.requirements, "ev-2", "work", planner=planner)
        self.assertEqual(confirm.decision, "clarify")
        self.assertEqual(len(planner.calls), 1)
        answered = requirements.route(cfg, self.event("不需要，只支持单标签页"), first.requirements, "ev-3", "work",
                                      planner=planner)
        self.assertEqual(answered.requirements["workflow"]["phase"], "awaiting_approval")
        self.assertEqual(len(planner.calls), 2)


class RouterPriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-book-router-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.sqlite")
        self.addCleanup(self.store.close)
        self.config = v2_config(workers=1)
        self.planner = StubPlanner([proposal()])
        self.engine = Engine(self.store, self.config, evaluator=EvaluationPipeline())
        self.engine.router.planner = self.planner
        self.seq = 0

    def send(self, text, thread="web:export", **changes):
        self.seq += 1
        event = {"source": "manual", "external_id": f"prio-{self.seq}", "repository": "example/demo",
                 "actor": "local-user", "kind": "comment", "thread_key": thread,
                 "text": text, "addressed": True}
        event.update(changes)
        return self.engine.receive(event)

    def confirm_and_claim(self, thread="web:export"):
        draft = self.send("实现发送后继续输入", thread, kind="issue")
        self.assertEqual(draft["decision"], "clarify")
        # Read the draft label from the persisted evaluation plan.
        with self.store.tx(write=False) as db:
            row = db.execute("SELECT plan_json FROM evaluations WHERE thread_id=? ORDER BY created_at DESC LIMIT 1",
                             (draft["thread_id"],)).fetchone()
        state = json.loads(row["plan_json"])["requirements"]
        reply = "确认需求 " + book.label(state["plan"])
        approved = self.send(reply, thread, kind="issue")
        self.assertEqual(approved["decision"], "accepted", approved)
        claimed = self.engine.claim(worker_id="w-1")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], approved["task_id"])
        return approved, claimed

    def test_display_report_matches_thread_and_task_without_internal_planning_data(self):
        approved, task = self.confirm_and_claim()
        thread_id = approved["thread_id"]
        events = self.store.thread(thread_id)["events"]
        report = events[0]["requirement_report"]
        self.assertEqual(report["title"], "任务执行书")
        self.assertEqual(report["goal"], proposal()["goal"])
        self.assertEqual(set(report), {"title", "label", "goal", "current", "scope", "delivery",
                                       "requirements", "criteria", "questions"})
        self.assertEqual(set(report["criteria"][0]), {"id", "requirement", "method", "verify", "expected"})
        self.assertEqual(report["criteria"][0]["requirement"], report["requirements"][0]["id"])
        self.assertIn("确认需求 " + report["label"], events[0]["clarification_prompt"])
        self.assertNotIn("requirement_report", events[-1])
        self.assertEqual(self.store.task(task["id"])["thread_events"][0]["requirement_report"], report)
        with self.store.tx(write=False) as db:
            self.assertNotIn("requirement_report", self.store.thread_events(db, thread_id)[0])

    def test_display_report_v1_questions_require_matching_draft(self):
        from super_agent.infrastructure.store_queries import _display_report

        questions = ["选择输出格式？【可选：表格｜文本】", "请输入标题。"]
        plan = requirements.report(dict(goal="导出", current="已有数据", scope="本地", delivery="文件",
            questions=questions, requirements=[dict(text="导出", criteria=[
                dict(method="test", verify="点击导出", expected="文件可读")])]), 1, "draft")
        draft = dict(status="draft", plan=plan)
        prompt = requirements.render(plan)
        self.assertEqual(_display_report(draft, prompt)["questions"], questions)
        self.assertIsNone(_display_report(draft, "报告异常"))
        self.assertIsNone(_display_report(draft, prompt.replace("V1-", "V2-")))
        self.assertIsNone(_display_report(dict(draft, status="invalid"), prompt))
        self.assertIsNone(_display_report(dict(draft, plan=dict(plan, criteria=[None])), prompt))

    def test_active_subscription_supplement_skips_planner_and_router_model(self):
        approved, claimed = self.confirm_and_claim()
        calls_after_planning = len(self.planner.calls)
        self.assertEqual(calls_after_planning, 1)
        follow = self.send("补充：切换会话后结果不能串入当前会话", "web:export")
        self.assertEqual(follow["decision"], "continued", follow)
        self.assertEqual(follow["task_id"], approved["task_id"])
        self.assertEqual(len(self.planner.calls), calls_after_planning)
        with self.store.tx(write=False) as db:
            row = db.execute(
                "SELECT v.model FROM events e JOIN evaluations v ON v.trigger_id=e.id "
                "WHERE e.external_id=? ORDER BY v.created_at DESC LIMIT 1", (f"prio-{self.seq}",),
            ).fetchone()
        self.assertEqual(row["model"], "subscription-fast-path")

    def test_draft_supplement_goes_to_original_planning_session_without_task(self):
        draft = self.send("实现发送后继续输入", "web:draft", kind="issue")
        self.assertEqual(draft["decision"], "clarify")
        self.assertEqual(draft["task_id"], None)
        supplement = self.send("补充：保留原同步接口", "web:draft")
        self.assertEqual(supplement["decision"], "clarify")
        self.assertEqual(supplement["thread_id"], draft["thread_id"])
        self.assertEqual(len(self.planner.calls), 2)
        with self.store.tx(write=False) as db:
            tasks = db.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        self.assertEqual(tasks, 0, "pending clarification must not create a write task")

    def test_restart_approved_requirements_creates_a_fresh_unapproved_copy(self):
        _, first = self.confirm_and_claim()
        self.engine.finish_managed(first["id"], "failed", error="setup failed")
        plan = first["requirements"]["plan"]
        before = len(self.planner.calls)
        restart = self.send("按原需求重新开始")
        self.assertEqual(restart["decision"], "clarify")
        self.assertIsNone(restart["task_id"])
        self.assertIsNone(self.engine.claim())
        self.assertEqual(len(self.planner.calls), before)
        report = self.store.thread(first["thread_id"])["events"][-1]["requirement_report"]
        self.assertNotEqual(report["label"], book.label(plan))
        self.assertIsNone(self.send("确认需求 " + book.label(plan))["task_id"])
        second = self.send("确认需求 " + report["label"])
        task = self.engine.claim()
        self.assertEqual(second["task_id"], task["id"])
        self.assertNotEqual(first["id"], task["id"])
        self.assertEqual(first["execution_model"], task["execution_model"])
        self.assertEqual(task["attempt"], 1)
        self.assertFalse(task["resume_required"])
        for key in plan.keys() - {"version", "number", "source_hash"}:
            self.assertEqual(task["requirements"]["plan"][key], plan[key])
        self.assertEqual(self.store.task(first["id"])["task"]["status"], "failed")

    def test_restart_v1_requires_valid_previous_approval_and_new_confirmation(self):
        cfg = v2_config(planner_model="")
        event = dict(source="manual", text="按原需求重新开始", kind="comment", addressed=True)
        plan = requirements.report(dict(goal="导出", current="已有数据", scope="本地", delivery="文件",
            questions=[], requirements=[dict(text="导出", criteria=[
                dict(method="test", verify="点击导出", expected="文件可读")])]), 5, "old")
        original = dict(status="approved", plan=plan, reply="确认需求 " + requirements.label(plan))
        for previous in (None, dict(original, reply="确认"), dict(original, plan=dict(plan, goal="changed"))):
            denied = requirements.route(cfg, event, previous, "new", "work")
            self.assertEqual(denied.decision, "answered")
        draft = requirements.route(cfg, event, original, "new", "work").requirements
        self.assertIsNone(requirements.approved(draft))
        self.assertEqual(draft["plan"]["number"], 6)
        self.assertEqual(plan["number"], 5)
        approved = requirements.route(cfg, dict(event, text="确认需求 " + requirements.label(draft["plan"])),
                                      draft, "approve", "work")
        self.assertEqual(requirements.approved(approved.requirements)["criteria"], plan["criteria"])

    def test_closed_subscription_supplement_is_not_broadcast(self):
        approved, claimed = self.confirm_and_claim("web:closed")
        self.engine.finish_managed(approved["task_id"], "ready_for_review",
                           result=json.dumps({"summary": "done"}))
        calls_before = len(self.planner.calls)
        follow = self.send("补充：再增加一个导出格式", "web:closed")
        # No active subscription: the event is planned as a new revision, never broadcast.
        self.assertNotEqual(follow.get("task_id"), approved["task_id"])
        self.assertEqual(len(self.planner.calls), calls_before + 1)
        with self.store.tx(write=False) as db:
            rows = db.execute("SELECT decision,task_id FROM events WHERE external_id=?",
                              (f"prio-{self.seq}",)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "clarify")


if __name__ == "__main__":
    unittest.main()
