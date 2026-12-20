"""S3 durable session log, migration and shadow-rebuild acceptance tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.session_log import SessionLog, SessionLogConflict, visible_digest
from super_agent.runtime.context.storage import SCHEMA_VERSION, ContextStore, migrate_context_schema


class SessionLogTests(unittest.TestCase):
    def _manager(self, *, settings=None, task_id="T1", project="repo"):
        tmp = TemporaryDirectory(prefix="sa-session-")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "context.sqlite"
        store = ContextStore.sqlite(path)
        self.addCleanup(store.close)
        manager = JITContextManager(
            store, settings or ContextSettings(session_log_enabled=True),
            task_id=task_id, project=project, owner="w1",
        )
        manager.start_task(
            task_id=task_id, goal="persist visible history", constraints=[],
            acceptance=["rebuild matches"], user_prompt="inspect the file",
            instruction_event_id=f"e-{task_id}",
            first_step={"id": "S1", "objective": "read", "requires": [], "checks": []},
        )
        return manager, store, path

    def test_fresh_and_legacy_sqlite_migrations_are_idempotent(self):
        manager, store, _ = self._manager()
        checkpoint = store.get_checkpoint(manager.task_id)
        self.assertIsNone(checkpoint)
        with store.tx() as db:
            self.assertEqual(migrate_context_schema(db, "sqlite"), SCHEMA_VERSION)
        with TemporaryDirectory(prefix="sa-legacy-") as directory:
            path = Path(directory) / "legacy.sqlite"
            db = sqlite3.connect(path)
            db.executescript(
                "CREATE TABLE ctx_schema_version(version INTEGER PRIMARY KEY, applied_at TEXT);"
                "INSERT INTO ctx_schema_version VALUES(1,'old');"
                "CREATE TABLE ctx_task_states(task_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,"
                "instruction_version INTEGER NOT NULL, state_json TEXT NOT NULL,"
                "lease_owner TEXT NOT NULL DEFAULT '', lease_until TEXT NOT NULL DEFAULT '',"
                "updated_at TEXT NOT NULL);"
                "CREATE TABLE ctx_instructions(task_id TEXT NOT NULL, seq INTEGER NOT NULL,"
                "event_id TEXT NOT NULL UNIQUE, text TEXT NOT NULL, author TEXT NOT NULL DEFAULT 'user',"
                "created_at TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0,"
                "supersedes TEXT NOT NULL DEFAULT '', PRIMARY KEY(task_id,seq));"
                "CREATE TABLE ctx_checkpoints(task_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,"
                "cursor INTEGER NOT NULL DEFAULT 0, lease_owner TEXT NOT NULL DEFAULT '',"
                "lease_until TEXT NOT NULL DEFAULT '', snapshot_sha256 TEXT NOT NULL DEFAULT '',"
                "snapshot_ref TEXT NOT NULL DEFAULT '', pending_json TEXT NOT NULL DEFAULT '[]',"
                "evidence_json TEXT NOT NULL DEFAULT '[]', budget_ref TEXT NOT NULL DEFAULT '',"
                "next_action TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);"
                "INSERT INTO ctx_checkpoints VALUES('T1',2,3,'w1','','sha','ref','[]','[]','','act','t');"
            )
            db.close()
            legacy = ContextStore.sqlite(path)
            try:
                with legacy.tx() as db:
                    self.assertEqual(migrate_context_schema(db, "sqlite"), SCHEMA_VERSION)
                row = legacy.get_checkpoint("T1")
                self.assertEqual((row.cursor, row.last_seq, row.assignment, row.epoch), (3, 0, "", 0))
                rebuilt = SessionLog(legacy).rebuild("T1")
                self.assertEqual(rebuilt["status"], "legacy")
            finally:
                legacy.close()

    def test_sequence_allocation_and_duplicate_event_conflict(self):
        manager, store, _ = self._manager()
        log = SessionLog(store)
        gate = threading.Barrier(2)
        errors: list[BaseException] = []
        seqs: list[int] = []

        def writer(index: int) -> None:
            try:
                gate.wait(2)
                result = log.append("T1", event_id=f"evt-{index}", kind="visible_note",
                                    payload={"text": f"note {index}"}, project="repo")
                seqs.append(result["seq"])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(seqs)), 2)
        self.assertEqual(sorted(seqs), [2, 3])  # the start_task instruction already owns seq 1
        again = log.append("T1", event_id="evt-0", kind="visible_note",
                           payload={"text": "note 0"}, project="repo")
        self.assertTrue(again["duplicate"])
        self.assertIn(again["seq"], seqs)
        with self.assertRaises(SessionLogConflict):
            log.append("T1", event_id="evt-0", kind="visible_note",
                       payload={"text": "different"}, project="repo")
        with self.assertRaises(SessionLogConflict):
            log.entries("T1", expected_project="other")

    def test_sensitive_payloads_are_redacted_and_marked_unreplayable(self):
        manager, store, _ = self._manager()
        log = SessionLog(store)
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        log.append("T1", event_id="secret-write", kind="tool_result",
                   payload={"api_key": "sk-live-secret", "result": "ok"},
                   correlation_id="call-secret", sensitive=True, project="repo")
        entry = log.entries("T1")[-1]
        self.assertEqual(entry["payload"]["api_key"], "[REDACTED]")
        self.assertFalse(entry["replayable"])
        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["status"], "needs_verification")
        self.assertEqual(rebuilt["reason"], "sensitive_payload_not_replayable")

    def test_shadow_rebuild_preserves_tool_call_and_result_pairs(self):
        manager, store, _ = self._manager()
        messages = [{"role": "system", "content": "rules"},
                    {"role": "user", "content": "inspect the file"}]
        assembly = manager.before_request(messages, [], 1)
        self.assertTrue(assembly.messages)
        manager.record_assistant_reply(
            "I will inspect the file.",
            [{"id": "call-1", "name": "read_file", "arguments": '{"path": "a.py"}'}],
        )
        manager.record_tool(
            call_id="call-1", name="read_file", args={"path": "a.py"},
            result=json.dumps({"ok": True, "sha256": "abc", "content": "v1"}), step_id="S1",
        )
        saved = manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        checkpoint = store.get_checkpoint("T1")
        self.assertGreater(checkpoint.last_seq, 0)
        self.assertEqual(checkpoint.tools_version, manager._tools_version)
        self.assertEqual(checkpoint.prompt_version, manager._prompt_version)

        manager.before_request(messages, [], 2)
        log = manager.session_log
        assert log is not None
        log.append("T1", event_id="assistant-call-2", kind="assistant_message",
                   payload={"visible_text": "checking", "tool_calls": [
                       {"id": "call-2", "name": "read_file", "arguments": "{}"}]},
                   correlation_id="turn-2", project="repo")
        log.append("T1", event_id="tool-call-2", kind="tool_result",
                   payload={"name": "read_file", "preview": "v2", "call_id": "call-2"},
                   correlation_id="call-2", project="repo")

        rebuilt = manager.shadow_rebuild()
        self.assertEqual(rebuilt["status"], "rebuilt", rebuilt)
        roles = [item["role"] for item in rebuilt["messages"]]
        self.assertIn("assistant", roles)
        self.assertIn("tool", roles)
        pair = [item for item in rebuilt["messages"] if item.get("call_id") == "call-2"]
        self.assertEqual(len(pair), 1)
        self.assertEqual(rebuilt["message_digest"], visible_digest(rebuilt["messages"]))
        self.assertEqual(rebuilt["instruction_cursor"], checkpoint.cursor)
        self.assertEqual(rebuilt["budget_ref"], checkpoint.budget_ref)
        self.assertTrue(saved["ok"])

    def test_missing_or_corrupt_tool_result_blocks_rebuild(self):
        manager, store, _ = self._manager()
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        log = manager.session_log
        assert log is not None
        log.append("T1", event_id="assistant-only", kind="assistant_message",
                   payload={"visible_text": "reading", "tool_calls": [
                       {"id": "missing", "name": "read_file", "arguments": "{}"}]},
                   correlation_id="missing-turn", project="repo")
        self.assertEqual(manager.shadow_rebuild()["reason"], "missing_tool_result")
        log.append("T1", event_id="assistant-two", kind="assistant_message",
                   payload={"visible_text": "reading", "tool_calls": [
                       {"id": "broken", "name": "read_file", "arguments": "{}"}]},
                   correlation_id="broken-turn", project="repo")
        log.append("T1", event_id="tool-broken", kind="tool_result",
                   payload={"preview": "x"}, correlation_id="broken", project="repo")
        with store.tx() as db:
            db.execute("UPDATE ctx_session_entries SET payload_json='{' WHERE event_id='tool-broken'")
        self.assertEqual(manager.shadow_rebuild()["reason"], "corrupt_payload")

    def test_prune_keeps_entries_at_or_after_checkpoint_cursor(self):
        manager, store, _ = self._manager()
        log = manager.session_log
        assert log is not None
        log.append("T1", event_id="old", kind="visible_note",
                   payload={"text": "old"}, project="repo")
        manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
        active_seq = store.get_checkpoint("T1").last_seq
        log.append("T1", event_id="new", kind="visible_note",
                   payload={"text": "new"}, project="repo")
        log.retention_seconds = -1
        removed = manager.prune_session_log(before_seq=active_seq + 100)
        remaining = [entry["event_id"] for entry in log.entries("T1")]
        self.assertGreaterEqual(removed, 1)  # the pre-checkpoint instruction is pruned
        self.assertIn("old", remaining)  # the checkpoint boundary is never pruned
        self.assertIn("new", remaining)

    def test_session_write_failure_blocks_next_side_effect(self):
        manager, _, _ = self._manager()
        log = manager.session_log
        assert log is not None
        with patch.object(log, "append", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                manager.begin_side_effect(step_id="S1", tool="write_file", args={"path": "a.py"})
        self.assertIn("db down", manager.session_write_failure)
        with patch.object(log, "append", wraps=log.append) as resumed:
            with self.assertRaises(RuntimeError):
                manager.begin_side_effect(step_id="S1", tool="write_file", args={"path": "b.py"})
            resumed.assert_not_called()

    def test_disabled_session_log_preserves_legacy_behaviour(self):
        manager, store, _ = self._manager(settings=ContextSettings(session_log_enabled=False))
        self.assertIsNone(manager.session_log)
        self.assertEqual(manager.shadow_rebuild(), {"status": "disabled"})
        self.assertTrue(manager.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")["ok"])
        self.assertIsNotNone(store.get_checkpoint("T1"))

    @unittest.skipUnless(os.environ.get("SUPER_AGENT_TEST_POSTGRES_DSN"),
                         "set SUPER_AGENT_TEST_POSTGRES_DSN to run the live PostgreSQL check")
    def test_postgres_migration_and_cursor_allocation(self):
        from super_agent.infrastructure.postgres_store import PostgresStore

        store = PostgresStore(os.environ["SUPER_AGENT_TEST_POSTGRES_DSN"])
        try:
            with store.tx() as db:
                self.assertEqual(migrate_context_schema(db, "postgresql"), SCHEMA_VERSION)
            log = SessionLog(ContextStore(store, backend="postgresql"))
            event_id = f"pg-{os.getpid()}-{threading.get_ident()}"
            first = log.append("PG-T1", event_id=event_id, kind="visible_note",
                               payload={"text": "persisted"}, project="repo")
            second = log.append("PG-T1", event_id=event_id, kind="visible_note",
                                payload={"text": "persisted"}, project="repo")
            self.assertEqual(first["seq"], second["seq"])
            self.assertTrue(second["duplicate"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
