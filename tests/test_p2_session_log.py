"""P2 session log, protocol pairing, digest discrimination and rebuild boundary tests."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

from super_agent.config import Config, UserError  # noqa: E402
from super_agent.runtime.context.config import ContextSettings  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.session_log import (  # noqa: E402
    SessionLog, compare_requests, visible_digest, visible_digest_legacy,
)
from super_agent.runtime.context.storage import ContextStore  # noqa: E402


class P2SessionLogTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-log-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _manager(self, *, task_id="T1", project="repo", owner="w1", store=None, **overrides):
        settings = ContextSettings(**{"session_log_enabled": True, **overrides})
        if store is None:
            store = ContextStore.sqlite(self.root / f"ctx-{task_id}-{owner}.sqlite")
            self.addCleanup(store.close)
        manager = JITContextManager(store, settings, task_id=task_id, project=project, owner=owner)
        manager.start_task(
            task_id=task_id, goal="persist visible history", constraints=[],
            acceptance=["rebuild matches"], user_prompt="inspect the file",
            instruction_event_id=f"e-{task_id}",
            first_step={"id": "S1", "objective": "read", "requires": [], "checks": []},
        )
        return manager, store

    def _tools(self):
        return [{"type": "function", "function": {
            "name": "read_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]

    def _base(self):
        return [{"role": "system", "content": "rules"}, {"role": "user", "content": "inspect the file"}]

    # -- A04: digest discrimination -------------------------------------
    def test_a04_digest_discriminates_arguments_call_ids_mapping_and_tools(self):
        def convo(args='{"path":"a.py"}', call_id="call-1", tool_call_id="call-1", name="read_file"):
            return [
                {"role": "system", "content": "rules"},
                {"role": "user", "content": "inspect"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function",
                     "function": {"name": name, "arguments": args}}]},
                {"role": "tool", "tool_call_id": tool_call_id, "content": "identical body"},
            ]

        base = convo()
        self.assertNotEqual(visible_digest(base), visible_digest(convo(args='{"path":"b.py"}')))
        self.assertNotEqual(visible_digest(base), visible_digest(convo(call_id="call-2", tool_call_id="call-2")))
        self.assertNotEqual(visible_digest(base), visible_digest(convo(tool_call_id="call-9")))
        self.assertNotEqual(visible_digest(base), visible_digest(convo(name="write_file")))
        # Legacy v2 digest only covers role/content; it cannot see protocol fields.
        self.assertEqual(visible_digest_legacy(base), visible_digest_legacy(convo(args='{"path":"b.py"}')))
        # Only non-semantic formatting is normalized (JSON key order / whitespace).
        self.assertEqual(visible_digest(base), visible_digest(convo(args='{ "path" : "a.py" }')))
        # Private reasoning is explicitly ignored (never persisted).
        with_reasoning = [dict(message) for message in base]
        with_reasoning[2] = {**with_reasoning[2], "reasoning_content": "private chain"}
        self.assertEqual(visible_digest(base), visible_digest(with_reasoning))
        # Tool schema / permission differences are detected by compare_requests.
        live_tools = self._tools()
        rebuilt_tools = json.loads(json.dumps(live_tools))
        rebuilt_tools[0]["function"]["parameters"]["properties"]["path"]["readOnly"] = True
        comparison = compare_requests(base, base, live_tools, rebuilt_tools)
        self.assertFalse(comparison["matches"])
        self.assertEqual(comparison["differences"][0]["reason"], "tool_schema_diff")
        self.assertEqual(comparison["ignored_fields"], ["reasoning_content"])
        self.assertTrue(any("canonicalize JSON" in item for item in comparison["normalization"]))
        mismatch = compare_requests(base, convo(args='{"path":"b.py"}'), live_tools, live_tools)
        self.assertFalse(mismatch["matches"])
        self.assertEqual(mismatch["differences"][0]["path"], "messages[2].tool_calls")

    # -- A03: complete groups, notices and pairing -----------------------
    def test_a03_no_content_multi_call_mixed_results_plain_text_and_notice(self):
        manager, _ = self._manager()
        tools = self._tools()
        assembly = manager.before_request(self._base(), tools, 1)
        self.assertTrue(assembly.messages)
        manager.record_assistant_reply(
            "", [{"id": "c1", "name": "read_file", "arguments": '{"path":"a.py"}'},
                 {"id": "c2", "name": "write_file", "arguments": '{"path":"b.py","content":"x"}'}])
        manager.record_tool(call_id="c1", name="read_file", args={"path": "a.py"},
                            result=json.dumps({"ok": True, "content": "v1"}), step_id="S1")
        manager.record_tool(call_id="c2", name="write_file", args={"path": "b.py", "content": "x"},
                            result=json.dumps({"ok": False, "error": "denied"}), step_id="S1")
        manager.before_request(self._base(), tools, 2)
        manager.record_assistant_reply("all done", [])
        manager.record_notice("user", "reply was truncated; continue")
        saved = manager.save_progress_checkpoint()
        self.assertTrue(saved["ok"], saved)
        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["status"], "rebuilt", rebuilt)
        self.assertEqual([m["role"] for m in rebuilt["messages"]],
                         ["assistant", "tool", "tool", "assistant", "user"])
        self.assertEqual(rebuilt["messages"][0]["content"], "")
        self.assertEqual(len(rebuilt["messages"][0]["tool_calls"]), 2)
        self.assertEqual(rebuilt["protocol"]["paired_calls"], 2)
        self.assertEqual(rebuilt["protocol"]["missing_results"], 0)
        self.assertTrue(rebuilt["protocol"]["ok"])

    def test_a03_pairing_failures_report_stable_reasons(self):
        manager, store = self._manager()
        manager.before_request(self._base(), self._tools(), 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        log = manager.session_log
        assert log is not None
        # Missing result: assistant calls two tools, only one result persisted.
        manager.record_assistant_reply(
            "", [{"id": "m1", "name": "read_file", "arguments": "{}"},
                 {"id": "m2", "name": "write_file", "arguments": '{"path":"a.py"}'}])
        manager.record_tool(call_id="m1", name="read_file", args={}, result='{"ok":true}', step_id="S1")
        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["reason"], "missing_tool_result")
        self.assertEqual([item["id"] for item in rebuilt["missing_calls"]], ["m2"])
        self.assertEqual(rebuilt["missing_calls"][0]["risk"], "side_effect")
        self.assertFalse(rebuilt["protocol"]["ok"])
        # Complete the group so later cases start from a consistent projection.
        manager.record_tool(call_id="m2", name="write_file", args={"path": "a.py"},
                            result='{"ok":true}', step_id="S1")
        # Duplicate result for an already answered call id.
        log.append("T1", event_id="dup-result", kind="tool_result",
                   payload={"call_id": "m1", "message_content": "{}"}, correlation_id="m1", project="repo")
        self.assertEqual(manager.shadow_rebuild()["reason"], "duplicate_tool_result")
        with store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE event_id='dup-result'")
        # Orphan result without an assistant tool call.
        log.append("T1", event_id="orphan-result", kind="tool_result",
                   payload={"call_id": "zzz", "message_content": "{}"}, correlation_id="zzz", project="repo")
        self.assertEqual(manager.shadow_rebuild()["reason"], "unpaired_tool_result")
        with store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE event_id='orphan-result'")
        # Duplicate tool call id reused by a later assistant message.
        log.append("T1", event_id="dup-call", kind="assistant_message",
                   payload={"visible_text": "", "tool_calls": [
                       {"id": "m1", "name": "read_file", "arguments": "{}"}]},
                   correlation_id="turn-2", project="repo")
        self.assertEqual(manager.shadow_rebuild()["reason"], "duplicate_tool_call_id")

    def test_a03_corrupt_sensitive_sequence_gap_and_bound_reasons(self):
        manager, store = self._manager()
        manager.before_request(self._base(), self._tools(), 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        manager.record_assistant_reply("", [{"id": "s1", "name": "read_file", "arguments": "{}"}])
        manager.record_tool(call_id="s1", name="read_file", args={},
                            result='{"ok":true,"content":"body"}', step_id="S1")
        self.assertEqual(manager.shadow_rebuild()["status"], "rebuilt")
        log = manager.session_log
        assert log is not None
        # Sensitive payload is redacted before write and blocks replay.
        log.append("T1", event_id="secret", kind="tool_result",
                   payload={"call_id": "s2", "message_content": "api_key=SYNTH_SECRET_MARKER_77"},
                   correlation_id="s2", sensitive=True, project="repo")
        entry = [item for item in log.entries("T1") if item["event_id"] == "secret"][0]
        self.assertNotIn("SYNTH_SECRET_MARKER_77", json.dumps(entry))
        self.assertFalse(entry["replayable"])
        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["reason"], "sensitive_payload_not_replayable")
        # Corrupt payload.
        with store.tx() as db:
            db.execute("UPDATE ctx_session_entries SET payload_json='{' WHERE event_id='secret'")
        self.assertEqual(manager.shadow_rebuild()["reason"], "corrupt_payload")
        # Sequence gap: remove a middle entry after the checkpoint boundary.
        with store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE event_id='secret'")
        gap_manager, gap_store = self._manager(task_id="T-gap")
        gap_manager.before_request(self._base(), self._tools(), 1)
        gap_manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        gap_log = gap_manager.session_log
        assert gap_log is not None
        gap_log.append("T-gap", event_id="gap-a", kind="visible_note",
                       payload={"text": "a"}, project="repo")
        gap_log.append("T-gap", event_id="gap-b", kind="visible_note",
                       payload={"text": "b"}, project="repo")
        with gap_store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE event_id='gap-a'")
        self.assertEqual(gap_manager.shadow_rebuild()["reason"], "sequence_gap")
        # Rebuild bound.
        manager2, _ = self._manager(task_id="T-bound")
        manager2.before_request(self._base(), self._tools(), 1)
        manager2.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        manager2.record_assistant_reply("", [{"id": "b1", "name": "read_file", "arguments": "{}"}])
        manager2.record_tool(call_id="b1", name="read_file", args={}, result='{"ok":true}', step_id="S1")
        bounded = manager2.session_log.rebuild("T-bound", expected_project="repo", max_entries=1)
        self.assertEqual(bounded["reason"], "rebuild_bound_exceeded")

    # -- A05: checkpoint boundary ---------------------------------------
    def test_a05_newest_checkpoint_plus_later_events_equals_live_request(self):
        manager, store = self._manager(shadow_rebuild_enabled=True)
        tools = self._tools()
        asm1 = manager.before_request(self._base(), tools, 1)
        messages = list(asm1.messages)
        manager.record_assistant_reply("", [{"id": "r1", "name": "read_file", "arguments": '{"path":"a.py"}'}],
                                       request_id=str(asm1.metrics["request_id"]))
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "r1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}]})
        result1 = json.dumps({"ok": True, "content": "v1"})
        manager.record_tool(call_id="r1", name="read_file", args={"path": "a.py"}, result=result1, step_id="S1")
        messages.append({"role": "tool", "tool_call_id": "r1", "content": result1})
        checkpoint = manager.save_progress_checkpoint()
        self.assertTrue(checkpoint["ok"], checkpoint)
        seq_at_checkpoint = store.get_checkpoint("T1").last_seq
        self.assertGreater(seq_at_checkpoint, 0)
        # Request 2 happens after the checkpoint with only later events recorded.
        asm2 = manager.before_request(messages, tools, 2)
        live2 = list(asm2.messages)
        manager.record_assistant_reply("", [{"id": "r2", "name": "write_file", "arguments": '{"path":"a.py"}'}],
                                       request_id=str(asm2.metrics["request_id"]))
        live2.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "r2", "type": "function", "function": {"name": "write_file", "arguments": '{"path":"a.py"}'}}]})
        result2 = json.dumps({"ok": True, "written": "a.py"})
        manager.record_tool(call_id="r2", name="write_file", args={"path": "a.py"}, result=result2, step_id="S1")
        live2.append({"role": "tool", "tool_call_id": "r2", "content": result2})
        asm3 = manager.before_request(live2, tools, 3)
        # Rebuild reads the newest checkpoint (history artifact) plus later events only.
        entry = manager.shadow_compare(asm3.messages, tools, request_id="req-3", turn=3)
        self.assertEqual(entry["status"], "matched", entry)
        self.assertEqual(entry["checkpoint_seq"], seq_at_checkpoint)
        # 4 visible events (assistant+result for r2) plus request metadata after checkpoint.
        self.assertEqual(entry["entries_read"], 6)
        replay = manager.replay_rebuild(live_messages=asm3.messages, live_tools=tools, request_id="req-3")
        self.assertTrue(replay["request_match"])
        self.assertEqual(replay["history_count"], 2)
        self.assertEqual(replay["comparison"]["ignored_fields"], ["reasoning_content"])
        self.assertEqual(replay["status"], "rebuilt")

    def test_a02_shadow_stats_denominator_and_failure_isolation(self):
        manager, store = self._manager(shadow_rebuild_enabled=True)
        tools = self._tools()
        asm1 = manager.before_request(self._base(), tools, 1)
        entry = manager.shadow_compare(asm1.messages, tools, request_id="q1", turn=1)
        self.assertEqual(entry["reason"], "no_checkpoint")
        self.assertEqual(manager.shadow_stats["main_requests"], 1)
        self.assertEqual(manager.shadow_stats["skipped_no_checkpoint"], 1)
        self.assertEqual(manager.shadow_stats["compared"], 0)
        manager.record_assistant_reply("", [{"id": "k1", "name": "read_file", "arguments": "{}"}])
        manager.record_tool(call_id="k1", name="read_file", args={}, result='{"ok":true}', step_id="S1")
        manager.save_progress_checkpoint()
        live = asm1.messages + [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "k1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "k1", "content": '{"ok":true}'}]
        asm2 = manager.before_request(live, tools, 2)
        entry2 = manager.shadow_compare(asm2.messages, tools, request_id="q2", turn=2)
        self.assertEqual(entry2["status"], "matched", entry2)
        # Shadow failure never raises or changes the main result.
        with patch.object(manager, "replay_rebuild", side_effect=RuntimeError("boom")):
            failed = manager.shadow_compare(asm2.messages, tools, request_id="q3", turn=3)
        self.assertEqual(failed["status"], "error")
        self.assertEqual(failed["reason"], "RuntimeError")
        stats = manager.shadow_stats
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["main_requests"],
                         stats["compared"] + stats["skipped_no_checkpoint"]
                         + sum(stats["disabled_reasons"].values()))
        self.assertEqual(stats["compared"], stats["matched"] + stats["diff"]
                         + stats["uncomparable"] + stats["errors"])
        self.assertIsNotNone(asm2.messages)

    # -- A01/A10: defaults, switches, legacy, corruption, reset --------
    def test_a01_defaults_and_config_validation(self):
        defaults = ContextSettings()
        self.assertFalse(defaults.session_log_enabled)
        self.assertFalse(defaults.shadow_rebuild_enabled)
        self.assertFalse(defaults.restore_enabled)
        self.assertFalse(defaults.to_dict()["context_restore_enabled"])
        base = dict(repository="example/demo", allowed_actors=("local-user",))
        with self.assertRaises(UserError):
            Config(**base, context_restore_enabled=True)
        with self.assertRaises(UserError):
            Config(**base, context_management_enabled=True,
                   context_restore_enabled=True)
        valid = Config(**base, context_management_enabled=True,
                       context_session_log_enabled=True, context_restore_enabled=True)
        self.assertTrue(valid.context_restore_enabled)
        # Shadow switch alone never enables restore.
        manager, _ = self._manager(shadow_rebuild_enabled=True)
        self.assertFalse(manager.restore_enabled)
        manager.before_request(self._base(), self._tools(), 1)
        manager.record_assistant_reply("", [{"id": "x", "name": "read_file", "arguments": "{}"}])
        manager.record_tool(call_id="x", name="read_file", args={}, result='{"ok":true}', step_id="S1")
        manager.save_progress_checkpoint()
        replay = manager.replay_rebuild()
        self.assertEqual(replay["status"], "rebuilt")
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["restore_block_reason"], "restore_disabled")
        # Disabled log: no durable session rows and no shadow comparison.
        manager2, store2 = self._manager(task_id="T-off", session_log_enabled=False)
        self.assertIsNone(manager2.session_log)
        entry = manager2.shadow_compare(self._base(), self._tools())
        self.assertEqual(entry["status"], "disabled")
        self.assertEqual(store2.session_entries("T-off"), [])

    def test_a10_missing_legacy_corrupt_foreign_project_and_reset(self):
        manager, store = self._manager()
        # No checkpoint yet.
        self.assertEqual(manager.shadow_rebuild()["status"], "no_checkpoint")
        self.assertFalse(manager.replay_rebuild()["restore_allowed"])
        self.assertEqual(manager.replay_rebuild()["status"], "no_checkpoint")
        # Reset boundary carries no restorable base.
        manager.save_reset_checkpoint()
        reset = manager.replay_rebuild()
        self.assertEqual(reset["status"], "no_checkpoint")
        self.assertEqual(reset["reason"], "reset_checkpoint")
        self.assertFalse(reset["restore_allowed"])
        # Build a real checkpoint, then test legacy / missing / corrupt / foreign.
        manager.before_request(self._base(), self._tools(), 1)
        manager.record_assistant_reply("", [{"id": "z1", "name": "read_file", "arguments": "{}"}])
        manager.record_tool(call_id="z1", name="read_file", args={}, result='{"ok":true}', step_id="S1")
        manager.save_progress_checkpoint()
        checkpoint = store.get_checkpoint("T1")
        self.assertTrue(checkpoint.base_ref and checkpoint.history_ref and checkpoint.tools_ref)
        # Project mismatch is explicit.
        other = JITContextManager(store, ContextSettings(session_log_enabled=True),
                                  task_id="T1", project="other", owner="w1")
        self.assertEqual(other.shadow_rebuild()["reason"], "project_mismatch")
        self.assertEqual(other.replay_rebuild()["status"], "unauthorized")
        # Missing protocol artifact.
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET base_ref='missing-ref' WHERE task_id='T1'")
        missing = manager.replay_rebuild()
        self.assertEqual(missing["status"], "needs_verification")
        self.assertIn("checkpoint_base_artifact_missing", missing["reason"])
        self.assertFalse(missing["restore_allowed"])
        # Foreign-project artifact is rejected.
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET base_ref=? WHERE task_id='T1'", (checkpoint.base_ref,))
        with store.tx() as db:
            db.execute("UPDATE ctx_artifacts SET project='other' WHERE artifact_id=?", (checkpoint.base_ref,))
        foreign = manager.replay_rebuild()
        self.assertEqual(foreign["status"], "needs_verification")
        self.assertIn("project_mismatch", foreign["reason"])
        with store.tx() as db:
            db.execute("UPDATE ctx_artifacts SET project='repo' WHERE artifact_id=?", (checkpoint.base_ref,))
        # Legacy checkpoint without session cursor never invents history.
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET last_seq=0, checkpoint_version=1 WHERE task_id='T1'")
        self.assertEqual(manager.shadow_rebuild()["status"], "legacy")
        self.assertEqual(manager.replay_rebuild()["status"], "legacy")
        # Corrupt history artifact.
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET last_seq=?, checkpoint_version=4 WHERE task_id='T1'",
                       (checkpoint.last_seq,))
            db.execute("UPDATE ctx_artifacts SET content='{' WHERE artifact_id=?", (checkpoint.history_ref,))
        corrupt = manager.shadow_rebuild()
        self.assertEqual(corrupt["status"], "needs_verification")
        self.assertEqual(corrupt["reason"], "artifact_corrupt")

    def test_a08_intent_dedupe_confirmation_and_write_failure(self):
        manager, store = self._manager()
        first = manager.begin_side_effect(step_id="S1", tool="write_file",
                                          args={"path": "a.py", "content": "v2"}, call_id="c1")
        self.assertFalse(first["duplicate"])
        again = manager.begin_side_effect(step_id="S1", tool="write_file",
                                          args={"path": "a.py", "content": "v2"}, call_id="c1")
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["status"], "pending")
        manager.confirm_side_effect(first["intent_key"], {"ok": True, "applied": True}, call_id="c1")
        confirmed = manager.begin_side_effect(step_id="S1", tool="write_file",
                                              args={"path": "a.py", "content": "v2"}, call_id="c2")
        self.assertTrue(confirmed["duplicate"])
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertTrue(confirmed["same_owner"])
        # Identical confirmation retry is idempotent (same event digest).
        before = len(manager.session_log.entries("T1"))
        manager.confirm_side_effect(first["intent_key"], {"ok": True, "applied": True}, call_id="c1")
        self.assertEqual(len(manager.session_log.entries("T1")), before)
        # Log write failure fails closed for new side effects, not for plain notes.
        with patch.object(manager.session_log, "append", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                manager.begin_side_effect(step_id="S1", tool="write_file",
                                          args={"path": "b.py", "content": "x"}, call_id="c3")
        self.assertIn("db down", manager.session_write_failure)
        with self.assertRaises(RuntimeError):
            manager.begin_side_effect(step_id="S1", tool="write_file",
                                      args={"path": "c.py", "content": "x"}, call_id="c4")

    def test_a09_cross_project_isolation_and_sensitive_markers(self):
        manager_a, store_a = self._manager(task_id="TA", project="proj-a", owner="wa")
        manager_b, _ = self._manager(task_id="TB", project="proj-b", owner="wb", store=store_a)
        marker = "SYNTH_API_KEY_MARKER_9f3c"
        out_a = manager_a.memory.tool_output("TA", name="read_file",
                                             output=f"file app.py content\napi_key={marker}",
                                             step_id="S1", source_path="app.py", source_version="v1")
        out_b = manager_b.memory.tool_output("TB", name="read_file",
                                             output=f"file app.py content\napi_key={marker}",
                                             step_id="S1", source_path="app.py", source_version="v1")
        self.assertNotEqual(out_a["id"], out_b["id"])
        # Cross-task lookup is denied.
        self.assertEqual(manager_a.memory.load("TA", out_b["id"]).get("code"), "PERMISSION_DENIED")
        # Sensitive marker is redacted before persistence and never stored raw.
        info = store_a.get_info(out_a["id"])
        self.assertNotIn(marker, json.dumps(info.to_dict()))
        manager_a.before_request(self._base(), self._tools(), 1)
        manager_a.record_assistant_reply("reasoning_content: private chain " + marker, [])
        manager_a.save_progress_checkpoint()
        dumped = []
        with store_a.tx(write=False) as db:
            for table in ("ctx_session_entries", "ctx_artifacts", "ctx_checkpoints",
                          "ctx_info", "ctx_events"):
                dumped.extend(str(row) for row in db.execute(f"SELECT * FROM {table}").fetchall())
        self.assertNotIn(marker, "\n".join(dumped))
        self.assertNotIn("private chain", "\n".join(dumped))


if __name__ == "__main__":
    unittest.main()
