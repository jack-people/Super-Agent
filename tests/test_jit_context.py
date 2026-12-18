"""A01-A16 verification for just-in-time context management (offline only)."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.dependencies import DependencyGraph
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.models import Dependency
from super_agent.runtime.context.storage import SCHEMA_VERSION, ContextStore, migrate_context_schema
from super_agent.runtime.context.tools import (
    MemoryLoadTool, MemoryPinTool, UpdateTaskStateTool, register_context_tools,
)
from super_agent.runtime.model_worker import run_tool_loop
from super_agent.tools.context import make_context
from super_agent.tools.result import serialize_for_model


def make_manager(test, *, settings=None, task_id="T1", owner="w1", prompt="修复停用账号仍能登录，保持接口兼容"):
    tmp = TemporaryDirectory(prefix="sa-jit-")
    test.addCleanup(tmp.cleanup)
    store = ContextStore.sqlite(Path(tmp.name) / "context.sqlite")
    test.addCleanup(store.close)
    manager = JITContextManager(store, settings or ContextSettings(), task_id=task_id,
                                project="repo", owner=owner)
    manager.start_task(
        task_id=task_id, goal="修复已停用账号仍能登录的问题", constraints=["不改变现有 API"],
        acceptance=["已停用账号被拒绝", "正常账号仍可登录"], user_prompt=prompt,
        instruction_event_id=f"e-{task_id}",
        first_step={"id": "S1", "objective": "读取账号状态定义", "requires": [], "checks": []},
    )
    return manager, store


def make_tool_context(manager):
    return make_context(
        task_id=manager.task_id, sandbox_id="sandbox", sandbox_client=object(),
        permissions={"workspace.read"}, deadline=1e12, cancelled=lambda: False,
        heartbeat=lambda **kwargs: None, extras={"jit_manager": manager},
    )


class ReplayClient:
    """Deterministic tool-call sequence; never contacts a paid model."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = 0

    def complete(self, messages, tools, **kwargs):
        self.calls += 1
        calls = self.turns.pop(0) if self.turns else []
        return {
            "content": "" if calls else "done",
            "prompt_tokens": 100, "completion_tokens": 10,
            "tool_calls": [
                {"id": f"call_{self.calls}_{index}", "name": name, "arguments": json.dumps(args)}
                for index, (name, args) in enumerate(calls)
            ],
        }


