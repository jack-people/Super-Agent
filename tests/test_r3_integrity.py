"""R3 data-integrity regressions: task-scoped evidence, hard dependencies and project memory attribution."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.application.projects import ProjectService
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.models import Dependency, MemoryCandidate
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.context.working_set import verify_tool_pairing


def _manager(store: ContextStore, task_id: str, owner: str = "w1") -> JITContextManager:
    manager = JITContextManager(store, ContextSettings(), task_id=task_id, project="repo", owner=owner)
    manager.start_task(
        task_id=task_id, goal="修复登录问题", constraints=["不改变 API"], acceptance=["已停用账号被拒绝"],
        user_prompt="修复登录问题", instruction_event_id=f"e-{task_id}",
        first_step={"id": "S1", "objective": "读取账号状态定义", "requires": [], "checks": []},
    )
    return manager


class R3IntegrityTests(unittest.TestCase):
    def _store(self) -> ContextStore:
        tmp = TemporaryDirectory(prefix="sa-r3-")
        self.addCleanup(tmp.cleanup)
        store = ContextStore.sqlite(Path(tmp.name) / "context.sqlite")
        self.addCleanup(store.close)
        return store

    def test_identical_body_in_two_tasks_gets_independent_instances(self):
        store = self._store()
        first = _manager(store, "T1")
        second = _manager(store, "T2", owner="w2")
        for info_type in ("decision", "user_context"):
            a = first.memory.save("T1", info_type=info_type, content="status field gates login",
                                  source_version="v1")
            b = second.memory.save("T2", info_type=info_type, content="status field gates login",
                                   source_version="v1")
            self.assertNotEqual(a["id"], b["id"])
            self.assertFalse(a["deduped"])
            self.assertFalse(b["deduped"])
            self.assertTrue(first.memory.load("T1", a["id"], level="L1")["ok"])
            self.assertTrue(second.memory.load("T2", b["id"], level="L1")["ok"])
            self.assertEqual(second.memory.load("T2", a["id"], level="L1")["code"], "PERMISSION_DENIED")
            self.assertEqual(first.memory.load("T1", b["id"], level="L1")["code"], "PERMISSION_DENIED")
        # Same task still deduplicates its own repeated save.
        again = first.memory.save("T1", info_type="decision", content="status field gates login",
                                   source_version="v1")
        self.assertTrue(again["deduped"])
        # Identical bodies under different info types stay separate instances.
        observation = first.memory.save("T1", info_type="file_observation", content="status field gates login",
                                        content_ref="app.py", source_version="v1")
        self.assertNotEqual(observation["id"], first.memory.save(
            "T1", info_type="decision", content="status field gates login", source_version="v1")["id"])

    def test_same_epoch_and_call_id_in_two_tasks_is_not_a_duplicate(self):
        store = self._store()
        first = _manager(store, "T1")
        second = _manager(store, "T2", owner="w2")
        one = first.record_tool(call_id="call_1", name="read_file", args={"path": "a.py"},
                                result='{"ok": true, "output": "task one"}', step_id="S1")
        two = second.record_tool(call_id="call_1", name="read_file", args={"path": "a.py"},
                                 result='{"ok": true, "output": "task one"}', step_id="S1")
        self.assertFalse(one.get("duplicate"))
        self.assertFalse(two.get("duplicate"))
        self.assertTrue(two.get("info_id"))
        self.assertEqual(second.memory.load("T2", two["info_id"], level="L2")["content"],
                         '{"ok": true, "output": "task one"}')
        # Within the same task/epoch the retry is still deduplicated and resolves to the original id.
        repeat = first.record_tool(call_id="call_1", name="read_file", args={"path": "a.py"},
                                   result='{"ok": true, "output": "task one"}', step_id="S1")
        self.assertTrue(repeat.get("duplicate"))
        self.assertEqual(repeat.get("info_id"), one["info_id"])

    def test_failed_body_write_does_not_poison_dedupe(self):
        store = self._store()
        manager = _manager(store, "T1")
        original = manager.memory.tool_output
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated storage failure")
            return original(*args, **kwargs)

        manager.memory.tool_output = flaky
        with self.assertRaises(RuntimeError):
            manager.record_tool(call_id="call_x", name="read_file", args={"path": "a.py"},
                                result='{"ok": true}', step_id="S1")
        retried = manager.record_tool(call_id="call_x", name="read_file", args={"path": "a.py"},
                                      result='{"ok": true}', step_id="S1")
        self.assertFalse(retried.get("duplicate"))
        self.assertTrue(retried.get("info_id"))
        self.assertEqual(manager.memory.load("T1", retried["info_id"], level="L2")["status"], "valid")

    def test_memory_load_copy_is_invalidated_with_its_root_source(self):
        store = self._store()
        manager = _manager(store, "T1")
        original = manager.memory.save("T1", info_type="file_observation", content="status = disabled",
                                       content_ref="app.py", source_version="v1")
        loaded = manager.record_tool(
            call_id="load_1", name="memory_load", args={"id": original["id"]},
            result=json.dumps({"ok": True, "id": original["id"], "version": "v1",
                               "status": "valid", "content": "status = disabled"}),
            step_id="S1")
        invalidated = manager.invalidate_version(content_ref="app.py", old_version="v1", new_version="v2")
        self.assertIn(original["id"], invalidated["stale"])
        self.assertIn(loaded["info_id"], invalidated["stale"])
        self.assertEqual(manager.memory.load("T1", loaded["info_id"], level="L2")["status"], "stale")

    def test_missing_hard_dependency_blocks_assembly(self):
        store = self._store()
        manager = _manager(store, "T1")
        manager.graph.add(Dependency("T1", "S1", "tool_output-missing", "v1", "requires", "hard",
                                     "model", "step requires missing evidence"))
        with self.assertRaises(Exception) as caught:
            manager.before_request([{"role": "system", "content": "sys"},
                                    {"role": "user", "content": "go"}], [], 1)
        metrics = getattr(caught.exception, "metrics", {})
        self.assertTrue(metrics.get("blocked"))
        self.assertEqual(metrics.get("reason_code"), "HARD_DEPENDENCY_UNAVAILABLE")

    def test_stale_hard_dependency_refreshes_to_newer_valid_version(self):
        store = self._store()
        manager = _manager(store, "T1")
        v1 = manager.memory.save("T1", info_type="file_observation", content="status = disabled",
                                 content_ref="app.py", source_version="v1")
        manager.graph.add(Dependency("T1", "S1", v1["id"], "v1", "requires", "hard",
                                     "model", "step requires file evidence"))
        v2 = manager.memory.save("T1", info_type="file_observation", content="status = active",
                                 content_ref="app.py", source_version="v2")
        manager.invalidate_version(content_ref="app.py", old_version="v1", new_version="v2")
        assembly = manager.before_request([{"role": "system", "content": "sys"},
                                           {"role": "user", "content": "go"}], [], 1)
        text = "\n".join(str(m.get("content") or "") for m in assembly.messages)
        self.assertIn(f"REFERENCE {v2['id']}@v2", text)
        self.assertNotIn(f"REFERENCE {v1['id']}@v1", text)
        self.assertIn(f"hard_dependency_refreshed:{v1['id']}->{v2['id']}",
                      assembly.metrics.get("degradation_actions") or [])

    def test_interleaved_system_message_is_not_silently_dropped(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "system", "content": "inserted notice"},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ]
        pairing = verify_tool_pairing(messages)
        self.assertFalse(pairing["ok"])
        self.assertTrue(pairing["structural"])
        store = self._store()
        manager = _manager(store, "T1")
        with self.assertRaises(Exception) as caught:
            manager.before_request(messages, [], 1)
        self.assertEqual(getattr(caught.exception, "metrics", {}).get("reason_code"),
                         "TOOL_PROTOCOL_BROKEN")


class R3ProjectAttributionTests(unittest.TestCase):
    def test_ticket_summary_and_context_candidate_keep_project_scope(self):
        temp = TemporaryDirectory(prefix="sa-r3-proj-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = Config(
            repository="example/demo",
            allowed_actors=("u1",),
            workers=1,
            workspace_mode="isolated",
            managed_workspace_root=str(root / "managed"),
            executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
            memory_enabled=True,
            context_management_enabled=True,
            step_delay=0,
        )
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        service = ProjectService(app.store, cfg, root / "state")
        project = service.create_managed_project(
            repository="example/demo", owner="u1", source="manual", display_name="Scoped Project",
            request_id="req-r3-project",
        )
        result = app.engine.receive({
            "source": "manual", "external_id": "r3-msg-1", "repository": "example/demo",
            "actor": "u1", "kind": "comment", "text": "修复登录缺陷并补充测试", "addressed": True,
            "thread_key": "web:r3-scoped", "project_id": project["id"],
        })
        self.assertEqual(result["decision"], "accepted")
        task_id = result["task_id"]
        assignment = app.engine.claim(worker_id="w-r3")
        app.workers.execute(assignment)
        rows = app.store.db.execute(
            "SELECT id,project_id,status FROM memory_entries WHERE source_ticket_id=?", (task_id,)
        ).fetchall()
        self.assertTrue(rows)
        entry_id = rows[0]["id"]
        self.assertEqual(rows[0]["project_id"], project["id"])
        approved = app.memory.approve(entry_id)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["project_id"], project["id"])
        recalled = app.memory.recall("example/demo", "模拟流程 登录 缺陷", project_id=project["id"])
        self.assertIsNotNone(recalled)
        self.assertTrue(any(m["id"] == entry_id for m in recalled["memories"]))

        app.context_store.save_candidate(MemoryCandidate(
            candidate_id="cand-r3-project", task_id=task_id, project="example/demo",
            title="登录修复经验", content="停用账号必须被拒绝，补充了对应测试。",
            source_version="v1", evidence_refs=["info:x"], status="pending_review"))
        promoted = app.memory.approve("cand-r3-project")
        self.assertTrue(promoted["promoted_from_context_candidate"])
        self.assertEqual(promoted["project_id"], project["id"])


if __name__ == "__main__":
    unittest.main()
