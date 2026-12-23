"""P2 session log, protocol pairing, digest discrimination and rebuild boundary tests."""
from __future__ import annotations

import hashlib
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
from super_agent.runtime.context.models import compact_json  # noqa: E402
from super_agent.runtime.context.session_log import (  # noqa: E402
    SessionLog, compare_requests, visible_digest, visible_digest_legacy,
    decode_checkpoint_history, encode_checkpoint_history, history_provenance,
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


class ToolGroupBoundaryTests(unittest.TestCase):
    """A03/A05: 199/200/201 tool-call groups never truncate into a valid protocol."""

    def setUp(self):
        tmp = short_temporary_directory("sa-p2-bound-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _manager(self, task_id="TB", **overrides):
        settings = ContextSettings(**{"session_log_enabled": True,
                                      "shadow_rebuild_enabled": True, **overrides})
        store = ContextStore.sqlite(self.root / f"ctx-{task_id}.sqlite")
        self.addCleanup(store.close)
        manager = JITContextManager(store, settings, task_id=task_id, project="repo", owner="wb")
        manager.start_task(
            task_id=task_id, goal="tool group boundaries", constraints=[],
            acceptance=["rebuild rejects truncated groups"], user_prompt="inspect",
            instruction_event_id=f"e-{task_id}",
            first_step={"id": "S1", "objective": "inspect", "requires": [], "checks": []},
        )
        return manager, store

    def _base(self):
        return [{"role": "system", "content": "rules"}, {"role": "user", "content": "inspect"}]

    def _tools(self):
        return [{"type": "function", "function": {
            "name": "read_file", "parameters": {"type": "object", "properties": {}}}}]

    def _group(self, manager, n, *, last_name="write_file", result_count=None):
        """Record one assistant group plus result_count tool results.

        An empty checkpoint is saved first so shadow/replay rebuild has a cursor.
        """
        manager.before_request(self._base(), self._tools(), 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        calls = [dict(id=f"call{i}", name="read_file", arguments="{}") for i in range(n)]
        calls[-1]["name"] = last_name
        manager.record_assistant_reply("", calls)
        results = n if result_count is None else result_count
        for call in calls[:results]:
            manager.session_log.append(
                manager.task_id, project="repo", kind="tool_result",
                event_id=f"res-{call['id']}", correlation_id=call["id"],
                payload={"call_id": call["id"], "message_content": "ok"},
            )
        return calls

    def _assistant_call_count(self, projected):
        return [len(m.get("tool_calls", [])) for m in projected.get("messages", [])
                if m["role"] == "assistant"]

    def test_complete_groups_199_200_201_are_not_trimmed(self):
        for n in (199, 200, 201):
            with self.subTest(n=n):
                manager, _ = self._manager(f"T-complete-{n}")
                self._group(manager, n, last_name="read_file", result_count=n)
                projected = manager.session_log.history_since(
                    manager.task_id, after_seq=0, expected_project="repo")
                self.assertEqual(projected["status"], "ok", projected)
                self.assertEqual(self._assistant_call_count(projected), [n])
                checkpoint = manager.save_progress_checkpoint()
                self.assertTrue(checkpoint.get("ok"), checkpoint)
                rebuilt = manager.shadow_rebuild()
                self.assertEqual(rebuilt["status"], "rebuilt", rebuilt)
                self.assertTrue(rebuilt["protocol"]["ok"])
                self.assertEqual(rebuilt["protocol"]["paired_calls"], n)

    def test_last_result_missing_for_199_200_201_is_rejected(self):
        for n in (199, 200, 201):
            with self.subTest(n=n):
                manager, _ = self._manager(f"T-missing-{n}")
                self._group(manager, n, result_count=n - 1)
                projected = manager.session_log.history_since(
                    manager.task_id, after_seq=0, expected_project="repo")
                self.assertEqual(projected["status"], "needs_verification")
                self.assertEqual(projected["reason"], "missing_tool_result")
                self.assertEqual(self._assistant_call_count(projected), [n])
                self.assertFalse(manager.save_progress_checkpoint().get("ok"))
                rebuilt = manager.shadow_rebuild()
                self.assertEqual(rebuilt["status"], "needs_verification")
                self.assertFalse(rebuilt["protocol"]["ok"])

    def test_duplicate_and_sensitive_group_results_fail_closed(self):
        manager, store = self._manager("T-dup")
        calls = self._group(manager, 201, last_name="read_file", result_count=201)
        # Duplicate result for a call already answered.
        manager.session_log.append(
            "T-dup", project="repo", kind="tool_result", event_id="dup-201",
            correlation_id="call0", payload={"call_id": "call0", "message_content": "ok"})
        self.assertEqual(manager.shadow_rebuild()["reason"], "duplicate_tool_result")
        with store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE event_id='dup-201'")

        manager2, store2 = self._manager("T-sensitive")
        manager2.before_request(self._base(), self._tools(), 1)
        manager2.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        sensitive_calls = [dict(id=f"sc{i}", name="read_file", arguments="{}")
                           for i in range(201)]
        manager2.session_log.append(
            "T-sensitive", project="repo", kind="assistant_message",
            event_id="sensitive-assistant", correlation_id="sensitive-turn",
            payload={"visible_text": "", "tool_calls": [
                {"id": call["id"], "name": "read_file", "arguments": "{}"}
                for call in sensitive_calls]},
            sensitive=True,
        )
        sensitive_entry = [e for e in manager2.session_log.entries("T-sensitive")
                           if e["event_id"] == "sensitive-assistant"][0]
        self.assertFalse(sensitive_entry["replayable"])
        rebuilt = manager2.shadow_rebuild()
        self.assertNotEqual(rebuilt.get("status"), "rebuilt")
        self.assertFalse((rebuilt.get("protocol") or {}).get("ok"))

    def test_persistence_only_replay_ignores_in_memory_snapshot(self):
        """A fresh manager reconstructs the request from checkpoint data alone.

        ``shadow_compare`` passes the in-memory ``_last_pressure_snapshot``; this
        test deliberately uses no in-memory snapshot and a different owner, so a
        match proves the persisted pressure/history/tool refs are sufficient.
        """
        manager, store = self._manager("T-persist", shadow_rebuild_enabled=True,
                                       restore_enabled=True)
        tools = self._tools()
        messages = list(manager.before_request(self._base(), tools, 1).messages)
        # Two complete tool groups after a checkpoint; first group outer, second
        # inner so the projection has a non-empty history and retention state.
        for turn, call_id in ((2, "p1"), (3, "p2")):
            asm = manager.before_request(messages, tools, turn)
            messages = list(asm.messages)
            manager.record_assistant_reply(
                "", [{"id": call_id, "name": "read_file", "arguments": "{}"}],
                request_id=str(asm.metrics["request_id"]))
            result = json.dumps({"ok": True, "content": f"v{turn}"})
            messages.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}}]})
            manager.record_tool(call_id=call_id, name="read_file", args={},
                                result=result, step_id="S1")
            messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
        cp = manager.save_progress_checkpoint()
        self.assertTrue(cp.get("ok"), cp)
        live = manager.before_request(messages, tools, 4).messages

        # Fresh manager with no in-memory pressure snapshot.  Same owner keeps the
        # lease gate neutral so the assertion isolates persistence-only rebuild.
        independent = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True,
                                   restore_enabled=True),
            task_id="T-persist", project="repo", owner="wb")
        result = independent.replay_rebuild(
            live_messages=live, live_tools=tools, expected_project="repo")
        self.assertEqual(result["status"], "rebuilt", result)
        self.assertTrue(result["protocol"]["ok"])
        self.assertTrue(result["request_match"], result.get("comparison"))
        # The last before_request is an unsettled request with no recorded reply,
        # so restore is correctly blocked for that reason alone.  The persistence
        # projection itself is complete and matches the live request byte-for-byte.
        self.assertFalse(result["restore_allowed"])
        self.assertEqual(result["restore_block_reason"], "unsettled_request")
        self.assertGreater(result["history_count"], 0)

    def test_legacy_200_call_group_without_marker_is_rejected(self):
        """Conservative strategy for records written before the completeness marker."""
        manager, store = self._manager("T-legacy")
        self._group(manager, 200, last_name="read_file", result_count=200)
        # Simulate a pre-marker record whose list was capped at exactly 200.
        with store.tx() as db:
            db.execute("UPDATE ctx_session_entries SET payload_json=json_remove(payload_json,'$._protocol_v') "
                       "WHERE kind='assistant_message'")
        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["status"], "needs_verification")
        self.assertEqual(rebuilt["reason"], "legacy_truncation_suspected")

    def test_oversized_group_cannot_become_recovery_checkpoint_after_restart(self):
        manager, store = self._manager("T-restart-boundary")
        self._group(manager, 201, last_name="write_file", result_count=200)
        self.assertFalse(manager.save_progress_checkpoint().get("ok"))
        # A fresh manager over the same store sees the same incomplete protocol.
        replay = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True),
            task_id="T-restart-boundary", project="repo", owner="wb")
        rebuilt = replay.replay_rebuild()
        self.assertFalse(rebuilt["restore_allowed"])
        self.assertFalse(rebuilt["protocol"]["ok"])



