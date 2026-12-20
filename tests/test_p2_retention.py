"""P2-6: retention/prune, task isolation and rollback switch regressions."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore

import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402


class RetentionAndIsolationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = short_temporary_directory("sa-p2-retention-")
        self.addCleanup(cleanup_temporary_directory, self._tmp)
        self.root = Path(self._tmp.name)
        self.store = ContextStore.sqlite(self.root / "context.sqlite")
        self.addCleanup(self.store.close)
        self.settings = ContextSettings(
            target_tokens=6000, soft_limit_tokens=4000, reserve_tokens=256,
            tool_preview_chars=400, session_log_enabled=True,
            shadow_rebuild_enabled=True, session_retention_seconds=0,
        )

    def manager(self, task: str, project: str) -> JITContextManager:
        return JITContextManager(self.store, self.settings, task_id=task,
                                 project=project, owner=f"w-{task}")

    def start(self, manager: JITContextManager, task: str, name: str):
        manager.start_task(
            task_id=task, goal=name, constraints=["keep evidence"],
            acceptance=["done"], user_prompt=name, instruction_event_id=f"{task}:start",
            milestones=[{"id": "S1", "objective": name, "status": "in_progress"}],
            first_step={"id": "S1", "objective": name, "checks": []},
        )

    def test_prune_keeps_entries_at_and_after_active_checkpoint(self):
        manager = self.manager("T-keep", "example/demo")
        self.start(manager, "T-keep", "keep checkpoint boundary")
        body = json.dumps({"ok": True, "text": "checkpoint evidence"})
        manager.record_assistant_reply("", [{"id": "c1", "name": "read_file",
                                             "arguments": json.dumps({"path": "a.txt"})}],
                                       step_id="S1")
        manager.record_tool(call_id="c1", name="read_file", args={"path": "a.txt"},
                            result=body, step_id="S1")
        checkpoint = manager.save_progress_checkpoint()
        self.assertTrue(checkpoint.get("ok"), checkpoint)
        with self.store.tx(write=False) as db:
            boundary = int(db.execute(
                "SELECT last_seq FROM ctx_checkpoints WHERE task_id=?", ("T-keep",)
            ).fetchone()[0])
        manager.prune_session_log(before_seq=boundary + 100)
        with self.store.tx(write=False) as db:
            seqs = [int(row["seq"]) for row in db.execute(
                "SELECT seq FROM ctx_session_entries WHERE task_id=? ORDER BY seq", ("T-keep",))]
        self.assertTrue(seqs, "checkpoint cursor and later entries must survive")
        self.assertGreaterEqual(min(seqs), boundary)

    def test_cross_task_cleanup_and_unauthorized_reference_are_scoped(self):
        first = self.manager("T-a", "example/demo")
        second = self.manager("T-b", "example/other")
        self.start(first, "T-a", "first task")
        self.start(second, "T-b", "second task")
        body = json.dumps({"ok": True, "text": "task A evidence"})
        first.record_assistant_reply("", [{"id": "c1", "name": "read_file",
                                           "arguments": json.dumps({"path": "a.txt"})}],
                                     step_id="S1")
        info_id = first.record_tool(call_id="c1", name="read_file", args={"path": "a.txt"},
                                    result=body, step_id="S1")["info_id"]
        first.save_progress_checkpoint()
        second.save_progress_checkpoint()
        loaded = self.store.get_artifact(info_id, task_id="T-b", expected_project="example/other")
        self.assertFalse(loaded.get("ok"))
        self.assertIn(loaded.get("reason"), ("artifact_missing", "artifact_foreign_project",
                                              "artifact_foreign_task"))

    def test_rollback_restore_switch_does_not_expose_old_history(self):
        manager = self.manager("T-rollback", "example/demo")
        self.start(manager, "T-rollback", "rollback does not leak")
        manager.record_assistant_reply("", [{"id": "c1", "name": "read_file",
                                             "arguments": json.dumps({"path": "a.txt"})}],
                                       step_id="S1")
        manager.record_tool(call_id="c1", name="read_file", args={"path": "a.txt"},
                            result=json.dumps({"ok": True, "text": "SECRET_SENTINEL"}),
                            step_id="S1")
        manager.save_progress_checkpoint()
        reset = manager.save_reset_checkpoint()
        self.assertTrue(reset.get("ok"), reset)
        off_settings = ContextSettings(
            target_tokens=6000, soft_limit_tokens=4000, reserve_tokens=256,
            tool_preview_chars=400, session_log_enabled=True,
            shadow_rebuild_enabled=True, restore_enabled=False,
            session_retention_seconds=0,
        )
        replay = JITContextManager(self.store, off_settings, task_id="T-rollback",
                                   project="example/demo", owner="w-rollback")
        rebuilt = replay.replay_rebuild(expected_project="example/demo")
        self.assertEqual(rebuilt.get("status"), "no_checkpoint")
        self.assertFalse(rebuilt.get("restore_allowed"))
        self.assertNotIn("SECRET_SENTINEL", json.dumps(rebuilt, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
