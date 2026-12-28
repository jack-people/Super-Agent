"""B3: execution book persistence, step-scoped JIT projection and plan_read (V07-V09)."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application import execution_book as book
from super_agent.runtime.context import workflow, working_set
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import ContextPolicyError, JITContextManager
from super_agent.runtime.context.models import WorkItem
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.context.tools import PlanReadTool, UpdateTaskStateTool
from super_agent.runtime.context.working_set import ContextBudgetError
from super_agent.tools.context import make_context


def book_proposal(*, verbose=False):
    """Three dependency-ordered steps, four cases with distinct text markers."""
    filler = ("逐项核对原始需求、边界条件和回归风险，保留完整证据链。" * 8) if verbose \
        else "逐项核对原始需求、边界条件和回归风险。"

    def text(marker):
        return marker + "：" + filler

    return {
        "goal": "发送消息后仍能继续输入",
        "current": "发送动作会锁住输入框",
        "scope": "网页普通消息与追问，保留原同步接口",
        "delivery": "网页改动及交互回归测试",
        "questions": [],
        "requirements": [
            {"id": "R1", "text": "发送后立即释放输入框", "criteria": [
                {"id": "C1", "method": "test", "verify": text("VERIFY_C1"),
                 "expected": text("CRITERION_C1")}]},
            {"id": "R2", "text": "后台结果正确归属", "criteria": [
                {"id": "C2", "method": "test", "verify": text("VERIFY_C2"),
                 "expected": text("CRITERION_C2")},
                {"id": "C3", "method": "test", "verify": text("VERIFY_C3"),
                 "expected": text("CRITERION_C3")}]},
        ],
        "cases": [
            {"id": "T1", "criterion": "C1", "preconditions": [text("PRE_TC01")],
             "actions": [text("ACTION_TC01")], "expected": text("EXPECT_TC01"),
             "evidence": text("EVIDENCE_TC01"), "profile": "inspect"},
            {"id": "T2", "criterion": "C1", "preconditions": [text("PRE_TC02")],
             "actions": [text("ACTION_TC02")], "expected": text("EXPECT_TC02"),
             "evidence": text("EVIDENCE_TC02"), "profile": "inspect"},
            {"id": "T3", "criterion": "C2", "preconditions": [text("PRE_TC03")],
             "actions": [text("ACTION_TC03")], "expected": text("EXPECT_TC03"),
             "evidence": text("EVIDENCE_TC03"), "profile": "python_unittest"},
            {"id": "T4", "criterion": "C3", "preconditions": [text("PRE_TC04")],
             "actions": [text("ACTION_TC04")], "expected": text("EXPECT_TC04"),
             "evidence": text("EVIDENCE_TC04"), "profile": "inspect"},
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


def make_v2_context(test, *, plan=None, task_id="T1", settings=None, owner="w1"):
    tmp = TemporaryDirectory(prefix="sa-book-ctx-")
    test.addCleanup(tmp.cleanup)
    store = ContextStore.sqlite(Path(tmp.name) / "context.sqlite")
    test.addCleanup(store.close)
    plan = plan or book.normalize(book_proposal(), 1, "ev-plan")
    manager = JITContextManager(store, settings or ContextSettings(), task_id=task_id,
                                project="repo", owner=owner)
    manager.start_task(
        task_id=task_id, goal="初始占位目标", constraints=["保留原同步接口"],
        acceptance=["占位验收"], user_prompt="实现发送后继续输入",
        instruction_event_id=f"e-{task_id}",
        first_step={"id": "S1", "objective": "占位步骤", "requires": [], "checks": []},
    )
    approval = {"plan": plan, "event_id": f"approved-{task_id}"}
    workflow.bind(manager, approval)
    manager.sync_instructions()
    return manager, store, approval


def case_results(plan, case_ids, snapshot, *, status="passed", overrides=None):
    cases = {case["id"]: case for case in plan["cases"]}
    rows = []
    for case_id in case_ids:
        record = {
            "case_id": case_id, "status": status, "snapshot_sha256": snapshot,
            "actual": "独立验证完成", "profile": cases[case_id]["profile"],
            "evidence_ref": f"case:{case_id}:1", "executor": "independent_verifier",
            "at": "2026-12-17T00:00:00Z",
        }
        if overrides and case_id in overrides:
            record.update(overrides[case_id])
        rows.append(record)
    return rows


def complete_step(manager, step_id, snapshot, case_ids, **kwargs):
    requested = manager.step_complete(step_id=step_id, revision=manager.state.revision,
                                      artifact_refs=[f"artifact:{step_id}"], pending_checks=[])
    assert requested["ok"], requested
    return manager.finalize_step(
        verification={"case_results": case_results(manager.state.workflow["plan"], case_ids,
                                                   snapshot, **kwargs)},
        snapshot_sha256=snapshot,
    )


def brief_of(assembly):
    return next(message["content"] for message in assembly.messages
                if message["role"] == "system"
                and message["content"].startswith(working_set.STEP_BRIEF_PREFIX))


def make_tool_context(manager, task_id=None):
    return make_context(
        task_id=task_id or manager.task_id, sandbox_id="sandbox", sandbox_client=object(),
        permissions={"workspace.read"}, deadline=1e12, cancelled=lambda: False,
        heartbeat=lambda **kwargs: None, extras={"jit_manager": manager},
    )


class ExecutionBookContextTests(unittest.TestCase):
    # V07 ---------------------------------------------------------------
    def test_v07_full_and_compact_modes_keep_current_cases_after_history_cleared(self):
        for compact in (False, True):
            with self.subTest(compact=compact):
                settings = ContextSettings(compact_state=compact, target_tokens=8000,
                                           soft_limit_tokens=6000, reserve_tokens=1024)
                manager, _store, _approval = make_v2_context(self, settings=settings)
                state = manager.state
                self.assertEqual(state.current_step["id"], "S01")
                self.assertEqual([item["id"] for item in state.milestones], ["S01", "S02", "S03"])
                self.assertEqual([item["case_ids"] for item in state.milestones],
                                 [["TC01"], ["TC02", "TC03"], ["TC04"]])
                saved = manager.memory.save(
                    "T1", info_type="tool_output", content="S01_LOG_MARKER " + "x" * 2000,
                    source_step="S01", source_version="v1",
                )
                manager.store.replace_workset("T1", "S01", [WorkItem(
                    task_id="T1", step_id="S01", info_id=saved["id"], level="L2")])
                base = [{"role": "system", "content": "sys"},
                        {"role": "user", "content": "实现发送后继续输入"}]
                first = manager.before_request(base, [], 1)
                brief = brief_of(first)
                for marker in ("PRE_TC01", "ACTION_TC01", "EXPECT_TC01", "EVIDENCE_TC01"):
                    self.assertIn(marker, brief)
                for marker in ("ACTION_TC02", "EXPECT_TC03", "ACTION_TC04", "EXPECT_TC04"):
                    self.assertNotIn(marker, brief)
                self.assertIn("S01 执行中", brief)
                self.assertIn("S02 待执行", brief)
                self.assertIn("退出条件：本步骤关联用例 TC01", brief)
                # The persisted state keeps the whole book; the per-turn projection keeps
                # only the index so long documents are never repeated in full.
                self.assertEqual(state.workflow["plan"]["version"],
                                 manager.state.workflow["plan"]["version"])
                projection = json.loads(first.messages[1]["content"].splitlines()[1])
                self.assertNotIn("plan", projection["workflow"])
                self.assertEqual(projection["workflow"]["steps"],
                                 {"S01": "in_progress", "S02": "pending", "S03": "pending"})
                self.assertEqual(projection["workflow"]["cases"]["TC01"], "pending")
                self.assertNotIn("ACTION_TC01", first.messages[1]["content"])
                self.assertTrue(any("S01_LOG_MARKER" in str(m.get("content")) for m in first.messages))

                done = complete_step(manager, "S01", "sha-s1", ["TC01"])
                self.assertEqual(done["status"], "completed", done)
                self.assertEqual(manager.state.current_step["id"], "S02")
                self.assertEqual(manager.state.workflow["steps"]["S01"], "done")
                self.assertEqual(manager.state.workflow["steps"]["S02"], "in_progress")
                self.assertEqual(manager.state.workflow["cases"]["TC01"], "passed")
                self.assertEqual(manager.store.workset("T1", "S01"), [])
                self.assertEqual(manager.state.required_checks, [])

                # Clearing chat history: only the original system + user messages remain.
                second = manager.before_request(base, [], 2)
                texts = [str(m.get("content")) for m in second.messages]
                self.assertFalse(any("S01_LOG_MARKER" in text for text in texts))
                brief = brief_of(second)
                for marker in ("PRE_TC02", "ACTION_TC02", "EXPECT_TC02", "EVIDENCE_TC02",
                               "PRE_TC03", "ACTION_TC03", "EXPECT_TC03", "EVIDENCE_TC03"):
                    self.assertIn(marker, brief)
                self.assertNotIn("ACTION_TC01", brief)
                self.assertNotIn("ACTION_TC04", brief)
                self.assertIn("S01 已通过", brief)
                self.assertIn("S02 执行中", brief)
                self.assertIn("前置依赖：S01（done）", brief)

                done = complete_step(manager, "S02", "sha-s2", ["TC02", "TC03"])
                self.assertEqual(done["status"], "completed", done)
                self.assertEqual(manager.state.current_step["id"], "S03")
                third = manager.before_request(base, [], 3)
                brief = brief_of(third)
                for marker in ("PRE_TC04", "ACTION_TC04", "EXPECT_TC04", "EVIDENCE_TC04"):
                    self.assertIn(marker, brief)
                self.assertNotIn("ACTION_TC02", brief)
                self.assertNotIn("ACTION_TC03", brief)
                self.assertIn("S02 已通过", brief)
                self.assertIn("S03 执行中", brief)

    def test_v07_long_document_stays_within_compact_request_budget(self):
        plan = book.normalize(book_proposal(verbose=True), 1, "ev-long")
        for compact in (False, True):
            with self.subTest(compact=compact):
                settings = ContextSettings(compact_state=compact, target_tokens=6000,
                                           soft_limit_tokens=4000, reserve_tokens=1024)
                manager, _store, _approval = make_v2_context(self, plan=plan, settings=settings)
                assembly = manager.before_request(
                    [{"role": "system", "content": "sys"},
                     {"role": "user", "content": "实现发送后继续输入"}], [], 1)
                brief = brief_of(assembly)
                self.assertIn("ACTION_TC01", brief)
                self.assertIn("EVIDENCE_TC01", brief)
                self.assertLess(len(assembly.messages[1]["content"]), 8000)
                self.assertNotIn("ACTION_TC03", assembly.messages[1]["content"])

    # restart / recovery ------------------------------------------------
    def test_restart_resume_keeps_progress_and_reinjects_current_step(self):
        manager, store, approval = make_v2_context(self)
        done = complete_step(manager, "S01", "sha-s1", ["TC01"])
        self.assertEqual(done["status"], "completed", done)
        checkpoint = manager.save_checkpoint(snapshot_sha256="sha-s1", snapshot_ref="worktree:s1")
        self.assertTrue(checkpoint["ok"])
        restarted = JITContextManager(store, ContextSettings(compact_state=True),
                                      task_id="T1", project="repo", owner="w1")
        resumed = restarted.resume(expected_snapshot_sha256="sha-s1")
        self.assertEqual(resumed["status"], "resumed")
        # Re-binding the same approval on recovery must not reset progress.
        workflow.bind(restarted, approval)
        state = restarted.state
        self.assertEqual(state.current_step["id"], "S02")
        self.assertEqual(state.completed_refs, ["S01"])
        self.assertEqual(len(state.completed_steps), 1)
        self.assertEqual(state.workflow["steps"]["S01"], "done")
        self.assertEqual(state.workflow["steps"]["S02"], "in_progress")
        self.assertEqual(state.workflow["cases"]["TC01"], "passed")
        self.assertEqual(state.workflow["cases"]["TC02"], "pending")
        assembly = restarted.before_request(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "实现发送后继续输入"}], [], 1)
        brief = brief_of(assembly)
        self.assertIn("ACTION_TC02", brief)
        self.assertIn("ACTION_TC03", brief)
        self.assertNotIn("ACTION_TC01", brief)
        self.assertIn("S01 已通过", brief)
        # A different approved version cannot be bound over an executing task.
        other = book.normalize(book_proposal(verbose=True), 2, "ev-plan-2")
        with self.assertRaises(ValueError):
            workflow.bind(restarted, {"plan": other, "event_id": "approved-other"})

    # V08 ---------------------------------------------------------------
    def test_v08_plan_read_sections_pagination_and_cross_task_denial(self):
        from super_agent.runtime.context.tools import register_context_tools
        from super_agent.tools.registry import create_tool_registry
        manager, _store, _approval = make_v2_context(self)
        tool = PlanReadTool()
        context = make_tool_context(manager)
        registry = create_tool_registry()
        register_context_tools(registry, manager=manager, context=context)
        self.assertIsInstance(registry.get_tool("plan_read"), PlanReadTool)
        overview = tool.execute(context, {"section": "overview"})
        self.assertTrue(overview.ok, overview.message)
        self.assertEqual(overview.data["version"], manager.state.workflow["plan"]["version"])
        self.assertEqual(overview.data["items"][0]["counts"],
                         {"requirements": 2, "criteria": 3, "cases": 4, "steps": 3})
        steps = tool.execute(context, {"section": "steps", "ids": ["S02"]})
        self.assertTrue(steps.ok)
        self.assertEqual([item["id"] for item in steps.data["items"]], ["S02"])
        self.assertEqual(steps.data["items"][0]["case_ids"], ["TC02", "TC03"])
        page1 = tool.execute(context, {"section": "cases", "limit": 1})
        self.assertTrue(page1.ok)
        self.assertEqual([item["id"] for item in page1.data["items"]], ["TC01"])
        self.assertEqual(page1.data["next_cursor"], 1)
        self.assertIn("ACTION_TC01", json.dumps(page1.data["items"], ensure_ascii=False))
        page2 = tool.execute(context, {"section": "cases", "cursor": 1, "limit": 1})
        self.assertEqual([item["id"] for item in page2.data["items"]], ["TC02"])
        last = tool.execute(context, {"section": "cases", "cursor": 3, "limit": 1})
        self.assertEqual([item["id"] for item in last.data["items"]], ["TC04"])
        self.assertIsNone(last.data["next_cursor"])
        exact = tool.execute(context, {"section": "cases", "ids": ["TC03"]})
        self.assertEqual(exact.data["items"][0]["profile"], "python_unittest")
        self.assertEqual(exact.data["total"], 1)
        for bad in ({"section": "secrets"}, {"section": "cases", "ids": ["TC99"]},
                    {"section": "cases", "cursor": -1}, {"section": "cases", "limit": 0},
                    {"section": "cases", "limit": 21}):
            with self.subTest(bad=bad):
                failed = tool.execute(context, bad)
                self.assertFalse(failed.ok)
                self.assertEqual(failed.code, "INVALID_ARGUMENTS")
        # A tool context for another task may not use this task's manager.
        denied = tool.execute(make_tool_context(manager, task_id="T2"), {"section": "overview"})
        self.assertFalse(denied.ok)
        self.assertEqual(denied.code, "PERMISSION_DENIED")
        # A different task reads only its own approved document.
        other_plan = book.normalize(book_proposal(verbose=True), 1, "ev-plan-other")
        other, _other_store, _ = make_v2_context(self, plan=other_plan, task_id="T2")
        self.assertNotEqual(other_plan["version"], manager.state.workflow["plan"]["version"])
        own = tool.execute(make_tool_context(other), {"section": "cases", "ids": ["TC01"]})
        self.assertTrue(own.ok)
        self.assertEqual(own.data["version"], other_plan["version"])
        self.assertNotIn("ACTION_TC02", json.dumps(own.data, ensure_ascii=False))
        # Tasks without a v2 book cannot read one.
        legacy, _legacy_store, _ = make_v2_context(self, task_id="T3")
        legacy_ctx = make_tool_context(legacy)
        # Remove the book from the persisted state to emulate a v1 task.
        state = legacy.state
        state.workflow = {}
        self.assertTrue(legacy.store.update_state(state, state.revision))
        missing = tool.execute(legacy_ctx, {"section": "overview"})
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, "NO_EXECUTION_BOOK")
        registry = create_tool_registry()
        register_context_tools(registry, manager=legacy, context=legacy_ctx)
        self.assertIsNone(registry.get_tool("plan_read"))
        self.assertIsNotNone(registry.get_tool("step_complete"))

    def test_v08_forced_small_budget_blocks_instead_of_truncating(self):
        settings = ContextSettings(target_tokens=200, soft_limit_tokens=100, reserve_tokens=50)
        manager, store, _approval = make_v2_context(self, settings=settings)
        with self.assertRaises(ContextBudgetError) as caught:
            manager.before_request([{"role": "system", "content": "sys"},
                                    {"role": "user", "content": "实现发送后继续输入"}], [], 1)
        metrics = caught.exception.metrics
        self.assertTrue(metrics.get("blocked"))
        self.assertEqual(metrics.get("reason_code"), "FIXED_INFO_OVERFLOW")
        self.assertEqual(metrics.get("step_id"), "S01")
        # With a sufficient budget the current step brief is complete, not truncated.
        generous = JITContextManager(store, ContextSettings(compact_state=False, target_tokens=20000),
                                     task_id="T1", project="repo", owner="w1")
        assembly = generous.before_request([{"role": "system", "content": "sys"},
                                            {"role": "user", "content": "实现发送后继续输入"}], [], 1)
        brief = brief_of(assembly)
        self.assertIn("EVIDENCE_TC01", brief)
        self.assertNotIn("degraded", brief)

    # V09 (state ownership) ---------------------------------------------
    def test_model_cannot_rewrite_approved_steps_or_jump_steps(self):
        manager, _store, _approval = make_v2_context(self)
        context = make_tool_context(manager)
        state = manager.state
        for delta in ({"current_step": {"id": "S03"}}, {"milestones": []},
                      {"workflow": {"phase": "ready_for_review"}},
                      {"required_checks": []}):
            with self.subTest(delta=delta):
                result = UpdateTaskStateTool().execute(context, {
                    "expected_revision": state.revision, "delta": delta})
                self.assertFalse(result.ok)
                self.assertEqual(result.code, "PERMISSION_DENIED")
        with self.assertRaises(ContextPolicyError):
            manager.update_state({"milestones": []})
        current = manager.state
        self.assertEqual(current.current_step["id"], "S01")
        self.assertEqual(len(current.milestones), 3)
        # Annotating progress and proposing an extra sub-step remain allowed.
        annotated = UpdateTaskStateTool().execute(context, {
            "expected_revision": state.revision,
            "delta": {"next_action": "先写失败用例", "open_issues": ["待确认浏览器环境"],
                      "new_step": {"id": "S01.1", "objective": "补充页面断言"}},
        })
        self.assertTrue(annotated.ok, annotated.message)
        self.assertEqual(manager.state.current_step["id"], "S01")
        self.assertEqual(manager.state.milestones[-1]["id"], "S01.1")
        # step_complete is only a request; jumping to another step is rejected.
        jumped = manager.step_complete(step_id="S03", revision=manager.state.revision,
                                       artifact_refs=[], pending_checks=[])
        self.assertFalse(jumped["ok"])
        self.assertEqual(jumped["error"], "STEP_MISMATCH")
        # A model cannot smuggle a "passed" verdict through the state update.
        forged = manager.update_state({"open_issues": ["x"]})
        self.assertTrue(forged["ok"])
        self.assertEqual(manager.state.workflow["phase"], "executing")


if __name__ == "__main__":
    unittest.main()