class LegacyTruncatedCheckpointTests(unittest.TestCase):
    """Offline fixture reproducing the dd474cf truncated checkpoint.

    The fixture writes the exact on-disk shape left by the old version: no
    ``_protocol_v`` marker, a 200-call assistant group, 200 results and a bare
    list ``checkpoint_history`` artifact.  It needs no legacy checkout or real
    database and can be replayed offline.
    """

    def setUp(self):
        tmp = short_temporary_directory("sa-p2-legacy-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _base(self):
        return [{"role": "system", "content": "rules"}, {"role": "user", "content": "inspect"}]

    def _tools(self):
        return [{"type": "function", "function": {
            "name": "read_file", "parameters": {"type": "object", "properties": {}}}}]

    def _start(self, task_id, store, *, retention=0.0, restore=True):
        settings = ContextSettings(
            session_log_enabled=True, shadow_rebuild_enabled=True,
            restore_enabled=restore, session_retention_seconds=retention)
        manager = JITContextManager(store, settings, task_id=task_id,
                                    project="repo", owner="w1")
        manager.start_task(
            task_id=task_id, goal="legacy fixture", constraints=[],
            acceptance=["reject truncated history"], user_prompt="inspect",
            instruction_event_id=f"e-{task_id}",
            first_step={"id": "S1", "objective": "inspect", "requires": [], "checks": []},
        )
        return manager

    def _fixture(self, task_id="T-legacy", *, calls=201, results=200, retention=0.0):
        safe = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        store = ContextStore.sqlite(self.root / f"legacy-{safe}.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store, retention=retention)
        manager.before_request(self._base(), self._tools(), 1)
        # The old sanitizer capped lists at 200 and wrote no completeness
        # marker.  Write that event directly so the fixture is faithful even
        # though the new SessionLog.append always stamps _protocol_v=3.
        legacy_calls = [
            {"id": f"call{i}", "type": "function",
             "function": {"name": "read_file" if i < calls - 1 else "write_file",
                          "arguments": "{}"}}
            for i in range(min(calls, 200))
        ]
        assistant_payload = {"visible_text": "", "content": "",
                             "tool_calls": legacy_calls}
        assistant_digest = hashlib.sha256(
            compact_json(assistant_payload).encode("utf-8")).hexdigest()
        store.append_session_entry({
            "task_id": task_id, "event_id": f"{task_id}:legacy-assistant",
            "kind": "assistant_message", "payload": assistant_payload,
            "payload_sha256": assistant_digest, "project": "repo", "replayable": True,
        })
        for index in range(results):
            manager.session_log.append(
                task_id, project="repo", kind="tool_result",
                event_id=f"res-call{index}", correlation_id=f"call{index}",
                payload={"call_id": f"call{index}", "message_content": "ok"},
            )
        history = [{
            "role": "assistant", "content": "",
            "tool_calls": [
                {"id": f"call{i}", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}}
                for i in range(200)
            ],
        }]
        for i in range(200):
            history.append({"role": "tool", "tool_call_id": f"call{i}",
                            "call_id": f"call{i}", "content": "ok"})
        legacy_ref = f"{task_id}:checkpoint_history:legacy"
        store.save_artifact(
            task_id, artifact_id=legacy_ref, kind="checkpoint_history",
            content=json.dumps(history, ensure_ascii=False, sort_keys=True),
            project="repo", replayable=True)
        saved = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        self.assertTrue(saved.get("ok"), saved)
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET history_ref=? WHERE task_id=?",
                       (legacy_ref, task_id))
        return manager, store, legacy_ref

    def test_legacy_checkpoint_rejected_with_original_events_present(self):
        manager, _, _ = self._fixture("T-present")
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["status"], "needs_verification", shadow)
        self.assertEqual(shadow["reason"], "legacy_truncation_suspected")
        self.assertEqual(shadow["history_provenance"], "legacy")
        projected = manager.session_log.history_since(
            "T-present", after_seq=0, expected_project="repo")
        self.assertEqual(projected["reason"], "legacy_truncation_suspected")
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        self.assertEqual(replay["restore_block_reason"], "protocol_broken")

    def test_legacy_checkpoint_rejected_after_events_pruned(self):
        manager, store, _ = self._fixture("T-pruned")
        # Simulate an older process pruning the original events.  The integrity
        # decision must not depend on those events still being present.
        with store.tx() as db:
            db.execute("DELETE FROM ctx_session_entries WHERE task_id=?", ("T-pruned",))
        replay = manager.replay_rebuild()
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(manager.shadow_rebuild()["reason"], "legacy_truncation_suspected")
        self.assertEqual(
            manager.session_log.history_since(
                "T-pruned", after_seq=0, expected_project="repo")["status"], "ok")

    def test_legacy_checkpoint_rejected_after_restart(self):
        manager, store, _ = self._fixture("T-restart")
        fresh = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True,
                                   restore_enabled=True),
            task_id="T-restart", project="repo", owner="w2")
        replay = fresh.replay_rebuild()
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        self.assertEqual(replay["history_provenance"], "legacy")
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(fresh.shadow_rebuild()["reason"], "legacy_truncation_suspected")

    def test_resave_cannot_launder_legacy_history_even_with_forged_marker(self):
        manager, store, legacy_ref = self._fixture("T-resave")
        # A new-version marker on the old events alone must not reclassify the
        # persisted checkpoint history as complete.
        with store.tx() as db:
            db.execute(
                "UPDATE ctx_session_entries "
                "SET payload_json=json_set(payload_json,'$._protocol_v',3) "
                "WHERE task_id=? AND kind='assistant_message'", ("T-resave",))
        saved = manager.save_progress_checkpoint()
        self.assertFalse(saved.get("ok"))
        self.assertEqual(saved["error"], "legacy_truncation_suspected")
        self.assertEqual(store.get_checkpoint("T-resave").history_ref, legacy_ref)
        self.assertFalse(manager.replay_rebuild()["restore_allowed"])

    def test_prune_gate_preserves_legacy_evidence(self):
        manager, store, _ = self._fixture("T-prune")
        with store.tx() as db:
            db.execute(
                "UPDATE ctx_session_entries "
                "SET created_at='2000-01-01T00:00:00.000+00:00' WHERE task_id=?", ("T-prune",))
        before = len(store.session_entries("T-prune"))
        manager.session_log.retention_seconds = 0.0
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(len(store.session_entries("T-prune")), before)
        self.assertEqual(manager.replay_rebuild()["reason"], "legacy_truncation_suspected")

    def _valid_200_fixture(self, task_id):
        safe = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        store = ContextStore.sqlite(self.root / f"valid-{safe}.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store)
        tools = self._tools()
        manager.before_request(self._base(), tools, 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        calls = [dict(id=f"vc{i}", name="read_file", arguments="{}") for i in range(200)]
        manager.record_assistant_reply("", calls)
        for call in calls:
            manager.session_log.append(
                task_id, project="repo", kind="tool_result",
                event_id=f"vres-{call['id']}", correlation_id=call["id"],
                payload={"call_id": call["id"], "message_content": "ok"})
        saved = manager.save_progress_checkpoint()
        self.assertTrue(saved.get("ok"), saved)
        return manager, store, tools

    def test_new_valid_200_group_restores_after_restart(self):
        _, store, tools = self._valid_200_fixture("T-valid-200")
        fresh = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True,
                                   restore_enabled=True),
            task_id="T-valid-200", project="repo", owner="w1")
        replay = fresh.replay_rebuild(live_tools=tools)
        self.assertEqual(replay["status"], "rebuilt", replay)
        self.assertTrue(replay["protocol"]["ok"])
        self.assertTrue(replay["restore_allowed"], replay)
        self.assertEqual(replay["history_provenance"], "v2")
        assistants = [m for m in replay["history_messages"] if m["role"] == "assistant"]
        self.assertEqual(len(assistants[0]["tool_calls"]), 200)
        self.assertEqual(replay["protocol"]["paired_calls"], 200)

    def test_history_provenance_kind_and_pairing_are_verified(self):
        content = encode_checkpoint_history([{"role": "user", "content": "x"}])
        messages, error, provenance = decode_checkpoint_history(
            content, provenance="v2")
        self.assertEqual((error, provenance), ("", "v2"))
        self.assertEqual(messages, [{"role": "user", "content": "x"}])
        self.assertEqual(
            decode_checkpoint_history(content, provenance="foreign")[1],
            "history_provenance_unknown")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
        self.assertEqual(
            history_provenance(f"T1:checkpoint_history_v2:{digest}",
                               task_id="T1", content=content), "v2")
        self.assertEqual(
            history_provenance("T1:checkpoint_history:abc", task_id="T1", content=content),
            "legacy")
        # A v2-looking marker without the exact task/content digest is never trusted.
        self.assertEqual(
            history_provenance("T1:checkpoint_history_v2:abc", task_id="T1", content=content),
            "unknown")
        self.assertEqual(
            history_provenance(f"T2:checkpoint_history_v2:{digest}",
                               task_id="T1", content=content), "unknown")
        self.assertEqual(
            history_provenance(f"T1:checkpoint_history_v2:{'0' * 24}",
                               task_id="T1", content=content), "v2_digest_mismatch")
        self.assertEqual(
            history_provenance("T1:checkpoint_history_v2:abc"), "unknown")
        # A task id containing the marker keeps legacy semantics for old refs
        # and only receives v2 when the full canonical reference matches.
        special = "T:checkpoint_history_v2:old"
        self.assertEqual(
            history_provenance(f"{special}:checkpoint_history:{digest}",
                               task_id=special, content=content), "legacy")
        self.assertEqual(
            history_provenance(f"{special}:checkpoint_history_v2:{digest}",
                               task_id=special, content=content), "v2")
        unpaired = encode_checkpoint_history([{"role": "assistant", "content": "",
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"}}]}])
        self.assertEqual(
            decode_checkpoint_history(unpaired, provenance="v2")[1],
            "history_protocol_broken")
        legacy = encode_checkpoint_history([{"role": "assistant", "content": "",
            "tool_calls": [{"id": f"c{i}", "type": "function",
                            "function": {"name": "read_file", "arguments": "{}"}}
                           for i in range(200)]}])
        self.assertEqual(
            decode_checkpoint_history(legacy, provenance="legacy")[1],
            "legacy_truncation_suspected")

    # -- Round 3: strict reference provenance, cursor and raw-history gates --
    def _snapshot(self, store):
        tables = ("ctx_session_entries", "ctx_checkpoints", "ctx_artifacts")
        with store.tx(write=False) as db:
            return {
                table: sorted(
                    str(tuple(row)) for row in db.execute(f"SELECT * FROM {table}").fetchall()
                )
                for table in tables
            }

    def _age_entries(self, store, task_id):
        with store.tx() as db:
            db.execute(
                "UPDATE ctx_session_entries SET created_at='2000-01-01T00:00:00.000+00:00' "
                "WHERE task_id=?", (task_id,))

    def test_special_task_id_legacy_ref_rejected_and_evidence_preserved(self):
        task_id = "T:checkpoint_history_v2:old"
        manager, store, legacy_ref = self._fixture(task_id)
        self.assertTrue(legacy_ref.startswith(f"{task_id}:checkpoint_history:"))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        projected = manager.session_log.history_since(
            task_id, after_seq=0, expected_project="repo")
        self.assertEqual(projected["reason"], "legacy_truncation_suspected")
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["status"], "needs_verification")
        self.assertEqual(shadow["reason"], "legacy_truncation_suspected")
        self.assertEqual(shadow["history_provenance"], "legacy")
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        self.assertEqual(replay["history_provenance"], "legacy")
        progress = manager.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "legacy_truncation_suspected")
        self.assertEqual(store.get_checkpoint(task_id).history_ref, legacy_ref)
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)
        self.assertEqual(len(store.session_entries(task_id)), 204)

    def test_special_task_id_valid_v2_still_restores(self):
        task_id = "T:checkpoint_history_v2:new"
        store = ContextStore.sqlite(self.root / "valid-special.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store)
        tools = self._tools()
        manager.before_request(self._base(), tools, 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        calls = [dict(id=f"sp{i}", name="read_file", arguments="{}") for i in range(3)]
        manager.record_assistant_reply("", calls)
        for call in calls:
            manager.session_log.append(
                task_id, project="repo", kind="tool_result",
                event_id=f"sres-{call['id']}", correlation_id=call["id"],
                payload={"call_id": call["id"], "message_content": "ok"})
        saved = manager.save_progress_checkpoint()
        self.assertTrue(saved["ok"], saved)
        checkpoint = store.get_checkpoint(task_id)
        content = store.get_artifact(
            checkpoint.history_ref, task_id=task_id, expected_project="repo")["content"]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
        self.assertEqual(checkpoint.history_ref,
                         f"{task_id}:checkpoint_history_v2:{digest}")
        fresh = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True,
                                   restore_enabled=True),
            task_id=task_id, project="repo", owner="w1")
        replay = fresh.replay_rebuild(live_tools=tools)
        self.assertEqual(replay["status"], "rebuilt", replay)
        self.assertTrue(replay["restore_allowed"], replay)
        self.assertEqual(replay["history_provenance"], "v2")

    def test_bad_reference_suffix_rejected_and_evidence_preserved(self):
        for index, (suffix, expected_reason) in enumerate((
                ("wrong", "history_provenance_unknown"),
                ("0" * 24, "legacy_truncation_suspected"))):
            with self.subTest(suffix=suffix):
                task_id = f"T-badref-{index}"
                manager, store, legacy_ref = self._fixture(task_id)
                content = store.get_artifact(
                    legacy_ref, task_id=task_id, expected_project="repo")["content"]
                fake = f"{task_id}:checkpoint_history_v2:{suffix}"
                store.save_artifact(task_id, artifact_id=fake,
                                    kind="checkpoint_history", content=content,
                                    project="repo", replayable=True)
                with store.tx() as db:
                    db.execute("UPDATE ctx_checkpoints SET history_ref=? WHERE task_id=?",
                               (fake, task_id))
                self._age_entries(store, task_id)
                manager.session_log.retention_seconds = 0.0
                before = self._snapshot(store)
                shadow = manager.shadow_rebuild()
                self.assertEqual(shadow["status"], "needs_verification")
                self.assertEqual(shadow["reason"], expected_reason)
                replay = manager.replay_rebuild()
                self.assertFalse(replay["restore_allowed"])
                self.assertEqual(replay["reason"], expected_reason)
                progress = manager.save_progress_checkpoint()
                self.assertFalse(progress["ok"])
                self.assertEqual(progress["error"], expected_reason)
                self.assertEqual(store.get_checkpoint(task_id).history_ref, fake)
                self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
                self.assertEqual(self._snapshot(store), before)
                self.assertEqual(len(store.session_entries(task_id)), 204)

    def test_tampered_v2_artifact_blocks_restore_prune_and_resave(self):
        task_id = "T-tamper-v2"
        store = ContextStore.sqlite(self.root / "tamper-v2.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store)
        tools = self._tools()
        manager.before_request(self._base(), tools, 1)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        calls = [dict(id=f"tc{i}", name="read_file", arguments="{}") for i in range(2)]
        manager.record_assistant_reply("", calls)
        for call in calls:
            manager.session_log.append(
                task_id, project="repo", kind="tool_result",
                event_id=f"tres-{call['id']}", correlation_id=call["id"],
                payload={"call_id": call["id"], "message_content": "ok"})
        saved = manager.save_progress_checkpoint()
        self.assertTrue(saved["ok"], saved)
        checkpoint = store.get_checkpoint(task_id)
        artifact = store.get_artifact(
            checkpoint.history_ref, task_id=task_id, expected_project="repo")
        messages = json.loads(artifact["content"])
        for message in messages:
            if message.get("role") == "tool":
                message["content"] = str(message.get("content")) + " tampered"
        content = json.dumps(messages, ensure_ascii=False, sort_keys=True)
        with store.tx() as db:
            db.execute("UPDATE ctx_artifacts SET content=?, sha256=? WHERE artifact_id=?",
                       (content, hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        checkpoint.history_ref))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["status"], "rebuilt")
        self.assertEqual(shadow["history_provenance"], "v2_digest_mismatch")
        fresh = JITContextManager(
            store, ContextSettings(session_log_enabled=True, shadow_rebuild_enabled=True,
                                   restore_enabled=True),
            task_id=task_id, project="repo", owner="w1")
        replay = fresh.replay_rebuild(live_tools=tools)
        self.assertEqual(replay["status"], "rebuilt", replay)
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["restore_block_reason"], "history_digest_mismatch")
        self.assertEqual(replay["history_provenance"], "v2_digest_mismatch")
        progress = fresh.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "history_digest_mismatch")
        self.assertEqual(fresh.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_wrong_task_reference_rejected_and_evidence_preserved(self):
        task_id = "T-wrongtask"
        manager, store, legacy_ref = self._fixture(task_id)
        content = store.get_artifact(
            legacy_ref, task_id=task_id, expected_project="repo")["content"]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
        fake = f"other:checkpoint_history_v2:{digest}"
        store.save_artifact(task_id, artifact_id=fake, kind="checkpoint_history",
                            content=content, project="repo", replayable=True)
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET history_ref=? WHERE task_id=?",
                       (fake, task_id))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["status"], "needs_verification")
        self.assertEqual(shadow["reason"], "history_provenance_unknown")
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "history_provenance_unknown")
        progress = manager.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "history_provenance_unknown")
        self.assertEqual(store.get_checkpoint(task_id).history_ref, fake)
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_zero_cursor_suspicious_history_preserves_evidence(self):
        task_id = "T-zero"
        manager, store, _ = self._fixture(task_id)
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET last_seq=0 WHERE task_id=?", (task_id,))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["status"], "legacy")
        self.assertEqual(shadow["reason"], "checkpoint_has_no_session_cursor")
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "checkpoint_has_no_session_cursor")
        progress = manager.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "legacy_truncation_suspected")
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)
        self.assertEqual(len(store.session_entries(task_id)), 204)

    def test_zero_cursor_verified_history_preserves_boundary_evidence(self):
        task_id = "T-zero-valid"
        manager, store, _ = self._valid_200_fixture(task_id)
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET last_seq=0 WHERE task_id=?", (task_id,))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "checkpoint_has_no_session_cursor")
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_missing_history_reference_preserves_checkpoint_evidence(self):
        task_id = "T-missing-history"
        manager, store, tools = self._valid_200_fixture(task_id)
        with store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET history_ref='' WHERE task_id=?",
                       (task_id,))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        self.assertFalse(manager.replay_rebuild(live_tools=tools)["restore_allowed"])
        self.assertFalse(manager.save_progress_checkpoint()["ok"])
        self.assertFalse(manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")["ok"])
        self.assertFalse(manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref",
                                                 history=[])["ok"])
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_missing_or_future_session_anchor_preserves_checkpoint_evidence(self):
        for mode in ("future", "missing_anchor"):
            with self.subTest(mode=mode):
                task_id = f"T-anchor-{mode}"
                manager, store, tools = self._valid_200_fixture(task_id)
                checkpoint = store.get_checkpoint(task_id)
                with store.tx() as db:
                    if mode == "future":
                        db.execute("UPDATE ctx_checkpoints SET last_seq=last_seq+1 WHERE task_id=?",
                                   (task_id,))
                    else:
                        db.execute("DELETE FROM ctx_session_entries WHERE task_id=? AND seq=?",
                                   (task_id, checkpoint.last_seq))
                self._age_entries(store, task_id)
                manager.session_log.retention_seconds = 0.0
                before = self._snapshot(store)
                self.assertFalse(manager.replay_rebuild(live_tools=tools)["restore_allowed"])
                self.assertFalse(manager.save_progress_checkpoint()["ok"])
                self.assertFalse(manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")["ok"])
                self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
                self.assertEqual(self._snapshot(store), before)

    def test_suspicious_history_cannot_be_overwritten_by_empty_list(self):
        task_id = "T-suspicious-empty"
        manager, store, _ = self._fixture(task_id)
        before = self._snapshot(store)
        result = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref", history=[])
        self.assertFalse(result["ok"])
        self.assertEqual(self._snapshot(store), before)

    def test_prune_without_checkpoint_keeps_existing_policy(self):
        task_id = "T-nocheckpoint"
        store = ContextStore.sqlite(self.root / "no-checkpoint.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store)
        manager.session_log.append(
            task_id, project="repo", kind="visible_note",
            event_id="note-old", payload={"text": "old"})
        self._age_entries(store, task_id)
        self.assertIsNone(store.get_checkpoint(task_id))
        before = len(store.session_entries(task_id))
        manager.session_log.retention_seconds = 0.0
        removed = manager.prune_session_log(before_seq=10 ** 6)
        self.assertEqual(removed, before)
        self.assertEqual(len(store.session_entries(task_id)), 0)

    def test_explicit_raw_history_cannot_mint_v2(self):
        task_id = "T-raw"
        manager, store, legacy_ref = self._fixture(task_id)
        content = store.get_artifact(
            legacy_ref, task_id=task_id, expected_project="repo")["content"]
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        saved = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref",
                                        history=json.loads(content))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["error"], "history_provenance_unverified")
        self.assertEqual(store.get_checkpoint(task_id).history_ref, legacy_ref)
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        progress = manager.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "legacy_truncation_suspected")
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_explicit_empty_boundary_and_reset_still_legal(self):
        task_id = "T-empty"
        store = ContextStore.sqlite(self.root / "empty-boundary.sqlite")
        self.addCleanup(store.close)
        manager = self._start(task_id, store)
        manager.before_request(self._base(), self._tools(), 1)
        saved = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref", history=[])
        self.assertTrue(saved["ok"], saved)
        checkpoint = store.get_checkpoint(task_id)
        content = store.get_artifact(
            checkpoint.history_ref, task_id=task_id, expected_project="repo")["content"]
        self.assertEqual(json.loads(content), [])
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
        self.assertEqual(checkpoint.history_ref,
                         f"{task_id}:checkpoint_history_v2:{digest}")
        reset = manager.save_reset_checkpoint()
        self.assertTrue(reset["ok"], reset)

    def test_forged_event_marker_does_not_launder_legacy_history(self):
        task_id = "T-marker"
        manager, store, legacy_ref = self._fixture(task_id)
        with store.tx() as db:
            db.execute(
                "UPDATE ctx_session_entries "
                "SET payload_json=json_set(payload_json,'$._protocol_v',3) "
                "WHERE task_id=? AND kind='assistant_message'", (task_id,))
        self._age_entries(store, task_id)
        manager.session_log.retention_seconds = 0.0
        before = self._snapshot(store)
        shadow = manager.shadow_rebuild()
        self.assertEqual(shadow["reason"], "legacy_truncation_suspected")
        replay = manager.replay_rebuild()
        self.assertFalse(replay["restore_allowed"])
        self.assertEqual(replay["reason"], "legacy_truncation_suspected")
        progress = manager.save_progress_checkpoint()
        self.assertFalse(progress["ok"])
        self.assertEqual(progress["error"], "legacy_truncation_suspected")
        self.assertEqual(store.get_checkpoint(task_id).history_ref, legacy_ref)
        self.assertEqual(manager.prune_session_log(before_seq=10 ** 6), 0)
        self.assertEqual(self._snapshot(store), before)

    def test_new_v2_199_200_201_restore_and_prune_boundary(self):
        for n in (199, 200, 201):
            with self.subTest(n=n):
                task_id = f"T-v2-{n}"
                store = ContextStore.sqlite(self.root / f"v2-{n}.sqlite")
                self.addCleanup(store.close)
                manager = self._start(task_id, store)
                tools = self._tools()
                manager.before_request(self._base(), tools, 1)
                manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
                calls = [dict(id=f"bc{i}", name="read_file", arguments="{}")
                         for i in range(n)]
                manager.record_assistant_reply("", calls)
                for call in calls:
                    manager.session_log.append(
                        task_id, project="repo", kind="tool_result",
                        event_id=f"bres-{call['id']}", correlation_id=call["id"],
                        payload={"call_id": call["id"], "message_content": "ok"})
                saved = manager.save_progress_checkpoint()
                self.assertTrue(saved["ok"], saved)
                checkpoint = store.get_checkpoint(task_id)
                content = store.get_artifact(
                    checkpoint.history_ref, task_id=task_id,
                    expected_project="repo")["content"]
                digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:24]
                self.assertEqual(checkpoint.history_ref,
                                 f"{task_id}:checkpoint_history_v2:{digest}")
                fresh = JITContextManager(
                    store, ContextSettings(session_log_enabled=True,
                                           shadow_rebuild_enabled=True,
                                           restore_enabled=True),
                    task_id=task_id, project="repo", owner="w1")
                replay = fresh.replay_rebuild(live_tools=tools)
                self.assertEqual(replay["status"], "rebuilt", replay)
                self.assertTrue(replay["protocol"]["ok"])
                self.assertTrue(replay["restore_allowed"], replay)
                self.assertEqual(replay["history_provenance"], "v2")
                self.assertEqual(replay["protocol"]["paired_calls"], n)
                assistants = [m for m in replay["history_messages"]
                              if m["role"] == "assistant"]
                self.assertEqual(len(assistants[0]["tool_calls"]), n)
                self._age_entries(store, task_id)
                fresh.session_log.retention_seconds = 0.0
                removed = fresh.prune_session_log(before_seq=10 ** 6)
                remaining = store.session_entries(task_id)
                self.assertGreater(removed, 0)
                self.assertEqual(len(remaining), 1)
                self.assertGreaterEqual(remaining[0]["seq"], checkpoint.last_seq)

if __name__ == "__main__":
    unittest.main()
