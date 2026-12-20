"""P2 controlled restore gate, read-only rebuild and budget settlement tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.config import ContextSettings  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.session_log import compare_requests  # noqa: E402
from super_agent.runtime.context.storage import ContextStore  # noqa: E402
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget  # noqa: E402


class P2RestoreTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-restore-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _manager(self, *, restore=True, task_id="T1", project="repo", owner="w1"):
        store = ContextStore.sqlite(self.root / f"ctx-{task_id}-{owner}-{int(restore)}.sqlite")
        self.addCleanup(store.close)
        settings = ContextSettings(enabled=True, session_log_enabled=True,
                                   shadow_rebuild_enabled=True, restore_enabled=restore)
        manager = JITContextManager(store, settings, task_id=task_id, project=project, owner=owner)
        manager.start_task(
            task_id=task_id, goal="restore gate", constraints=[], acceptance=["ok"],
            user_prompt="inspect", instruction_event_id=f"e-{task_id}",
            first_step={"id": "S1", "objective": "read", "requires": [], "checks": []},
        )
        return manager, store

    def _tools(self):
        return [{"type": "function", "function": {
            "name": "read_file", "parameters": {"type": "object"}}}]

    def _base(self):
        return [{"role": "system", "content": "rules"}, {"role": "user", "content": "inspect"}]

    def _checkpointed(self, **kwargs):
        manager, store = self._manager(**kwargs)
        tools = self._tools()
        asm = manager.before_request(self._base(), tools, 1)
        manager.record_assistant_reply("", [{"id": "c1", "name": "read_file", "arguments": '{"path":"a.py"}'}],
                                       request_id=str(asm.metrics["request_id"]))
        manager.record_tool(call_id="c1", name="read_file", args={"path": "a.py"},
                            result='{"ok":true,"content":"v1"}', step_id="S1")
        saved = manager.save_progress_checkpoint()
        self.assertTrue(saved["ok"], saved)
        return manager, store, tools

    # -- restore gate ----------------------------------------------------
    def test_restore_gate_requires_all_preconditions(self):
        manager, store, tools = self._checkpointed(restore=True)
        ok = manager.replay_rebuild(live_messages=None, expected_project="repo")
        self.assertEqual(ok["status"], "rebuilt")
        self.assertTrue(ok["restore_allowed"], ok.get("restore_block_reason"))
        # Explicit authorization callback can deny restore even when data matches.
        denied = manager.replay_rebuild(authorize=lambda task_id, checkpoint: False)
        self.assertFalse(denied["restore_allowed"])
        self.assertEqual(denied["restore_block_reason"], "unauthorized")
        # Request mismatch blocks restore (live differs from rebuilt).
        live = [dict(message) for message in ok["messages"]]
        live[2] = {**live[2], "content": "different user text"}
        mismatch = manager.replay_rebuild(live_messages=live, live_tools=tools)
        self.assertFalse(mismatch["request_match"])
        self.assertFalse(mismatch["restore_allowed"])
        self.assertEqual(mismatch["restore_block_reason"], "request_mismatch")
        # Tool schema drift is detected separately by the same comparator.
        drifted = json.loads(json.dumps(tools))
        drifted[0]["function"]["parameters"]["properties"] = {"path": {"type": "string"}}
        schema = compare_requests(ok["messages"], ok["messages"], drifted, ok["tools"])
        self.assertFalse(schema["matches"])
        self.assertEqual(schema["differences"][0]["reason"], "tool_schema_diff")
        # Restore switch off refuses restore even though the projection is rebuilt.
        off, _, _ = self._checkpointed(restore=False, task_id="T-off")
        off_result = off.replay_rebuild()
        self.assertEqual(off_result["status"], "rebuilt")
        self.assertFalse(off_result["restore_allowed"])
        self.assertEqual(off_result["restore_block_reason"], "restore_disabled")
        # Lease held by another owner blocks restore.
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="milliseconds")
        with store.tx() as db:
            db.execute("UPDATE ctx_task_states SET lease_owner='other-worker', lease_until=? "
                       "WHERE task_id='T1'", (future,))
        held = manager.replay_rebuild()
        self.assertFalse(held["restore_allowed"])
        self.assertEqual(held["restore_block_reason"], "lease_held")

    def test_unsettled_request_missing_result_pending_and_corrupt_refs_block_restore(self):
        manager, store, tools = self._checkpointed(restore=True)
        # Unresolved intent blocks rebuild before projection.
        manager.begin_side_effect(step_id="S1", tool="write_file",
                                  args={"path": "x.py", "content": "x"}, call_id="i1")
        unresolved = manager.replay_rebuild()
        self.assertEqual(unresolved["status"], "needs_verification")
        self.assertEqual(unresolved["reason"], "unresolved_intents")
        self.assertFalse(unresolved["restore_allowed"])
        manager.confirm_side_effect(
            manager.begin_side_effect(step_id="S1", tool="write_file",
                                      args={"path": "x.py", "content": "x"}, call_id="i1")["intent_key"],
            {"ok": True, "applied": True}, call_id="i1")
        # Trailing model_request without a persisted reply = unsettled request.
        manager.before_request(manager._base_messages or self._base(), tools, 2)
        unsettled = manager.replay_rebuild()
        self.assertEqual(unsettled["status"], "rebuilt")
        self.assertTrue(unsettled["unsettled_request"])
        self.assertFalse(unsettled["restore_allowed"])
        self.assertEqual(unsettled["restore_block_reason"], "unsettled_request")
        # Pending checkpoint entries block restore.
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref",
                                pending=[{"status": "unverified", "tool": "write_file"}])
        pending = manager.replay_rebuild()
        self.assertFalse(pending["restore_allowed"])
        self.assertEqual(pending["restore_block_reason"], "checkpoint_pending")
        # Missing tool result in later events blocks rebuild/restore.
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref", pending=[])
        manager.record_assistant_reply("", [{"id": "m9", "name": "write_file", "arguments": "{}"}])
        broken = manager.replay_rebuild()
        self.assertEqual(broken["status"], "needs_verification")
        self.assertEqual(broken["reason"], "missing_tool_result")
        self.assertFalse(broken["restore_allowed"])
        # Artifact kind mismatch is reported as corrupt protocol artifact.
        manager2, store2, _ = self._checkpointed(restore=True, task_id="T-kind")
        cp = store2.get_checkpoint("T-kind")
        with store2.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET tools_ref=? WHERE task_id='T-kind'", (cp.base_ref,))
        corrupt = manager2.replay_rebuild()
        self.assertEqual(corrupt["status"], "needs_verification")
        self.assertEqual(corrupt["reason"], "checkpoint_tools_artifact_corrupt")

    def test_reset_boundary_is_explicit_and_shadow_reports_it(self):
        manager, store, tools = self._checkpointed(restore=True)
        reset = manager.save_reset_checkpoint()
        self.assertTrue(reset["ok"])
        result = manager.replay_rebuild()
        self.assertEqual(result["status"], "no_checkpoint")
        self.assertEqual(result["reason"], "reset_checkpoint")
        self.assertFalse(result["restore_allowed"])
        entry = manager.shadow_compare(result.get("messages") or self._base(), tools,
                                       request_id="req-reset", turn=2)
        self.assertEqual(entry["status"], "uncomparable")
        self.assertEqual(entry["reason"], "reset_checkpoint")
        self.assertEqual(manager.shadow_stats["uncomparable_reasons"], {"reset_checkpoint": 1})

    # -- read-only rebuild ----------------------------------------------
    def test_replay_rebuild_writes_nothing_and_does_not_call_model_or_tools(self):
        manager, store, tools = self._checkpointed(restore=True)

        def counts():
            with store.tx(write=False) as db:
                return {
                    table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("ctx_session_entries", "ctx_instructions", "ctx_checkpoints",
                                  "ctx_artifacts", "ctx_events", "ctx_info", "ctx_intents")
                }

        before = counts()
        cursor_before = manager.store.get_checkpoint("T1").cursor
        with patch("super_agent.runtime.model_worker.run_tool_loop",
                   side_effect=AssertionError("rebuild must not call a model")), \
                patch("super_agent.runtime.worker_budget.WorkerBudget.reserve",
                      side_effect=AssertionError("rebuild must not reserve budget")):
            result = manager.replay_rebuild(live_messages=None, live_tools=tools)
        self.assertEqual(result["status"], "rebuilt")
        self.assertEqual(counts(), before)
        self.assertEqual(store.get_checkpoint("T1").cursor, cursor_before)
        self.assertTrue(result["restore_allowed"])

    # -- budget ----------------------------------------------------------
    def test_budget_unknown_usage_duplicate_settlement_and_conservative_reservation(self):
        config = Config(
            repository="example/demo", allowed_actors=("local-user",),
            executor_task_tokens=100000, executor_task_usd=10.0, executor_daily_usd=100.0,
            executor_input_usd_per_million=1.0, executor_output_usd_per_million=2.0,
        )
        budget = WorkerBudget(self.root / "budget.sqlite", "T-budget", config)
        # Unknown usage keeps the full conservative reservation pending.
        lost = budget.reserve(1000, 500)
        budget.settle(lost, None)
        budget.settle(lost, {})
        snap = budget.snapshot()
        self.assertEqual(snap["unconfirmed_requests"], 1)
        self.assertEqual(snap["task_tokens"], 1000 + 256 + 500)
        # A second settlement of the same reservation is a no-op.
        budget.settle(lost, {"prompt_tokens": 100, "completion_tokens": 10})
        self.assertEqual(budget.snapshot()["unconfirmed_requests"], 0)
        after_settle = budget.snapshot()["task_tokens"]
        budget.settle(lost, {"prompt_tokens": 9999, "completion_tokens": 9999})
        self.assertEqual(budget.snapshot()["task_tokens"], after_settle)
        # Two in-flight reservations settle independently, never double counted.
        first = budget.reserve(500, 100)
        second = budget.reserve(500, 100)
        budget.settle(first, {"prompt_tokens": 60, "completion_tokens": 5})
        budget.settle(second, {"prompt_tokens": 70, "completion_tokens": 6})
        snap = budget.snapshot()
        self.assertEqual(snap["unconfirmed_requests"], 0)
        self.assertEqual(snap["task_tokens"], after_settle + 65 + 76)
        # Over-limit reservation is rejected before any request is sent.
        tight = Config(
            repository="example/demo", allowed_actors=("local-user",),
            executor_task_tokens=1000, executor_task_usd=10.0, executor_daily_usd=100.0,
            executor_input_usd_per_million=1.0, executor_output_usd_per_million=2.0,
        )
        small = WorkerBudget(self.root / "tight.sqlite", "T-tight", tight)
        with self.assertRaises(BudgetExceeded):
            small.reserve(900, 500)


if __name__ == "__main__":
    unittest.main()
