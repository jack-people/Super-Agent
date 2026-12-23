from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.memory import MemoryService
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore


class MemorySchemeTests(unittest.TestCase):
    def test_context_information_has_ordered_memory_cursor_and_lease(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite")
            context = ContextStore(store)
            manager = JITContextManager(context, ContextSettings(enabled=True),
                                        task_id="task-1", owner="owner")
            manager.start_task(task_id="task-1", goal="inspect", constraints=[],
                               acceptance=[], user_prompt="inspect",
                               instruction_event_id="init",
                               first_step={"id": "S1", "objective": "inspect"})
            first = manager.record_tool_observation(
                call_id="call-1", name="read_file", args={"path": "a.py"},
                result="DATABASE=postgres", step_id="S1",
            )
            second = manager.record_tool_observation(
                call_id="call-2", name="read_file", args={"path": "b.py"},
                result="TEST=pytest", step_id="S1",
            )
            batch = context.claim_memory_events("task-1", "memory-worker", limit=10)
            self.assertEqual([row["info_id"] for row in batch if row["kind"] == "tool_output"],
                             [first["info_id"], second["info_id"]])
            service = MemoryService(store, Config(repository="owner/repo"), Path(tmp),
                                    context_store=context)
            packet = service.prepare_context_batch(task_id="task-1", worker_id="memory-worker")
            self.assertEqual([row["info_id"] for row in packet["events"] if row["info_type"] == "tool_output"],
                             [first["info_id"], second["info_id"]])
            self.assertTrue(context.complete_memory_events("task-1", "memory-worker", batch[-1]["seq"]))
            self.assertEqual(context.claim_memory_events("task-1", "other-worker"), [])
            context.close()
            store.close()

    def test_source_order_prevents_late_old_batch_overwrite(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite")
            first = store.commit_memory_decision(
                repository="repo", kind="decision", title="primary database",
                content="PostgreSQL", project_id="p1", scope="project",
                subject_id="p1", memory_key="database.primary",
                source_event_seq=101, evidence_refs=["event:101"],
            )
            old = store.commit_memory_decision(
                repository="repo", kind="decision", title="primary database",
                content="SQLite", project_id="p1", scope="project",
                subject_id="p1", memory_key="database.primary",
                source_event_seq=100, evidence_refs=["event:100"],
            )
            self.assertTrue(first["applied"])
            self.assertFalse(old["applied"])
            rows = store.list_memory_entries(repository="repo", status="approved", limit=10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["content"], "PostgreSQL")
            store.close()

    def test_decision_update_supersedes_and_revoke_stops_recall(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite")
            cfg = Config(repository="owner/repo", memory_enabled=True)
            service = MemoryService(store, cfg, Path(tmp))
            created = service.commit_decision(
                repository="owner/repo", kind="decision", title="primary database",
                content="PostgreSQL", project_id="p1", owner_id="u1",
                scope="project", subject_id="p1", memory_key="database.primary",
                source_event_seq=1, evidence_refs=["info:1"],
            )
            updated = service.commit_decision(
                repository="owner/repo", kind="decision", title="primary database",
                content="PostgreSQL", project_id="p1", owner_id="u1",
                scope="project", subject_id="p1", memory_key="database.primary",
                source_event_seq=2, evidence_refs=["info:2"],
            )
            self.assertEqual(updated["revision"], 2)
            self.assertEqual(updated["supersedes"], created["id"])
            recalled = service.recall("owner/repo", "database", actor="u1", project_id="p1")
            self.assertTrue(recalled and recalled["memories"])
            revoked = service.commit_decision(
                repository="owner/repo", kind="decision", title="primary database",
                content="PostgreSQL", project_id="p1", owner_id="u1",
                scope="project", subject_id="p1", memory_key="database.primary",
                source_event_seq=3, action="revoke",
            )
            self.assertTrue(revoked["applied"])
            after = service.recall("owner/repo", "database", actor="u1", project_id="p1")
            self.assertTrue(after is None or not after["memories"])
            store.close()


if __name__ == "__main__":
    unittest.main()
