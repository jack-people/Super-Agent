"""Repository contract tests for SQLite and PostgreSQL.

SQLite runs offline by default. PostgreSQL tests are opt-in and MUST use a
separate database whose name ends in ``_test``; tests truncate that database.

Run SQLite contracts:
    python -m unittest tests.test_repository_contract -v

Run both backends (PowerShell):
    $env:SUPER_AGENT_TEST_DATABASE_URL = "postgresql://super_agent_app@127.0.0.1:8001/super_agent_test"
    python -m unittest tests.test_repository_contract -v

Use PostgreSQL password handling already approved for the local environment
(e.g. an interactive/local libpq credential mechanism). Never commit credentials.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from super_agent.adapters.models import CallableModelGateway
from super_agent.application.dispatcher import Dispatcher
from super_agent.application.engine import Engine
from super_agent.application.evaluation import EvaluationPipeline
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store as SQLiteStore


class RepositoryContractMixin:
    def create_store_pair(self):
        raise NotImplementedError

    def setUp(self):
        self.store1, self.store2 = self.create_store_pair()
        self.config = Config(step_delay=0, max_attempts=3)
        self.engine = Engine(self.store1, self.config)

    def tearDown(self):
        for store in (getattr(self, "store2", None), getattr(self, "store1", None)):
            if store is not None:
                store.close()

    def event(self, external_id="contract-event"):
        return {
            "source": "manual",
            "external_id": external_id,
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "text": "Fix repository contract behavior",
            "addressed": True,
        }

    def test_project_delete_blocks_active_work_and_retires_retry(self):
        from super_agent.application.projects import ProjectService
        from super_agent.domain.errors import ProjectConflict, UserError

        with tempfile.TemporaryDirectory() as root:
            registry = ProjectService(self.store2, self.config, root)
            project = registry.create_managed_project(
                owner="local-user", source="manual", repository=self.config.repository, display_name="Sample",
            )
            args = (project["id"], "local-user", self.config.repository, project["binding_version"])
            event = dict(self.event("project-delete"), project_id=project["id"], thread_key="web:project-delete")
            task_id = self.engine.receive(event)["task_id"]
            with self.assertRaises(ProjectConflict):
                registry.archive_project(*args)
            claim = self.engine.claim("sample-worker")
            with self.assertRaises(ProjectConflict):
                registry.archive_project(*args)
            self.engine.finish(task_id, "failed", error="example", assignment_id=claim["assignment_id"])
            registry.archive_project(*args)
            with self.assertRaises(UserError):
                self.engine.retry(task_id)
            self.assertEqual(self.store1.task(task_id)["task"]["status"], "failed")
            self.assertTrue(Path(project["root_ref"]).is_dir())
            self.assertFalse(any(row["id"] == project["id"] for row in registry.list_projects("local-user")))

    def test_sidebar_delete_preserves_history_and_protects_active_work(self):
        from super_agent.domain.errors import UserError
        one = self.engine.receive(dict(self.event("first"), thread_key="web:sidebar"))
        self.engine.claim()
        self.engine.finish_managed(one["task_id"], "blocked", result=json.dumps({"snapshot_id": "s1"}))
        # Stage A/C require an explicit target for a resume; a bare "继续" is
        # only a local clarification and must not silently reopen prior work.
        link = self.engine.receive(dict(self.event("link"), thread_key="web:sidebar",
                                        text="确认关联任务 " + one["task_id"] + " 别名 sidebar"))
        self.assertEqual(link["work_id"], one["work_id"])
        two = self.engine.receive(dict(self.event("second"), thread_key="web:sidebar",
                                       text="继续 sidebar"))
        self.assertEqual(two["work_id"], one["work_id"])
        with self.assertRaises(UserError):
            self.store1.delete_sidebar_item("work", one["work_id"])
        self.assertEqual(len(self.store2.tasks(sidebar=True)), 2)
        self.engine.claim()
        self.engine.finish_managed(two["task_id"], "blocked")
        self.store1.delete_sidebar_item("task", two["task_id"])
        self.assertEqual([t["id"] for t in self.store2.tasks(sidebar=True)], [one["task_id"]])
        self.store1.delete_sidebar_item("work", one["work_id"])
        self.store1.delete_sidebar_item("work", one["work_id"])
        self.assertEqual(self.store2.tasks(sidebar=True), [])
        self.assertEqual(len(self.store2.tasks()), 2)
        self.assertEqual(self.store2.threads(sidebar=True), [])

    def test_sidebar_conversation_spans_goals_and_hides_only_its_rounds(self):
        first = self.engine.receive(dict(self.event("a"), thread_key="web:one"))
        self.engine.claim()
        self.engine.finish_managed(first["task_id"], "blocked")
        second = self.engine.receive(dict(self.event("b"), thread_key="web:one", text="从头开发独立任务"))
        self.assertNotEqual(first["work_id"], second["work_id"])
        tid = first["thread_id"]
        self.assertEqual({r["thread_id"] for r in self.store2.tasks(sidebar=True)}, {tid})
        from super_agent.domain.errors import UserError
        with self.assertRaises(UserError):
            self.store1.delete_sidebar_item("conversation", tid)
        self.engine.claim()
        self.engine.finish_managed(second["task_id"], "blocked")
        other = self.engine.receive(dict(self.event("c"), thread_key="web:other"))
        self.assertEqual(self.store1.delete_sidebar_item("conversation", tid)["count"], 2)
        self.assertEqual([r["id"] for r in self.store2.tasks(sidebar=True)], [other["task_id"]])
        self.assertEqual(len(self.store2.thread(tid)["tickets"]), 2)

    def test_sidebar_delete_standalone_conversation(self):
        event = self.engine.receive(dict(self.event("question"), thread_key="web:question", text="请说明"))
        tid = event["thread_id"]
        self.assertEqual(self.store2.threads(sidebar=True)[0]["id"], tid)
        self.store1.delete_sidebar_item("thread", tid)
        self.assertEqual(self.store2.threads(sidebar=True), [])
        self.assertEqual(self.store2.thread(tid)["thread"]["id"], tid)
        with self.store1.tx() as db:
            db.execute("UPDATE threads SET updated_at=? WHERE id=?", ("later", tid))
        self.assertEqual(self.store2.threads(sidebar=True)[0]["id"], tid)

    def test_work_item_survives_multiple_threads_and_restarts(self):
        import json
        from super_agent.infrastructure.work_items import migrate_work_items

        def send(key, text):
            return self.engine.receive(dict(self.event(key), source="feishu", text=text,
                                            thread_key="feishu:oc_test:" + key))

        first = send("start", "开发象棋游戏")
        self.engine.claim()
        self.engine.finish_managed(first["task_id"], "blocked", result=json.dumps({"snapshot_id": "s1"}))
        link = send("bind", "确认关联任务 " + first["task_id"] + " 别名 棋盘")
        self.assertEqual(link["work_id"], first["task_id"])
        second = send("second", "继续棋盘")
        self.assertEqual(second["decision"], "reopened")
        self.assertEqual(second["work_id"], first["task_id"])
        self.assertEqual(self.engine.claim()["previous_snapshot_id"], "s1")
        self.engine.finish_managed(second["task_id"], "blocked", result=json.dumps({"snapshot_id": "s2"}))
        third = send("third", "先告诉我象棋进度，再继续开发")
        self.assertEqual(third["decision"], "reopened")
        self.assertIn(second["task_id"], third["final_answer"])
        task = self.engine.claim()
        self.assertEqual(task["previous_snapshot_id"], "s2")
        self.assertIn("开发象棋游戏", task["router_plan"])
        self.assertEqual(task["work_id"], first["task_id"])
        # Normalize the store's backend tag to the token expected by the
        # migration helpers ("postgres"), so this shared contract also runs on
        # PostgreSQL instead of issuing SQLite PRAGMA statements.
        migration_backend = "postgres" if self.store1.backend == "postgresql" else "sqlite"
        with self.store1.tx() as db:
            db.execute("DELETE FROM work_tickets WHERE ticket_id=?", (third["task_id"],))
            migrate_work_items(db, migration_backend)
            migrate_work_items(db, migration_backend)
        self.assertEqual(send("query", "棋盘进度")["work_id"], first["task_id"])
        with self.store2.tx(write=False) as db:
            count = db.execute("SELECT count(*) AS n FROM work_tickets WHERE work_id=?",
                                           (first["task_id"],)).fetchone()["n"]
        self.assertEqual(count, 3)

    def test_project_inventory_and_legacy_migration_are_backend_portable(self):
        # Stage F: inventory/migration must run on both SQLite and PostgreSQL.
        # A literal '%' in a LIKE pattern breaks psycopg, so this shared
        # contract guards the parameterization fix.
        from super_agent.infrastructure.projects import (
            inventory_legacy_data,
            migrate_legacy_data,
        )

        # Insert a synthetic draft marker so drafts_total proves the LIKE
        # binding actually matches (not merely that the query does not raise).
        with self.store1.tx() as db:
            event_id = "stagef-draft-event"
            db.execute(
                "INSERT INTO events (id, source, external_id, repository, payload, decision, reason, created_at) "
                "VALUES (?, 'manual', ?, 'example/demo', '{}', 'accepted', 'stagef', '2026-12-17T00:00:00')",
                (event_id, "stagef-draft-event"),
            )
            db.execute(
                "INSERT INTO evaluations (id, trigger_id, decision, reason, model, created_at, plan_json) "
                "VALUES (?, ?, 'accepted', 'stagef', 'test', '2026-12-17T00:00:00', ?)",
                ("stagef-draft-eval", event_id, '{"requirements": {"items": []}}'),
            )

        with self.store1.tx(write=False) as db:
            inv = inventory_legacy_data(db)
        for key in ("threads_total", "tasks_total", "drafts_total", "mixed_threads"):
            self.assertIn(key, inv)
        self.assertGreaterEqual(inv["drafts_total"], 1)

        with self.store1.tx() as db:
            migrate_legacy_data(db, dry_run=True)
            first = migrate_legacy_data(db, dry_run=False)
            second = migrate_legacy_data(db, dry_run=False)
        self.assertEqual(first["threads_marked_unresolved"], second["threads_marked_unresolved"])

    def test_paused_result_is_released_without_rerunning(self):
        from super_agent.domain.errors import UserError
        from super_agent.application.progress import report
        def send(key, text):
            return self.engine.receive(dict(self.event(key), thread_key="pause:test", text=text))

        task = send("start", "开发棋盘")["task_id"]
        self.assertIn("已暂停", send("pause", "暂停任务")["final_answer"])
        other = Engine(self.store2, self.config)
        self.assertIsNone(other.claim())
        other.recover()
        self.assertIn("已暂停", send("query", "当前进度")["final_answer"])
        self.assertIn("恢复排队", send("continue", "恢复任务")["final_answer"])
        claimed = other.claim()
        self.assertEqual(claimed["id"], task)
        self.assertIn("已请求暂停", send("pause-running", "暂停一下")["final_answer"])
        self.assertEqual(self.store2.task(task)["task"]["status"], "pausing")
        with self.assertRaises(UserError):
            other.control(task, "resume")
        saved = json.dumps({"snapshot_id": "sample", "changed_files": ["board.js"],
                            "artifact": "test/report.json", "summary": "saved"})
        self.assertEqual(other.finish_managed(task, "ready_for_review", saved, workspace="test"), "paused")
        self.assertIsNone(other.claim())
        self.assertEqual(self.store1.task(task)["assignments"][0]["status"], "paused")
        self.assertEqual(self.store1.poll_assignment_events(claimed["assignment_id"]), [])
        with self.store2.tx(write=False) as db:
            info = report(db, task)
            self.assertIn("已记录工作区快照。", info["evidence"])
        self.assertIn("未重复运行", send("release", "恢复任务")["final_answer"])
        self.assertTrue(send("release", "恢复任务")["duplicate"])
        self.assertIsNone(other.claim())
        bundle = self.store1.task(task)
        self.assertEqual(bundle["task"]["status"], "ready_for_review")
        self.assertEqual(len(bundle["artifacts"]), 1)
        self.assertEqual(bundle["task"]["attempt"], 1)
        self.assertEqual(bundle["thread"]["last_snapshot_id"], "sample")
        self.assertEqual(bundle["assignments"][0]["status"], "succeeded")

    def test_pause_requires_valid_authority_and_recovers_conservatively(self):
        from super_agent.domain.errors import UserError
        item = self.engine.receive(dict(self.event("ticket"), thread_key="web:held"))
        task = item["task_id"]
        rejected = self.engine.receive(dict(self.event("denied"), text="暂停任务 " + task,
                                            actor="other", thread_key="web:held"))
        self.assertEqual(rejected["decision"], "rejected")
        self.engine.claim()
        self.engine.control(task, "pause")
        other = Engine(self.store2, self.config)
        other.recover()
        self.assertIsNone(other.claim())
        self.assertEqual(self.store1.task(task)["task"]["status"], "paused")
        self.assertEqual(other.control(task, "resume")["status"], "failed")
        self.assertIsNone(other.claim())
        other.retry(task)
        other.control(task, "pause")
        with self.store2.tx() as db:
            db.execute("UPDATE mandates SET expires_at=? WHERE ticket_id=?", ("2000-01-01T00:00:00+00:00", task))
        with self.assertRaises(UserError):
            self.engine.control(task, "resume")
        self.assertIsNone(other.claim())
        self.engine.cancel(task)
        self.assertEqual(self.store1.task(task)["task"]["status"], "cancelled")

    def test_paused_before_start_and_cancel_are_exclusive(self):
        from super_agent.domain.errors import UserError
        task = self.engine.receive(self.event("item"))["task_id"]
        self.engine.claim()
        self.engine.control(task, "pause")
        self.engine.finish_managed(task, "queued", stage=1)
        self.engine.control(task, "resume")
        resumed = self.engine.claim()
        self.assertEqual(resumed["attempt"], 1)
        self.assertEqual(resumed["checkpoint_stage"], 1)
        self.engine.control(task, "pause")
        self.engine.cancel(task)
        self.engine.finish_managed(task, "ready_for_review")
        self.assertEqual(self.store1.task(task)["task"]["status"], "cancelled")
        with self.assertRaises(UserError):
            self.engine.control(task, "resume")

    def test_event_duplicate_is_idempotent(self):
        first = self.engine.receive(self.event())
        second = self.engine.receive(self.event())
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(len(self.store1.events()), 1)
        self.assertEqual(len(self.store1.tasks()), 1)

    def test_concurrent_duplicate_event_is_idempotent_across_connections(self):
        engines = [Engine(self.store1, self.config), Engine(self.store2, self.config)]
        barrier = threading.Barrier(2)

        def receive(engine):
            barrier.wait(timeout=10)
            return engine.receive(self.event("cross-connection-duplicate"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(receive, engines))

        self.assertEqual(sum(not item["duplicate"] for item in results), 1)
        self.assertEqual(sum(item["duplicate"] for item in results), 1)
        self.assertEqual(len({item["task_id"] for item in results}), 1)
        self.assertEqual(len(self.store1.events()), 1)
        self.assertEqual(len(self.store1.tasks()), 1)

    def test_slow_evaluation_releases_store_and_rechecks_thread_created_during_wait(self):
        model_started = threading.Event()
        release_model = threading.Event()
        contexts = []

        def evaluate(_prompt, slow_input):
            contexts.append(slow_input.thread_context)
            if len(contexts) == 1:
                model_started.set()
                if not release_model.wait(timeout=10):
                    raise TimeoutError("test did not release routing model")
            return {"decision": "accepted", "reason": "test model accepted request"}

        config = Config(evaluator_fallback_to_rules=False)
        pending_engine = Engine(self.store1, config, evaluator=EvaluationPipeline(model_gateway=CallableModelGateway(evaluate)))
        other_engine = Engine(self.store2, self.config)
        pending_event = dict(self.event("slow-event"), thread_key="contract:shared", text="补充：复现步骤")
        first_event = dict(self.event("first-event"), thread_key=pending_event["thread_key"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(pending_engine.receive, pending_event)
            try:
                self.assertTrue(model_started.wait(timeout=5))
                first = pool.submit(other_engine.receive, first_event).result(timeout=5)
                claimed = pool.submit(self.engine.claim).result(timeout=5)
                self.assertEqual(claimed["id"], first["task_id"])
            finally:
                release_model.set()
            followup = pending.result(timeout=5)

        self.assertEqual(len(contexts), 1)
        self.assertIsNone(contexts[0])
        self.assertEqual(followup["decision"], "continued")
        self.assertEqual(followup["task_id"], first["task_id"])
        self.assertEqual(len(self.store1.tasks()), 1)

    def test_slow_rolling_summary_does_not_block_admission_or_replace_newer_context(self):
        summary_started = threading.Event()
        release_summary = threading.Event()

        class SummarizingGateway:
            def evaluate_trigger(self, _prompt, _slow_input):
                return {"decision": "accepted", "reason": "test model accepted request"}

            def complete_text(self, _system_prompt, _user_prompt, *, max_tokens):
                summary_started.set()
                release_summary.wait(timeout=10)
                return "summary of the first four events"

        config = Config(memory_thread_summary_threshold=4)
        slow_engine = Engine(self.store1, config, evaluator=EvaluationPipeline(model_gateway=SummarizingGateway()))
        first = self.engine.receive(dict(self.event("summary-first"), thread_key="contract:summary"))
        events = slow_engine.event_bus.subscribe(first["thread_id"])
        for external_id in ("summary-second", "summary-third"):
            self.engine.receive(dict(self.event(external_id), thread_key="contract:summary", text="补充：测试边界"))
        fourth = dict(self.event("summary-fourth"), thread_key="contract:summary", text="补充：第四条")
        fifth = dict(self.event("summary-fifth"), thread_key="contract:summary", text="补充：第五条")
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(slow_engine.receive, fourth)
            try:
                self.assertTrue(summary_started.wait(timeout=5))
                self.assertEqual(events.get_nowait()["type"], "thread.event")
                fifth_result = pool.submit(self.engine.receive, fifth).result(timeout=5)
                self.assertEqual(fifth_result["task_id"], first["task_id"])
            finally:
                release_summary.set()
            self.assertEqual(pending.result(timeout=5)["decision"], "continued")

        thread = self.store1.thread(first["thread_id"])
        self.assertEqual(len(thread["events"]), 5)
        self.assertFalse(thread["thread"]["summary"])

    def test_subscription_bypasses_model_memory_and_model_summary_but_delivers_to_worker(self):
        gateway = Mock()
        gateway.model_name = "test-router"
        gateway.evaluate_trigger.return_value = {"decision": "accepted", "reason": "initial request"}
        config = Config(memory_thread_summary_threshold=4, evaluator_fallback_to_rules=False)
        engine = Engine(self.store1, config, evaluator=EvaluationPipeline(model_gateway=gateway))
        first = engine.receive(dict(self.event("sub-first"), thread_key="contract:sub"))
        claimed = engine.claim()
        gateway.evaluate_trigger.reset_mock(side_effect=True)
        gateway.evaluate_trigger.side_effect = AssertionError("routing model must not run")
        gateway.complete_text.side_effect = AssertionError("summary model must not run")
        memory = Mock()
        engine.router.memory = memory
        bus = engine.event_bus.subscribe(first["thread_id"])
        engine.wake.clear()
        for index in range(3):
            followup = engine.receive(dict(self.event(f"sub-followup-{index}"), thread_key="contract:sub", kind="comment", text="补充：检查测试边界"))
        self.assertEqual(followup["decision"], "continued")
        self.assertEqual(followup["task_id"], first["task_id"])
        gateway.evaluate_trigger.assert_not_called()
        gateway.complete_text.assert_not_called()
        memory.recall.assert_not_called()
        self.assertEqual(bus.get_nowait()["type"], "thread.event")
        self.assertTrue(engine.wake.is_set())
        polled = self.store2.poll_assignment_events(claimed["assignment_id"])
        self.assertEqual([json.loads(item["payload"])["external_id"] for item in polled],
                         [f"sub-followup-{index}" for index in range(3)])
        self.assertEqual(self.store2.poll_assignment_events(claimed["assignment_id"]), [])
        self.assertEqual(len(self.store1.tasks()), 1)
        self.assertTrue(self.store1.thread(first["thread_id"])["thread"]["summary"])
        with self.store1.tx(write=False) as db:
            evaluation = db.execute("SELECT model FROM evaluations WHERE decision='continued'").fetchone()
        self.assertEqual(evaluation["model"], "subscription-fast-path")

    def test_unsubscribed_or_invalid_subscription_keeps_model_evaluation(self):
        cases = ("queued", "closed", "assignment", "attempt", "filter", "cancelled", "finished")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                model = Mock(return_value={"decision": "accepted", "reason": "normal semantic routing"})
                engine = Engine(self.store1, self.config, evaluator=EvaluationPipeline(model_gateway=CallableModelGateway(model)))
                key = "contract:invalid:" + case
                first = engine.receive(dict(self.event(f"invalid-{index}-first"), thread_key=key))
                if case == "queued":
                    # No subscription exists before claim. Leave this task terminal
                    # after the assertion so the next iteration claims its own task.
                    claimed = None
                else:
                    claimed = engine.claim()
                    self.assertEqual(claimed["id"], first["task_id"])
                    with self.store1.tx() as db:
                        if case == "closed":
                            db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (claimed["assignment_id"],))
                        elif case == "assignment":
                            db.execute("UPDATE assignments SET status='interrupted' WHERE id=?", (claimed["assignment_id"],))
                        elif case == "attempt":
                            db.execute("UPDATE assignments SET attempt_no=99 WHERE id=?", (claimed["assignment_id"],))
                        elif case == "filter":
                            db.execute("UPDATE subscriptions SET event_filter='ci' WHERE assignment_id=?", (claimed["assignment_id"],))
                        elif case == "cancelled":
                            db.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (first["task_id"],))
                    if case == "finished":
                        engine.finish_managed(first["task_id"], "ready_for_review")
                engine.receive(dict(self.event(f"invalid-{index}-followup"), thread_key=key, kind="comment"))
                self.assertEqual(model.call_count, 2)
                with self.store1.tx() as db:
                    db.execute("UPDATE tasks SET status='cancelled' WHERE status IN ('queued','running')")

    def test_direct_subscription_rejects_unauthorized_events_before_private_reads(self):
        first = self.engine.receive(dict(self.event("gate-first"), thread_key="contract:gate"))
        self.engine.claim()
        with patch.object(self.engine.router, "_subscription_target", wraps=self.engine.router._subscription_target) as target:
            for index, change in enumerate(({"actor": "outsider"}, {"repository": "other/repo"}, {"untrusted_fork": True})):
                result = self.engine.receive(dict(self.event(f"gate-denied-{index}"), thread_key="contract:gate", **change))
                self.assertEqual(result["decision"], "rejected")
                self.assertIsNone(result["thread_id"])
            target.assert_not_called()
        self.assertEqual(len(self.store1.thread(first["thread_id"])["events"]), 1)

    def test_subscription_closed_or_task_finished_between_snapshot_and_write_reroutes(self):
        for finish in (False, True):
            with self.subTest(finish=finish):
                model = Mock(return_value={"decision": "accepted", "reason": "normal rerouting"})
                engine = Engine(self.store1, self.config, evaluator=EvaluationPipeline(model_gateway=CallableModelGateway(model)))
                key = f"contract:race:{finish}"
                first = engine.receive(dict(self.event(key + ":first"), thread_key=key))
                claimed = engine.claim()
                ready, release = threading.Event(), threading.Event()
                admit = engine.router._admit

                def gated_admit(*args, **kwargs):
                    if kwargs.get("target") is not None and not ready.is_set():
                        ready.set()
                        if not release.wait(timeout=10):
                            raise TimeoutError("test did not release subscription admission")
                    return admit(*args, **kwargs)

                with patch.object(engine.router, "_admit", side_effect=gated_admit), ThreadPoolExecutor(max_workers=1) as pool:
                    # Stage A reserves "继续" for explicit recovery; an in-flight
                    # subscription update uses an explicit supplement instruction.
                    pending = pool.submit(engine.receive, dict(
                        self.event(key + ":followup"), thread_key=key, text="补充：检查当前任务边界"))
                    try:
                        self.assertTrue(ready.wait(timeout=5))
                        if finish:
                            Engine(self.store2, self.config).finish_managed(first["task_id"], "ready_for_review")
                        else:
                            with self.store2.tx() as db:
                                db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (claimed["assignment_id"],))
                    finally:
                        release.set()
                    result = pending.result(timeout=5)
                # The stale subscription target is retried once through the
                # normal model path after the race is observed.
                self.assertEqual(model.call_count, 2)
                if finish:
                    self.assertEqual(result["decision"], "clarify")
                    self.assertIsNone(result["task_id"])
                with self.store1.tx() as db:
                    db.execute("UPDATE tasks SET status='cancelled' WHERE status IN ('queued','running')")

    def test_concurrent_direct_duplicate_delivers_once_without_model(self):
        first = self.engine.receive(dict(self.event("direct-dupe-first"), thread_key="contract:direct-dupe"))
        claimed = self.engine.claim()
        model = Mock(side_effect=AssertionError("subscribed event must not call model"))
        cfg = Config(evaluator_fallback_to_rules=False)
        engines = [Engine(store, cfg, evaluator=EvaluationPipeline(model_gateway=CallableModelGateway(model)))
                   for store in (self.store1, self.store2)]
        barrier = threading.Barrier(2)

        def receive(engine):
            barrier.wait(timeout=5)
            return engine.receive(dict(self.event("direct-dupe-followup"), thread_key="contract:direct-dupe", text="补充：检查边界"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(receive, engines))
        model.assert_not_called()
        self.assertEqual(sum(result["duplicate"] for result in results), 1)
        self.assertEqual({result["task_id"] for result in results}, {first["task_id"]})
        self.assertEqual(len(self.store1.events()), 2)
        self.assertEqual(len(self.store1.poll_assignment_events(claimed["assignment_id"])), 1)
        self.assertEqual(self.store2.poll_assignment_events(claimed["assignment_id"]), [])

    def test_transaction_rolls_back_all_writes(self):
        with self.assertRaisesRegex(RuntimeError, "force rollback"):
            with self.store1.tx() as db:
                db.execute(
                    "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    ("rollback-event", "test", "rollback-1", "example/demo", "{}", "ignored", "test", None, "2026-01-01T00:00:00Z"),
                )
                raise RuntimeError("force rollback")
        with self.store1.tx(write=False) as db:
            row = db.execute(
                "SELECT COUNT(*) AS count FROM events WHERE id=?", ("rollback-event",)
            ).fetchone()
        self.assertEqual(int(row["count"]), 0)

    def test_database_enforces_event_idempotency_constraint(self):
        self.engine.receive(self.event())
        with self.assertRaises(Exception):
            with self.store1.tx() as db:
                db.execute(
                    "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    ("duplicate-id", "manual", "contract-event", "example/demo", "{}", "ignored", "test", None, "2026-01-01T00:00:00Z"),
                )
        self.assertEqual(len(self.store1.events()), 1)

    def test_same_store_claim_progress_and_cursor_are_consistent(self):
        event = dict(self.event("pooled-claim"), thread_key="contract:pooled")
        created = self.engine.receive(event)
        self.assertIsNone(self.engine.receipt("manual", event["external_id"], project_id="other-project"))
        self.assertEqual(self.engine.receipt("manual", event["external_id"], actor="local-user")["task_id"],
                         created["task_id"])
        barrier = threading.Barrier(4)

        def race(fn, index):
            barrier.wait(timeout=10)
            return fn(index)

        with ThreadPoolExecutor(4) as pool:
            def together(fn):
                return list(pool.map(lambda i: race(fn, i), range(4)))
            owners = [row for row in together(lambda _: self.engine.claim()) if row]
            self.assertEqual(len(owners), 1)
            assignment = owners[0]["assignment_id"]
            together(lambda i: self.store1.record_progress(assignment, output_bytes=(i + 1) * 100))
            progress = self.store1.assignments(created["task_id"])[0]
            self.assertEqual(progress["last_output_bytes"], 400)
            with patch("super_agent.infrastructure.store_queries.now", return_value="2000-01-01T00:00:00.000+00:00"):
                self.assertTrue(self.store1.heartbeat(assignment))
                self.assertTrue(self.store1.record_progress(assignment, output_bytes=500))
            latest = self.store1.assignments(created["task_id"])[0]
            self.assertGreaterEqual(latest["heartbeat_at"], progress["heartbeat_at"])
            self.assertGreaterEqual(latest["progress_at"], progress["progress_at"])
            self.engine.receive(dict(event, external_id="pooled-next", text="补充：检查边界"))
            results = together(lambda _: self.store1.poll_assignment_events(assignment))
            self.assertEqual(sum(map(len, results)), 1)

    def test_two_independent_connections_cannot_claim_same_task(self):
        created = self.engine.receive(self.event("concurrent-claim"))
        barrier = threading.Barrier(2)
        dispatchers = [Dispatcher(self.store1, self.config), Dispatcher(self.store2, self.config)]

        def claim(dispatcher):
            barrier.wait(timeout=10)
            return dispatcher.claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, dispatchers))

        owners = [item for item in results if item is not None]
        self.assertEqual(len(owners), 1, f"expected one claim owner, got {results!r}")
        self.assertEqual(owners[0]["id"], created["task_id"])
        assignments = self.store1.assignments(created["task_id"])
        self.assertEqual(len(assignments), 1)
        self.assertEqual(assignments[0]["status"], "running")

    def _status_changed(self, task_id):
        with self.store1.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,),
            ).fetchall()
        return [json.loads(row["payload"])["status"] for row in rows]

    def _assignment_map(self, task_id):
        return {row["id"]: row for row in self.store1.assignments(task_id)}

    def test_stale_assignment_finish_and_heartbeat_are_rejected(self):
        created = self.engine.receive(self.event("stale-assignment-contract"))
        task_id = created["task_id"]
        first = self.engine.claim("worker-a")
        self.assertEqual(self.store1.task(task_id)["task"]["current_assignment_id"], first["assignment_id"])
        self.engine.recover()
        self.assertEqual(self.store1.task(task_id)["task"]["status"], "queued")
        self.assertIsNone(self.store1.task(task_id)["task"]["current_assignment_id"])
        second = self.engine.claim("worker-b")
        self.assertNotEqual(first["assignment_id"], second["assignment_id"])
        self.assertEqual(self.store1.task(task_id)["task"]["current_assignment_id"], second["assignment_id"])
        outbox_before = len(self._status_changed(task_id))

        # A stale assignment cannot finish the task, refresh liveness or emit events.
        old_before = self._assignment_map(task_id)[first["assignment_id"]]
        self.assertIsNone(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "stale"}),
            assignment_id=first["assignment_id"],
        ))
        self.assertFalse(self.engine.heartbeat(task_id, first["assignment_id"],
                                               output_bytes=99, force_progress=True))
        self.assertFalse(self.store1.record_progress(first["assignment_id"],
                                                     output_bytes=99, force_progress=True))
        task = self.store1.task(task_id)["task"]
        self.assertEqual(task["status"], "running")
        self.assertIsNone(task["result"])
        self.assertEqual(task["current_assignment_id"], second["assignment_id"])
        assignments = self._assignment_map(task_id)
        self.assertEqual(assignments[first["assignment_id"]]["status"], "interrupted")
        self.assertEqual(assignments[second["assignment_id"]]["status"], "running")
        old_after = assignments[first["assignment_id"]]
        self.assertEqual(old_after["heartbeat_at"], old_before["heartbeat_at"])
        self.assertEqual(old_after["progress_at"], old_before["progress_at"])
        self.assertEqual(old_after["last_output_bytes"], old_before["last_output_bytes"])
        self.assertEqual(len(self._status_changed(task_id)), outbox_before)

        # The current assignment can still heartbeat and finish exactly once.
        self.assertIs(self.engine.heartbeat(task_id, second["assignment_id"],
                                            output_bytes=50, force_progress=True), True)
        current = self._assignment_map(task_id)[second["assignment_id"]]
        self.assertEqual(current["last_output_bytes"], 50)
        self.assertIsNotNone(current["effective_progress_at"])
        self.assertEqual(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "B result"}),
            assignment_id=second["assignment_id"],
        ), "ready_for_review")
        task = self.store1.task(task_id)["task"]
        self.assertEqual(task["status"], "ready_for_review")
        self.assertIsNone(task["current_assignment_id"])
        self.assertEqual(self._assignment_map(task_id)[second["assignment_id"]]["status"], "succeeded")
        self.assertEqual(len(self._status_changed(task_id)), outbox_before + 1)
        # Duplicate and unknown completions are rejected without side effects.
        self.assertIsNone(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "duplicate"}),
            assignment_id=second["assignment_id"],
        ))
        self.assertIsNone(self.engine.finish(
            task_id, "failed", error="forged", assignment_id="not-an-assignment",
        ))
        self.assertEqual(len(self._status_changed(task_id)), outbox_before + 1)

    def test_stale_completion_before_next_claim_and_control_ownership(self):
        created = self.engine.receive(self.event("stale-before-claim-contract"))
        task_id = created["task_id"]
        first = self.engine.claim("worker-a")
        self.engine.recover()
        self.assertEqual(self.store1.task(task_id)["task"]["status"], "queued")
        self.assertIsNone(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "too late"}),
            assignment_id=first["assignment_id"],
        ))
        self.assertEqual(self.store1.task(task_id)["task"]["status"], "queued")
        self.assertIsNone(self.store1.task(task_id)["task"]["result"])
        second = self.engine.claim("worker-b")
        self.assertEqual(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "B ok"}),
            assignment_id=second["assignment_id"],
        ), "ready_for_review")
        self.assertEqual(self._status_changed(task_id), ["ready_for_review"])

        # Retry clears ownership; the previous attempt cannot finish attempt 2.
        failed = self.engine.receive(self.event("retry-ownership-contract"))
        failed_id = failed["task_id"]
        attempt1 = self.engine.claim("worker-a")
        self.assertEqual(self.engine.finish(
            failed_id, "failed", error="boom", assignment_id=attempt1["assignment_id"],
        ), "failed")
        self.assertIsNone(self.store1.task(failed_id)["task"]["current_assignment_id"])
        self.engine.retry(failed_id)
        self.assertEqual(self.store1.task(failed_id)["task"]["status"], "queued")
        attempt2 = self.engine.claim("worker-b")
        self.assertEqual(attempt2["attempt"], 2)
        self.assertEqual(self.store1.task(failed_id)["task"]["current_assignment_id"],
                         attempt2["assignment_id"])
        self.assertIsNone(self.engine.finish(
            failed_id, "ready_for_review", result=json.dumps({"summary": "old attempt"}),
            assignment_id=attempt1["assignment_id"],
        ))
        self.assertEqual(self.store1.task(failed_id)["task"]["status"], "running")
        self.assertEqual(self.engine.finish(
            failed_id, "ready_for_review", result=json.dumps({"summary": "attempt 2"}),
            assignment_id=attempt2["assignment_id"],
        ), "ready_for_review")
        self.assertEqual(self._status_changed(failed_id), ["failed", "ready_for_review"])

        # Queued cancel clears ownership and leaves nothing claimable.
        queued = self.engine.receive(self.event("cancel-ownership-contract"))
        self.engine.cancel(queued["task_id"])
        self.assertEqual(self.store1.task(queued["task_id"])["task"]["status"], "cancelled")
        self.assertIsNone(self.store1.task(queued["task_id"])["task"]["current_assignment_id"])
        self.assertIsNone(self.engine.claim("worker-c"))


class SQLiteRepositoryContractTests(RepositoryContractMixin, unittest.TestCase):
    def create_store_pair(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="super-agent-contract-")
        path = Path(self._temporary.name) / "contract.sqlite"
        self.addCleanup(self._temporary.cleanup)
        return SQLiteStore(path), SQLiteStore(path)


class PostgreSQLRepositoryContractTests(RepositoryContractMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ.get("SUPER_AGENT_TEST_DATABASE_URL", "").strip()
        if not cls.dsn:
            raise unittest.SkipTest("set SUPER_AGENT_TEST_DATABASE_URL to a dedicated *_test database")
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict
        except ImportError as exc:
            raise unittest.SkipTest("PostgreSQL contract tests require psycopg 3") from exc
        params = conninfo_to_dict(cls.dsn)
        dbname = params.get("dbname") or params.get("database") or ""
        if not dbname.lower().endswith("_test"):
            raise unittest.SkipTest(
                "safety guard: PostgreSQL contract tests only run against a database ending in _test"
            )
        cls.PostgresStore = __import__(
            "super_agent.infrastructure.postgres_store", fromlist=["PostgresStore"]
        ).PostgresStore

    def create_store_pair(self):
        store1 = self.PostgresStore(self.dsn)
        try:
            # The dedicated *_test database is disposable. Clear only its tables.
            with store1.tx() as db:
                db.execute(
                    "TRUNCATE TABLE assignment_attempts, subscriptions, assignments, artifacts, "
                    "mandates, tickets, thread_events, threads, evaluations, outbox, logs, tasks, events, "
                    "rsi_metrics, rsi_experiments RESTART IDENTITY CASCADE"
                )
            store2 = self.PostgresStore(self.dsn)
            return store1, store2
        except BaseException:
            store1.close()
            raise


if __name__ == "__main__":
    unittest.main()
