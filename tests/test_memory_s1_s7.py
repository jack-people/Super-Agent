from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from concurrent.futures import ThreadPoolExecutor
from tests.memory_support import bind_task

from super_agent.application.memory import MemoryService
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.memory import ContextMemory
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.memory_worker import (
    MemoryBackgroundScheduler, MemoryDecisionAgent, MemoryDecisionError,
    MemoryExtractionWorker, MemoryWorkerPool,
)


class MemoryS1S7Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.sqlite")
        self.context = ContextStore(self.store)
        self.service = MemoryService(self.store, Config(repository="owner/repo", memory_enabled=True),
                                     Path(self.tmp.name), context_store=self.context)

    def tearDown(self):
        self.context.close()
        self.store.close()
        self.tmp.cleanup()

    def _decision(self, owner, seq, content="PostgreSQL", action="upsert"):
        return self.service.commit_decision(
            repository="owner/repo", kind="decision", title="primary database", content=content,
            project_id="project-1", owner_id=owner, scope="project", subject_id="project-1",
            memory_key="database.primary", source_event_seq=seq, action=action,
        )

    def test_s1_owner_isolation_in_db_and_markdown(self):
        self._decision("alice", 1, "Alice database")
        self.assertIsNone(self.service.recall("owner/repo", "database", actor="bob", project_id="project-1"))
        self.assertIsNone(self.service.recall("owner/repo", "database", project_id="project-1"))
        own = self.service.recall("owner/repo", "database", actor="alice", project_id="project-1")
        self.assertIn("Alice database", own["markdown_excerpt"])

    def test_s2_duplicate_and_cross_owner_update_do_not_replace(self):
        first = self._decision("alice", 10, "SQLite")
        duplicate = self._decision("alice", 10, "SQLite")
        self.assertFalse(duplicate["applied"])
        self.assertEqual(duplicate["reason"], "duplicate_source_event")
        other = self._decision("bob", 11, "PostgreSQL")
        self.assertTrue(other["applied"])
        self.assertEqual(self.store.list_memory_entries(repository="owner/repo", status="approved", limit=10)[0]["owner_id"], "bob")
        self.assertEqual(first["revision"], 1)

    def test_s3_revoke_is_a_tombstone_for_late_events(self):
        self._decision("alice", 10, "SQLite")
        self._decision("alice", 12, "SQLite", action="revoke")
        late = self._decision("alice", 9, "Old SQLite")
        self.assertFalse(late["applied"])
        self.assertEqual(late["reason"], "older_source_event")

    def test_forgotten_revision_rejects_replays_but_accepts_newer_fact(self):
        self._decision("alice", 1, "previous")
        latest = self._decision("alice", 5)
        self.service.forget(latest["id"])
        for seq in (3, 5):
            self.assertFalse(self._decision("alice", seq, "late")["applied"])
        result = self._decision("alice", 6, "new")
        self.assertEqual(result["revision"], 3)
        self.assertEqual(result["supersedes"], latest["id"])
        self.assertEqual(self.store.list_memory_entries(status="forgotten")[0]["id"], latest["id"])

    def test_task_scope_requires_exact_identity_even_on_handoff(self):
        for task in ("T1", "T2"):
            self.service.commit_decision(repository="owner/repo", kind="decision", title="database",
                content="private-" + task, owner_id="alice", project_id="P", scope="task",
                subject_id=task, memory_key="db", source_event_seq=1)
        path = self.service.sync_markdown_file("P", "alice")
        self.assertNotIn("private-", path.read_text(encoding="utf-8"))
        # Old generated snapshots may still contain entries from unrelated tasks.
        with path.open("a", encoding="utf-8") as stream:
            stream.write("## [decision] database\nprivate-T2\n")
        args = dict(repository="owner/repo", query_text="database", actor="alice", project_id="P")
        self.assertNotIn("private-", str(self.service.recall(**args)))
        self.assertNotIn("private-", str(self.service.recall(**args, memory_scopes=["task"])))
        first = self.service.recall(**args, subject_id="T1", route_event_id="e")
        second = self.service.recall(**args, subject_id="T2", claim_event_id="e")
        self.assertIn("private-T1", str(first))
        self.assertNotIn("private-T1", str(second))
        self.assertIn("private-T2", str(second))
        self.assertNotIn("private-", str(self.service.recall(**args, task_id="T3")))
        self.assertNotIn("private-", str(self.service.recall(**args, task_id="T1",
                                                             exclude_memory_ids=[first["memories"][0]["id"]])))

    def test_resident_default_across_projects_owner_only_with_budget(self):
        for owner in ("alice", "bob"):
            self.service.commit_decision(repository="owner/repo", kind="convention", title="editor",
                content="concise-" + owner, owner_id=owner, scope="resident", subject_id=owner,
                memory_key="style", source_event_seq=1)
        for project in ("P", "Q"):
            args = dict(repository="owner/repo", query_text="unrelated", project_id=project)
            result = self.service.recall(**args, actor="alice", limit=1)
            self.assertEqual([m["content"] for m in (result or {}).get("memories", [])], ["concise-alice"])
            self.assertNotIn("concise-", str(self.service.recall(
                **args, actor="alice", exclude_memory_ids=[result["memories"][0]["id"]])))
            self.assertNotIn("concise-", str(self.service.recall(**args)))
            self.assertNotIn("concise-", str(self.service.recall(**args, actor="alice", memory_scopes=["task"])))
        self.assertNotIn("concise-bob", str(self.service.recall("owner/repo", "editor", actor="alice")))
        self.assertNotIn("concise-", str(self.service.recall("owner/repo", "editor")))

    def test_s4_completion_cannot_jump_past_claimed_batch(self):
        for i in range(3):
            self.context.append_memory_event("task", f"event-{i}", info_id=f"info-{i}")
        batch = self.context.claim_memory_events("task", "worker", limit=1)
        self.assertFalse(self.context.complete_memory_events("task", "worker", 99, batch[0]["lease_token"]))
        self.assertTrue(self.context.complete_memory_events("task", "worker", batch[0]["seq"], batch[0]["lease_token"]))
        self.assertEqual(len(self.context.claim_memory_events("task", "other", limit=10)), 2)

    def test_s5_expired_lease_cannot_complete(self):
        self.context.append_memory_event("task", "event", info_id="info")
        batch = self.context.claim_memory_events("task", "worker", limit=1)
        with self.context.tx() as db:
            db.execute("UPDATE ctx_memory_progress SET lease_until='' WHERE task_id='task'")
        self.assertFalse(self.context.complete_memory_events("task", "worker", batch[0]["seq"], batch[0]["lease_token"]))

    def test_s6_retry_repairs_event_index_after_append_failure(self):
        manager = JITContextManager(self.context, ContextSettings(enabled=True), task_id="task", owner="owner")
        manager.start_task(task_id="task", goal="inspect", constraints=[], acceptance=[], user_prompt="inspect",
                           instruction_event_id="instruction", first_step={"id": "S1"})
        initial = self.context.claim_memory_events("task", "setup")
        self.context.complete_memory_events("task", "setup", initial[-1]["seq"], initial[-1]["lease_token"])
        original = self.context.append_memory_event
        state = {"failed": True}
        def flaky(*args, **kwargs):
            if state["failed"]:
                state["failed"] = False
                raise RuntimeError("temporary failure")
            return original(*args, **kwargs)
        self.context.append_memory_event = flaky
        first = manager.record_tool_observation(call_id="c1", name="read_file", args={}, result="fact", step_id="S1")
        self.assertEqual(self.context.claim_memory_events("task", "worker"), [])
        second = manager.record_tool_observation(call_id="c1", name="read_file", args={}, result="fact", step_id="S1")
        self.assertTrue(second["duplicate"])
        self.assertTrue(self.context.claim_memory_events("task", "worker"))

    def test_s7_packet_rejects_foreign_and_stale_sources(self):
        manager = JITContextManager(self.context, ContextSettings(enabled=True), task_id="task-a", owner="owner")
        manager.start_task(task_id="task-a", goal="a", constraints=[], acceptance=[], user_prompt="a",
                           instruction_event_id="a", first_step={"id": "S1"})
        info = manager.memory.save("task-a", info_type="tool_output", content="foreign source", source_step="S1")
        self.context.append_memory_event("task-b", "foreign", info_id=info["id"])
        packet = self.service.prepare_context_batch(task_id="task-b", worker_id="worker")
        self.assertEqual(packet["events"], [])
        self.context.set_info_status(info["id"], "stale")
        self.context.append_memory_event("task-a", "stale", info_id=info["id"])
        packet = self.service.prepare_context_batch(task_id="task-a", worker_id="worker2")
        self.assertFalse(any(item["info_id"] == info["id"] for item in packet["events"]))

    def test_m1_concurrent_event_producers_get_unique_contiguous_sequences(self):
        def append(index):
            return self.context.append_memory_event("concurrent", f"event-{index}", info_id=f"info-{index}")
        with ThreadPoolExecutor(max_workers=8) as pool:
            seqs = list(pool.map(append, range(40)))
        self.assertEqual(sorted(seqs), list(range(1, 41)))
        self.assertEqual(len({f"event-{i}" for i in range(40)}), 40)

    def test_m2_prefix_boundary_stays_stable_when_memory_changes(self):
        manager = JITContextManager(self.context, ContextSettings(enabled=True), task_id="prefix-task", owner="owner")
        manager.start_task(task_id="prefix-task", goal="inspect", constraints=[], acceptance=[], user_prompt="inspect",
                           instruction_event_id="prefix-instruction", first_step={"id": "S1"})
        messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "inspect"}]
        tools = [{"type": "function", "function": {"name": "memory_load"}}]
        first = manager.before_request(messages, tools, 1)
        manager.memory.save("prefix-task", info_type="tool_output", content="new evidence", source_step="S1")
        second = manager.before_request(messages, tools, 2)
        self.assertEqual(first.metrics["cache_prefix_digest"], second.metrics["cache_prefix_digest"])
        self.assertFalse(first.metrics["cache_prefix_hit"])
        self.assertTrue(second.metrics["cache_prefix_hit"])
        self.assertEqual(second.metrics["cache_prefix_hits"], 1)

    def test_m3_worker_commits_one_batch_off_main_path(self):
        bind_task(self.store, "worker-task")
        manager = JITContextManager(self.context, ContextSettings(enabled=True), task_id="worker-task", owner="owner")
        manager.start_task(task_id="worker-task", goal="inspect", constraints=[], acceptance=[], user_prompt="inspect",
                           instruction_event_id="worker-instruction", first_step={"id": "S1"})
        initial = self.context.claim_memory_events("worker-task", "setup")
        self.context.complete_memory_events("worker-task", "setup", initial[-1]["seq"], initial[-1]["lease_token"])
        observed = manager.record_tool_observation(call_id="c1", name="read_file", args={}, result="SQLite evidence", step_id="S1")
        worker = MemoryExtractionWorker(
            self.service, worker_id="memory-agent",
            decide=lambda packet: {"decisions": [{
                "owner_id": "alice", "project_id": "project-1", "scope": "project",
                "subject_id": "project-1", "memory_key": "database.primary",
                "title": "primary database", "content": "SQLite", "kind": "decision",
                "source_event_seq": next(item["seq"] for item in packet["events"] if item["info_id"] == observed["info_id"]),
                "evidence_refs": [f"info:{observed['info_id']}"]}]},
        )
        result = worker.process_task("worker-task")
        self.assertEqual(result["processed"], 1)
        recalled = self.service.recall("owner/repo", "database", actor="alice", project_id="project-1")
        self.assertTrue(recalled and recalled["memories"])
        self.assertEqual(self.store.list_memory_entries(repository="owner/repo", status="approved", limit=10)[0]["content"], "SQLite")

    def test_m3_worker_rejects_evidence_outside_claimed_batch(self):
        info = self.context_store_info("worker-task", "worker evidence")
        self.context.append_memory_event("worker-task", "event", info_id=info["id"])
        worker = MemoryExtractionWorker(self.service, worker_id="memory-agent",
                                        decide=lambda _packet: [{
                                            "title": "bad", "content": "bad", "source_event_seq": 1,
                                            "evidence_refs": ["info:foreign"],
                                        }])
        with self.assertRaises(MemoryDecisionError):
            worker.process_task("worker-task")

    def context_store_info(self, task_id, content):
        return ContextMemory(self.context, ContextSettings(enabled=True)).save(
            task_id, info_type="tool_output", content=content)

    def test_m4_recall_requires_explicit_scope_for_long_term_classes(self):
        for scope, key, content in (("resident", "editor", "Use concise explanations"),
                                    ("preference", "format", "Prefer Markdown tables")):
            self.service.commit_decision(
                repository="owner/repo", kind="convention", title=key, content=content,
                owner_id="alice", scope=scope, subject_id="alice", memory_key=key,
                source_event_seq=1,
            )
        resident = self.service.recall("owner/repo", "explanations", actor="alice",
                                      memory_scopes=["resident"])
        self.assertTrue(resident and all(item["title"] == "editor" for item in resident["memories"]))
        preference = self.service.recall("owner/repo", "Markdown", actor="alice",
                                         memory_scopes=["preference"])
        self.assertTrue(preference and all(item["title"] == "format" for item in preference["memories"]))
        self.assertIsNone(self.service.recall("owner/repo", "Markdown", actor="alice",
                                              memory_scopes=["resident"]))

    def test_m4_worker_pool_deduplicates_same_task_submission(self):
        calls = []
        worker = MemoryExtractionWorker(self.service, worker_id="memory-agent",
                                        decide=lambda packet: calls.append(packet) or [])
        pool = MemoryWorkerPool(worker, max_workers=1)
        try:
            first = pool.submit("empty-task")
            second = pool.submit("empty-task")
            self.assertIs(first, second)
            first.result(timeout=5)
            self.assertEqual(pool.active(), 0)
            self.assertEqual(pool.stats["failed"], 0)
        finally:
            pool.shutdown()

    def test_m5_worker_shadow_does_not_commit_or_advance_cursor(self):
        info = self.context_store_info("shadow-task", "candidate evidence")
        self.context.append_memory_event("shadow-task", "shadow-event", info_id=info["id"])
        worker = MemoryExtractionWorker(
            self.service, worker_id="shadow-agent", dry_run=True,
            decide=lambda packet: [{
                "owner_id": "alice", "scope": "resident", "subject_id": "alice",
                "title": "shadow preference", "content": "candidate", "source_event_seq": packet["events"][0]["seq"],
                "evidence_refs": [f"info:{info['id']}"],
            }],
        )
        result = worker.process_task("shadow-task")
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.store.list_memory_entries(repository="owner/repo", status="approved", limit=10), [])
        self.assertTrue(self.context.claim_memory_events("shadow-task", "shadow-agent"))

    def test_m3_model_agent_parses_and_enriches_scope_without_main_path(self):
        class Gateway:
            def complete_text(self, system, user, *, max_tokens):
                self.request = (system, user, max_tokens)
                return '{"decisions":[{"title":"database","content":"SQLite","source_event_seq":2,"evidence_refs":["info:i2"]}]}'
        gateway = Gateway()
        agent = MemoryDecisionAgent(gateway, repository="owner/repo", owner_id="alice",
                                    project_id="project-1")
        result = agent({"task_id": "task", "events": [{"seq": 2, "info_id": "i2"}]})
        self.assertEqual(result[0]["owner_id"], "alice")
        self.assertEqual(result[0]["scope"], "project")
        self.assertEqual(result[0]["subject_id"], "project-1")
        self.assertEqual(gateway.request[2], 700)

    def test_m6_scheduler_is_explicit_and_reuses_worker_pool(self):
        worker = MemoryExtractionWorker(self.service, worker_id="memory-agent",
                                        decide=lambda _packet: [])
        scheduler = MemoryBackgroundScheduler(MemoryWorkerPool(worker, max_workers=1))
        try:
            result = scheduler.enqueue("not-yet-created-task").result(timeout=5)
            self.assertEqual(result["processed"], 0)
        finally:
            scheduler.shutdown()

    def test_m6_scheduler_discovers_durable_events_and_stops_cleanly(self):
        info = self.context_store_info("scheduled-task", "scheduled evidence")
        self.context.append_memory_event("scheduled-task", "scheduled-event", info_id=info["id"])
        worker = MemoryExtractionWorker(self.service, worker_id="memory-agent",
                                        decide=lambda _packet: [])
        scheduler = MemoryBackgroundScheduler(
            MemoryWorkerPool(worker, max_workers=1), context_store=self.context,
            interval_seconds=0.5, max_tasks_per_tick=2)
        try:
            futures = scheduler.run_once()
            self.assertEqual(len(futures), 1)
            self.assertEqual(futures[0].result(timeout=5)["processed"], 1)
            self.assertEqual(scheduler.discover_task_ids(), [])
            self.assertEqual(scheduler.status()["discovered"], 1)
            scheduler.start()
            self.assertTrue(scheduler.running)
        finally:
            scheduler.shutdown()
        self.assertFalse(scheduler.running)

    def test_stage4_scene_tags_and_incremental_recall(self):
        self.service.commit_decision(
            repository="owner/repo", kind="convention", title="Python tests",
            content="Run pytest for Python changes", tags="python, testing",
            owner_id="alice", scope="preference", subject_id="alice",
            memory_key="tests.python", source_event_seq=1,
        )
        self.service.commit_decision(
            repository="owner/repo", kind="convention", title="PostgreSQL tests",
            content="Use the PostgreSQL contract suite", tags="postgres, testing",
            owner_id="alice", scope="preference", subject_id="alice",
            memory_key="tests.postgres", source_event_seq=2,
        )
        python = self.service.recall("owner/repo", "tests", actor="alice",
                                     memory_scopes=["preference"], scene_tags=["python"])
        self.assertEqual(python["memories"][0]["title"], "Python tests")
        self.assertEqual(python["scene_tags"], ["python"])
        excluded = self.service.recall("owner/repo", "tests", actor="alice",
                                       memory_scopes=["preference"],
                                       exclude_memory_ids=[python["memories"][0]["id"]])
        self.assertEqual(excluded["memories"][0]["title"], "PostgreSQL tests")
        self.assertTrue(excluded["incremental"])

    def test_stage4_auto_publish_is_scope_and_count_limited(self):
        bind_task(self.store, "publish-task")
        for index in (1, 2):
            info = self.context_store_info("publish-task", f"candidate {index}")
            self.context.append_memory_event("publish-task", f"publish-event-{index}", info_id=info["id"])
        worker = MemoryExtractionWorker(
            self.service, worker_id="publisher", publish_limit=1,
            publish_scopes=("resident",),
            decide=lambda packet: [{
                "owner_id": "alice", "scope": "resident", "subject_id": "alice",
                "memory_key": f"pref.{item['seq']}", "title": f"Preference {item['seq']}",
                "content": f"Value {item['seq']}", "source_event_seq": item["seq"],
                "evidence_refs": [f"info:{item['info_id']}"],
            } for item in packet["events"]],
        )
        result = worker.process_task("publish-task")
        self.assertEqual(result["processed"], 2)
        approved = self.store.list_memory_entries(repository="owner/repo", status="approved", limit=10)
        self.assertEqual(len(approved), 1)
        self.assertTrue(any(item.get("dry_run") for item in result["decisions"]))

    def test_stage4_forget_removes_memory_from_recall_but_keeps_audit_row(self):
        created = self.service.commit_decision(
            repository="owner/repo", kind="lesson", title="Forget me",
            content="obsolete preference", tags="obsolete", owner_id="alice",
            scope="preference", subject_id="alice", memory_key="obsolete",
            source_event_seq=1,
        )
        self.assertIsNotNone(self.service.recall("owner/repo", "obsolete", actor="alice"))
        forgotten = self.service.forget(created["id"])
        self.assertEqual(forgotten["status"], "forgotten")
        recalled = self.service.recall("owner/repo", "obsolete", actor="alice")
        self.assertTrue(recalled)
        self.assertEqual(recalled["memories"], [])
        self.assertEqual(self.store.list_memory_entries(repository="owner/repo", status="forgotten", limit=10)[0]["id"], created["id"])

    def test_stage4_recall_metrics_report_hit_rate_and_p95(self):
        self.service.commit_decision(
            repository="owner/repo", kind="lesson", title="Metrics lesson",
            content="metrics evidence", owner_id="alice", scope="resident",
            subject_id="alice", memory_key="metrics", source_event_seq=1,
        )
        self.service.recall("owner/repo", "metrics", actor="alice")
        # An unrelated query still loads Alice's resident memory. Bob has none.
        self.service.recall("owner/repo", "missing", actor="bob")
        metrics = self.service.recall_metrics()
        self.assertEqual(metrics["count"], 2)
        self.assertEqual(metrics["hits"], 1)
        self.assertEqual(metrics["misses"], 1)
        self.assertIsNotNone(metrics["latency_ms_p95"])


if __name__ == "__main__":
    unittest.main()