class JITContextTests(unittest.TestCase):
    # A01 ---------------------------------------------------------------
    def test_workflow_recovery_keeps_approved_criteria_and_protects_review(self):
        from super_agent.runtime.context import workflow
        from super_agent.runtime.context.manager import ContextPolicyError
        manager, store = make_manager(self)
        plan = dict(version="v1", number=1, goal="deliver", scope="scope", delivery="file",
                    requirements=[dict(id="REQ01", text="goal")],
                    criteria=[dict(id="AC01", requirement="REQ01", method="test", verify="run", expected="ok")])
        approval = dict(plan=plan, event_id="approved-event")
        workflow.bind(manager, approval)
        workflow.record_review(manager, dict(plan=plan, snapshot_sha256="sha", stage="worker",
                                             reason="startup failed", approved=False), "review.json", True)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        restored = JITContextManager(store, task_id="T1", owner="w1")
        self.assertEqual(restored.resume()["status"], "resumed")
        workflow.bind(restored, approval)
        with self.assertRaises(ContextPolicyError):
            restored.update_state({"workflow": {"phase": "ready_for_review"}})
        with self.assertRaises(ValueError):
            workflow.bind(restored, dict(approval, plan=dict(plan, version="v2")))
        for compact in (False, True):
            active = JITContextManager(store, ContextSettings(compact_state=compact),
                                       task_id="T1", owner="w1")
            messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "x" * 15000}]
            assembly = active.before_request(messages, [], 1)
            projection = json.loads(assembly.messages[1]["content"].splitlines()[1])
            self.assertEqual(projection["workflow"]["phase"], "revising")
            self.assertEqual(projection["workflow"]["issues"], ["startup failed"])
            self.assertIn("AC01", projection["acceptance"][0])
            self.assertIn("externalized", assembly.messages[2]["content"])

    def test_a01_dynamic_substep_keeps_task_and_budget(self):
        manager, _ = make_manager(self)
        state = manager.state
        result = manager.update_state({"new_step": {"id": "S1.1", "objective": "确认账号状态字段"},
                                       "open_issues": ["缺少前置条件"]},
                                      expected_revision=state.revision)
        self.assertTrue(result["ok"])
        self.assertEqual(manager.state.task_id, "T1")
        self.assertEqual(manager.state.milestones[-1]["id"], "S1.1")
        self.assertEqual(manager.state.budget_ref, state.budget_ref)
        self.assertEqual(manager.state.revision, state.revision + 1)

    # A02 ---------------------------------------------------------------
    def test_a02_step_boundary_rebuilds_without_old_log(self):
        settings = ContextSettings(tool_preview_chars=4000)
        manager, _ = make_manager(self, settings=settings)
        saved = manager.memory.save("T1", info_type="tool_output", content="LOG " * 500,
                                    source_step="S1", content_ref="test.log", source_version="v1")
        manager.memory.pin("T1", saved["id"], expires_step="S1", reason="定位错误", step_id="S1")
        first = manager.before_request([{"role": "system", "content": "sys"},
                                        {"role": "user", "content": "修复登录"}], [], 1)
        self.assertTrue(any(saved["id"] in str(m.get("content")) for m in first.messages))
        state = manager.state
        manager.update_state({"next_action": "实现登录修复"}, expected_revision=state.revision)
        manager.store.replace_workset("T1", "S1", [])
        second = manager.before_request([{"role": "system", "content": "sys"},
                                         {"role": "user", "content": "修复登录"}], [], 2)
        self.assertFalse(any(saved["id"] in str(m.get("content")) for m in second.messages))
        self.assertTrue(any("不改变现有 API" in str(m.get("content")) for m in second.messages))
        loaded = manager.memory.load("T1", saved["id"], version="v1", level="L2")
        self.assertTrue(loaded["ok"] and "LOG" in loaded["content"])

    # A03 ---------------------------------------------------------------
    def test_a03_version_change_marks_old_evidence_stale(self):
        manager, _ = make_manager(self)
        v1 = manager.memory.save("T1", info_type="source", content="status = disabled",
                                 content_ref="account_status.py", source_version="v1")
        again = manager.memory.save("T1", info_type="source", content="status = disabled",
                                    content_ref="account_status.py", source_version="v1")
        self.assertTrue(again["deduped"])
        manager.add_dependency(src="D1", dst=v1["id"], relation="derived_from",
                               origin="model", reason="基于状态字段推断")
        v2 = manager.memory.save("T1", info_type="source", content="status = active",
                                 content_ref="account_status.py", source_version="v2")
        result = manager.invalidate_version(content_ref="account_status.py",
                                            old_version="v1", new_version="v2")
        self.assertIn(v1["id"], result["stale"])
        self.assertEqual(manager.memory.load("T1", v1["id"], level="L1")["status"], "stale")
        self.assertTrue(manager.memory.load("T1", v2["id"], level="L2")["ok"])
        self.assertEqual(manager.memory.load("T1", v1["id"], version="v2", level="L1")["code"],
                         "VERSION_CONFLICT")

    # A04 ---------------------------------------------------------------
    def test_a04_cycle_terminates_and_unrelated_node_survives(self):
        manager, _ = make_manager(self)
        a = manager.memory.save("T1", info_type="decision", content="a", source_version="v1")["id"]
        b = manager.memory.save("T1", info_type="decision", content="b", source_version="v1")["id"]
        other = manager.memory.save("T1", info_type="decision", content="c", source_version="v1")["id"]
        for src, dst in ((a, b), (b, a)):
            manager.graph.add(Dependency("T1", src, dst, "v1", "derived_from", "soft", "model", "cycle"))
        affected = manager.graph.propagate("T1", [a])
        self.assertLessEqual(len(affected), 2)
        self.assertEqual(len(affected), len(set(affected)))
        self.assertNotIn(other, affected)

    # A05 ---------------------------------------------------------------
    def test_a05_three_tool_calls_pair_and_expose_failure_preview(self):
        manager, _ = make_manager(self, settings=ContextSettings(tool_preview_chars=220))
        client = ReplayClient([[("run_command", {"command": "test"}),
                                ("read_file", {"path": "a"}), ("read_file", {"path": "b"})]])
        def execute(name, args):
            return json.dumps({"ok": True, "output": "FAIL: first failure\n" + "x" * 5000})

        result = run_tool_loop(client=client, system_prompt="sys", user_prompt="test", tools=[],
                               execute_tool=execute, max_steps=4, deadline=1e12,
                               context_manager=manager)
        replies = [m for m in result["messages"] if m["role"] == "tool"]
        self.assertEqual(len(replies), 3)
        self.assertEqual(len({m["tool_call_id"] for m in replies}), 3)
        self.assertTrue(result["tool_pairing"]["ok"])
        self.assertTrue(any("first failure" in m["content"] for m in replies))
        self.assertTrue(all("context_ref" in m["content"] for m in replies))

    # A06 ---------------------------------------------------------------
    def test_a06_explicit_block_and_step_split(self):
        manager, _ = make_manager(self, settings=ContextSettings(target_tokens=1024,
                                                                 soft_limit_tokens=512,
                                                                 reserve_tokens=256))
        saved = manager.memory.save("T1", info_type="tool_output", content="Z" * 16000,
                                    source_step="S1", source_version="v1")["id"]
        manager.memory.pin("T1", saved, expires_step="S9", reason="must keep", step_id="S1")
        degraded = manager.before_request([{"role": "system", "content": "sys"},
                                           {"role": "user", "content": "q"}], [], 1)
        self.assertTrue(degraded.degraded)
        # Fixed constraints are program-owned; if they alone overflow, stop sending.
        state = manager.state
        state.constraints = ["C" * 8000]
        self.assertTrue(manager.store.update_state(state, state.revision))
        with self.assertRaises(Exception) as caught:
            manager.before_request([{"role": "system", "content": "sys"},
                                    {"role": "user", "content": "q"}], [], 2)
        self.assertTrue(getattr(caught.exception, "metrics", {}).get("blocked"))
        split = manager.split_step(reason="single step too large", objective="只验证账号状态字段")
        self.assertTrue(split["ok"])

    # A07 ---------------------------------------------------------------
    def test_a07_midrun_readonly_instruction_stops_writes(self):
        manager, _ = make_manager(self)
        manager.store.append_instruction("T1", "mid-instruction", "现在只分析，不再修改", "user")
        client = ReplayClient([[("write_file", {"path": "x", "content": "bad"})]])
        result = run_tool_loop(client=client, system_prompt="sys", user_prompt="q", tools=[],
                               execute_tool=lambda name, args: '{"ok":true}', max_steps=3,
                               deadline=1e12, context_manager=manager)
        reply = next(m for m in result["messages"] if m["role"] == "tool")
        self.assertIn("SKIPPED", reply["content"])
        self.assertTrue(manager.state.readonly)
        again = manager.sync_instructions()
        self.assertEqual(again, [])

    # A08 ---------------------------------------------------------------
    def test_a08_model_cannot_escalate_or_cross_task_read(self):
        manager, store = make_manager(self)
        context = make_tool_context(manager)
        forbidden = UpdateTaskStateTool().execute(context, {
            "expected_revision": manager.state.revision,
            "delta": {"acceptance": ["模型自己改的验收"]},
        })
        self.assertFalse(forbidden.ok)
        self.assertEqual(manager.state.acceptance, ["已停用账号被拒绝", "正常账号仍可登录"])
        other, _ = make_manager(self, task_id="T2")
        saved = manager.memory.save("T1", info_type="source", content="secret-scope",
                                    source_version="v1")["id"]
        denied = MemoryLoadTool().execute(make_tool_context(other), {"id": saved, "level": "L2"})
        self.assertFalse(denied.ok)
        quota = MemoryPinTool().execute(context, {
            "id": saved, "expires_step": "S99", "reason": "permanent",
        })
        self.assertTrue(quota.ok or quota.code in ("QUOTA_EXCEEDED", "OK"))
        store.close()

    # A09 ---------------------------------------------------------------
    def test_a09_evidence_after_later_write_is_stale(self):
        manager, _ = make_manager(self)
        manager.step_complete(step_id="S1", revision=manager.state.revision,
                              artifact_refs=["a"], pending_checks=["test"])
        result = manager.finalize_step(
            verification={"status": "passed", "snapshot_sha256": "sha-before"},
            snapshot_sha256="sha-after",
        )
        self.assertEqual(result["status"], "stale")
        self.assertNotIn("S1", manager.state.completed_refs)

    # A10 ---------------------------------------------------------------
    def test_a10_unverified_reasons_and_readonly_acceptance(self):
        manager, _ = make_manager(self)
        manager.step_complete(step_id="S1", revision=manager.state.revision,
                              artifact_refs=[], pending_checks=["test"])
        missing = manager.finalize_step(verification=None, snapshot_sha256="sha")
        self.assertIn("reason", missing)
        manager.update_state({"next_action": "仅分析"}, expected_revision=manager.state.revision)
        manager.step_complete(step_id="S1", revision=manager.state.revision,
                              artifact_refs=["source-ref"], pending_checks=[])
        accepted = manager.finalize_step(
            verification={"status": "not_applicable", "reason": "read-only analysis with source evidence"},
            snapshot_sha256="sha",
        )
        self.assertEqual(accepted["status"], "completed")

    # A11 ---------------------------------------------------------------
    def test_a11_checkpoint_resume_lease_and_intent(self):
        manager, store = make_manager(self)
        cp = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="worktree:t",
                                     pending=[{"status": "pending", "name": "write"}])
        self.assertTrue(cp["ok"])
        resumed = manager.resume()
        self.assertEqual(resumed["status"], "needs_verification")
        self.assertTrue(store.record_event("dup", "T1", "test", {}))
        self.assertFalse(store.record_event("dup", "T1", "test", {}))
        other = JITContextManager(store, ContextSettings(), task_id="T1", owner="w2")
        self.assertIn(other.resume()["status"], ("lease_held", "resumed", "needs_verification"))
        self.assertTrue(store.record_intent("T1", "write-1", {"op": "write"}))
        self.assertFalse(store.record_intent("T1", "write-1", {"op": "write"}))

    # A12 ---------------------------------------------------------------
    def test_a12_task_worksets_are_isolated_and_ledger_is_shared(self):
        first, _ = make_manager(self, task_id="A")
        second, _ = make_manager(self, task_id="B")
        info = first.memory.save("A", info_type="source", content="same-name.py: v1",
                                 source_step="S1", source_version="v1")["id"]
        first.memory.pin("A", info, expires_step="S1", reason="local", step_id="S1")
        self.assertEqual(second.memory.search("B", query="same-name")["total"], 0)
        self.assertEqual(first.memory.search("A", query="same-name")["total"], 1)
        from tempfile import TemporaryDirectory as TD
        with TD() as directory:
            from super_agent.config import Config as C
            from super_agent.runtime.worker_budget import WorkerBudget

            ledger = Path(directory) / "budget.sqlite"
            config = C(executor_task_tokens=100000, executor_task_usd=10, executor_daily_usd=10,
                       executor_input_usd_per_million=0.3, executor_output_usd_per_million=1.2)
            one = WorkerBudget(ledger, "A", config)
            two = WorkerBudget(ledger, "B", config)
            one.reserve(1000, 100)
            two.reserve(1000, 100)
            self.assertEqual(two.snapshot()["task_tokens"], 1356)

    # A13 ---------------------------------------------------------------
    def test_a13_memory_candidate_requires_router_review(self):
        manager, store = make_manager(self)
        candidate = manager.submit_candidate(title="登录修复经验", content="验证码 [REDACTED] api_key=SECRET_SENTINEL",
                                             source_version="v1", evidence_refs=["snapshot:x"])
        self.assertEqual(candidate["status"], "pending_review")
        self.assertEqual(store.candidates(project="repo")[0]["status"], "pending_review")
        store.update_candidate_status(candidate["candidate_id"], "approved")
        self.assertEqual(store.candidates(status="approved", project="repo")[0]["status"], "approved")

    # A14 ---------------------------------------------------------------
    def test_a14_sqlite_migration_is_reentrant_and_postgres_ddl_compatible(self):
        with TemporaryDirectory(prefix="sa-old-db-") as directory:
            path = Path(directory) / "old.sqlite"
            store = Store(path)
            store.close()
            store = Store(path)
            try:
                self.assertGreaterEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 7)
                row = store.db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name LIKE 'ctx_%' AND type='table'"
                ).fetchone()[0]
                self.assertGreaterEqual(row, 9)
                with store.tx() as db:
                    self.assertEqual(migrate_context_schema(db, "sqlite"), SCHEMA_VERSION)
            finally:
                store.close()
        from super_agent.runtime.context.storage import _DDL
        joined = " ".join(_DDL)
        self.assertNotIn("AUTOINCREMENT", joined)
        self.assertIn("CREATE TABLE IF NOT EXISTS", joined)
        config = Config()
        self.assertFalse(config.context_management_enabled)

    @unittest.skipUnless(__import__("os").environ.get("SUPER_AGENT_TEST_POSTGRES_DSN"),
                         "set SUPER_AGENT_TEST_POSTGRES_DSN to run the live PostgreSQL check")
    def test_a14b_postgres_startup_migration_and_state(self):
        import os

        from super_agent.infrastructure.postgres_store import PostgresStore

        store = PostgresStore(os.environ["SUPER_AGENT_TEST_POSTGRES_DSN"])
        try:
            context = ContextStore(store)
            manager = JITContextManager(context, ContextSettings(), task_id="PG-TEST", owner="pg-worker")
            manager.start_task(task_id="PG-TEST", goal="postgres", constraints=["api"],
                               acceptance=["ok"], user_prompt="postgres smoke",
                               instruction_event_id="pg-smoke",
                               first_step={"id": "S1", "objective": "read"})
            self.assertEqual(manager.state.task_id, "PG-TEST")
            with store.tx() as db:
                self.assertEqual(migrate_context_schema(db, "postgresql"), SCHEMA_VERSION)
        finally:
            store.close()

    # A15 ---------------------------------------------------------------
    def test_a15_secrets_and_private_reasoning_stay_out_of_persistence(self):
        manager, store = make_manager(self)
        saved = manager.memory.save(
            "T1", info_type="tool_output", content="result api_key=SECRET_SENTINEL password=hunter22222",
            source_step="S1", source_version="v1")["id"]
        preview = manager.memory.tool_output("T1", name="run_command",
                                             output="token=SECRET_SENTINEL", step_id="S1")
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="worktree:x")
        manager.submit_candidate(title="reasoning test", content="reasoning_content: private chain of thought",
                                 source_version="v1", evidence_refs=[])
        persisted = json.dumps({
            "info": store.get_info(saved).to_dict(),
            "preview": preview,
            "checkpoint": store.get_checkpoint("T1").to_dict(),
            "candidates": store.candidates(),
        })
        self.assertNotIn("SECRET_SENTINEL", persisted)
        self.assertNotIn("hunter2", persisted)
        self.assertNotIn("private chain of thought", persisted)

    # A16 ---------------------------------------------------------------
    def test_a16_resume_at_step_35_without_replaying_history(self):
        manager, _ = make_manager(self, prompt="长任务：修复登录并保持接口兼容")
        state = manager.state
        state.completed_refs = [f"S{i}" for i in range(1, 35)]
        state.revision += 1
        self.assertTrue(manager.store.update_state(state, state.revision - 1))
        state = manager.state
        state.current_step = {"id": "S35", "objective": "验证最终快照", "requires": ["snapshot:34"],
                              "checks": ["login_regression"]}
        state.next_action = "运行回归并交付"
        state.revision += 1
        self.assertTrue(manager.store.update_state(state, state.revision - 1))
        manager.save_checkpoint(snapshot_sha256="sha34", snapshot_ref="snapshot:34")
        resumed = manager.resume(expected_snapshot_sha256="sha34")
        self.assertEqual(resumed["status"], "resumed")
        self.assertEqual(resumed["state"]["current_step"]["id"], "S35")
        self.assertEqual(len(resumed["state"]["completed_refs"]), 34)
        self.assertTrue(any("不改变现有 API" in str(value) for value in resumed["state"].values()))


if __name__ == "__main__":
    unittest.main()
