"""Offline capture contract. No external models, channels or production data."""
from contextlib import closing
from dataclasses import replace
from io import BytesIO
import json
import sqlite3
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from super_agent import model_management as models
from super_agent.adapters.codex_cli import CodexClient
from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.application.evaluation import EvaluationPipeline, EventDecision
from super_agent.application.outbox import OutboxDispatcher
from super_agent.infrastructure import capture, journal, journal_consumer as feed
from super_agent.runtime.model_worker import OpenAICompatibleChatClient, run_tool_loop
from super_agent.runtime.worker_budget import WorkerBudget, task_token_usage
from tests import test_batching_wiring as batching
from tests import test_persistent_inbox as intake


def response():
    return BytesIO(json.dumps({"choices": [{"message": {"content": "done", "reasoning_content": "invisible"}}],
                               "usage": {"prompt_tokens": 17, "completion_tokens": 4}}).encode())


class Contract(intake.ReceiptFixture):
    def setUp(self):
        super().setUp()
        self.store = self.first.store
        self.scope = journal.Scope(self.store, self.tag, "manual", self.config.repository, "alice")
        self.ledger = self.path.parent / "worker-budget.sqlite"

    def history(self, **override):
        params = dict(trace=self.tag, actor="alice", channel="manual", repository=self.config.repository,
                      bodies=True, project=self.scope.project)
        with self.other.store.tx(write=False) as db:
            return journal.timeline(db, **{**params, **override})

    def attempts(self):
        return self.rows("SELECT c.model_role,c.legacy_role,c.operation,c.status AS outcome,a.*,u.input_tokens,u.output_tokens "
                         "FROM model_calls c JOIN interaction_events e ON e.interaction_id=c.interaction_id "
                         "JOIN model_call_attempts a ON a.call_id=c.call_id JOIN model_usage u "
                         "ON a.attempt_id=u.attempt_id WHERE e.trace_id=? ORDER BY a.attempt_no", self.tag)

    def test_roles_failure_cancellation_no_session_log_and_scope(self):
        intake.ReceiptContract.project(self)
        self.scope.project = self.tag

        def synthetic(prompt):
            return {"content": "visible", "reasoning_content": "invisible",
                    "usage": {"prompt_tokens": 7, "completion_tokens": 2}}

        with journal.bind(self.scope):
            for role in models.ROLES:
                capture.invoke(role, synthetic, {"prompt": "visible", "cookie": "excluded"})
            with self.assertRaises(TimeoutError):
                capture.invoke("summary", Mock(side_effect=TimeoutError("excluded")))
            with self.assertRaises(KeyboardInterrupt):
                capture.invoke("watchdog", Mock(side_effect=KeyboardInterrupt()))
        rows = self.attempts()
        self.assertEqual({r["legacy_role"] for r in rows}, set(models.ROLES))
        self.assertEqual({r["model_role"] for r in rows},
                         {"router", "worker", "verifier", "memory", "planner", "watchdog"})
        self.assertEqual({r["operation"] for r in rows}, {
            "execute_task", "analyze_requirements", "route_intent", "plan_router_tool", "compact_context",
            "verify_step", "generate_test_case", "review_delivery", "summarize_thread", "extract_memory",
            "diagnose_progress", "plan_improvement", "evaluate_experiment"})
        self.assertEqual(sum(r["input_tokens"] or 0 for r in rows), 7 * len(models.ROLES))
        self.assertEqual({r["status"] for r in rows}, {"succeeded", "unknown", "cancelled"})
        events = self.history()
        self.assertEqual(len([e for e in events if e["kind"] == "model.succeeded"]), len(models.ROLES))
        self.assertNotIn("invisible", str(events))
        self.assertNotIn("excluded", str(events))
        self.assertNotIn("body", self.history(bodies=False)[0])
        for forbidden in (dict(actor="bob"), dict(project=None), dict(channel="github"), dict(repository="other")):
            self.assertEqual(self.history(**forbidden), [])
        with self.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (self.tag,))
        self.assertEqual(self.history(), [])

    def test_retry_actual_payload_single_accounting_and_missing_ledger(self):
        config = replace(self.config, evaluator_endpoint="https://example.invalid/v1", evaluator_model="demo")
        replies = [HTTPError("unused", 503, "unavailable", {}, BytesIO(b"")), response()]
        sent = []

        def send(request, **kwargs):
            # The attempt has committed before the first byte can leave the process.
            sent.append(json.loads(request.data))
            self.assertEqual(self.attempts()[-1]["status"], "started")
            value = replies.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with journal.bind(self.scope), models.model_session(self.path.parent, config, self.tag), \
                patch("urllib.request.urlopen", side_effect=send), patch("super_agent.adapters.models.time.sleep"):
            client = models.gateway(config, "summary", HttpJsonModelGateway)
            self.assertEqual(client.complete_text("system", "user"), "done")
        a, b = self.attempts()
        self.assertEqual((a["status"], b["status"], a["call_id"]), ("failed", "succeeded", b["call_id"]))
        self.assertEqual([a["attempt_no"], b["attempt_no"]], [1, 2])
        self.assertEqual([e["body"] for e in self.history() if e["kind"] == "attempt.started"], sent)
        self.assertEqual(task_token_usage(self.ledger, [self.tag])[self.tag]["total_tokens"], 21)
        report = feed.reconcile(self.store, self.ledger, grace=0)
        self.assertEqual(report[b["attempt_id"]], "matched")
        self.assertNotIn("invisible", str(self.history()))
        with journal.bind(self.scope), patch("urllib.request.urlopen", return_value=response()):
            client.complete_text("new", "user")
        self.assertIn("missing", feed.reconcile(self.store, self.path.parent / "absent", grace=0).values())

    def test_reservation_and_interruption_never_repeat_send(self):
        client = OpenAICompatibleChatClient(endpoint="https://example.invalid/v1", api_key="", model="demo")
        budget = WorkerBudget(self.ledger, self.tag, self.config, provider="demo")
        with journal.bind(self.scope), patch("urllib.request.urlopen", return_value=response()) as send:
            with patch.object(journal.Scope, "event", side_effect=RuntimeError("unavailable")):
                with self.assertRaises(RuntimeError):
                    client.complete([], budget=budget)
            with patch.object(budget, "reserve", side_effect=RuntimeError("quota")):
                with self.assertRaises(RuntimeError):
                    client.complete([], budget=budget)
            send.assert_not_called()
            with patch.object(journal, "after"):  # process lost after settlement
                self.assertEqual(client.complete([], budget=budget)["content"], "done")
            with self.store.tx() as db:
                db.execute("UPDATE model_call_attempts SET started_at='2000' WHERE call_id IN "
                           "(SELECT call_id FROM model_calls WHERE interaction_id IN "
                           "(SELECT interaction_id FROM interaction_events WHERE trace_id=?))", (self.tag,))
            feed.recover(self.store)
            feed.recover(self.store)
            send.assert_called_once()
        self.assertIn("unknown", {r["status"] for r in self.attempts()})
        self.assertEqual([e["kind"] for e in self.history()].count("attempt.unresolved"), 1)
        with closing(sqlite3.connect(self.ledger)) as db:
            attempt, pending, total = db.execute("SELECT attempt_id,pending,tokens FROM charges").fetchone()
        self.assertEqual((pending, total), (0, 21))
        self.assertEqual(feed.reconcile(self.store, self.ledger, grace=0)[attempt], "ledger_only")

    def test_cli_unknown_usage_and_nested_redaction(self):
        client = CodexClient("demo", max_tokens=100, timeout=10)

        def launch(*args, **kwargs):
            for value in [{"type": "item.completed", "item": {"type": "agent_message",
                           "text": json.dumps({"content": "ok", "tool_calls": []})}}, {"type": "turn.completed"}]:
                kwargs["stdout"].write((json.dumps(value) + "\n").encode())
            return Mock(returncode=0, poll=lambda: 0)

        with journal.bind(self.scope), patch("super_agent.adapters.codex_cli.executable", return_value="demo"), \
                patch("super_agent.adapters.codex_cli.Popen", side_effect=launch):
            client.complete([{"role": "user", "content": '{"password":"excluded"}',
                              "reasoning_content": "invisible"}])
        attempt, = self.attempts()
        self.assertIsNone(attempt["input_tokens"])
        self.assertEqual(attempt["provider"], "codex")
        events = str(self.history())
        self.assertIn("internal_prompt", events)
        self.assertNotIn("excluded", events)
        self.assertNotIn("invisible", events)

    def test_tool_proposal_block_failure_success_and_crash(self):
        client = Mock()
        client.complete.side_effect = [
            {"tool_calls": [{"id": str(n), "name": "read", "arguments": args}
                            for n, args in enumerate(["bad", "{}", "{}"])]},
            {"content": "done"}]
        execute = Mock(side_effect=['{"exit_code": 1}', '{"ok": true}'])
        with journal.bind(self.scope):
            run_tool_loop(client=client, system_prompt="demo", user_prompt="demo", tools=[{}],
                          execute_tool=execute, max_steps=4, deadline=time.monotonic()+30)
            lost = capture.Tool("write", {"path": "demo"}, permission=7, step="S1")
            lost.start("intent")
        self.assertEqual(execute.call_count, 2)
        starts = [e["body"] for e in self.history() if e["kind"] == "model.started"]
        self.assertEqual([e["turn"] for e in starts], [1, 2])
        self.assertFalse(any(e["summary_only"] for e in starts))
        with self.store.tx() as db:
            db.execute("UPDATE interaction_events SET recorded_at='2000' WHERE interaction_id=?", (lost.event,))
        feed.recover(self.store)
        rows = self.rows("SELECT t.* FROM tool_calls t JOIN interaction_events e "
                         "ON t.interaction_id=e.interaction_id WHERE e.trace_id=?", self.tag)
        self.assertEqual({r["status"] for r in rows}, {"blocked", "failed", "succeeded", "unknown"})
        self.assertTrue(all(r["call_id"] for r in rows))
        self.assertEqual({r["intent_ref"] for r in rows if r["status"] == "unknown"}, {"intent"})

    def test_body_policy_missing_expired_and_metadata(self):
        with journal.bind(self.scope):
            journal.note("sample", {"url": "postgresql://demo:placeholder@host/db", "api_key": "excluded",
                                    "data": ["cookie: excluded", "<think>excluded</think>", "visible"]})
            with patch.object(journal, "MAX_BYTES", 5):
                journal.note("large", "0123456789")
            with patch.object(journal, "_encode", side_effect=ValueError):
                journal.note("unavailable", "excluded")
        events = self.history()
        self.assertEqual({e["redaction_state"] for e in events}, {"oversize", "redacted", "missing"})
        self.assertNotIn("placeholder", str(events))
        self.assertNotIn("excluded", str(events))
        self.assertIn("visible", str(events))
        with self.store.tx() as db:
            db.execute("UPDATE interaction_contents SET expires_at='2000' WHERE interaction_id IN "
                       "(SELECT interaction_id FROM interaction_events WHERE trace_id=?)", (self.tag,))
        self.assertNotIn("visible", str(self.history()))
        feed.recover(self.store)
        self.assertEqual({e["redaction_state"] for e in self.history()}, {"expired"})

    def test_no_new_send_after_settlement_error(self):
        from super_agent.runtime.model_worker import ModelWorkerError
        client = OpenAICompatibleChatClient(endpoint="https://example.invalid/v1", api_key="", model="demo")
        budget = WorkerBudget(self.ledger, self.tag, self.config)
        with journal.bind(self.scope), patch("urllib.request.urlopen", return_value=response()) as send, \
                patch.object(budget, "settle", side_effect=OSError("excluded")):
            with self.assertRaisesRegex(ModelWorkerError, "settlement"):
                client.complete([], budget=budget)
            send.assert_called_once()
        attempt, = self.attempts()
        self.assertEqual(attempt["input_tokens"], 17)
        self.assertNotIn("excluded", str(self.history()))
        self.assertEqual(feed.reconcile(self.store, self.ledger, grace=0)[attempt["attempt_id"]], "unknown")

    def test_refused_event_is_metadata_only(self):
        result = self.first.engine.receive(self.event(actor="denied", text="excluded"))
        self.assertEqual(result["decision"], "rejected")
        row, = self.rows("SELECT e.kind,c.content_ref FROM interaction_events e LEFT JOIN interaction_contents c "
                         "ON c.interaction_id=e.interaction_id WHERE e.repository=?", self.scope.repository)
        self.assertEqual(row, {"kind": "router.rejected", "content_ref": None})

    def test_consumer_fence_rollback_retry_and_no_feedback(self):
        consumer = feed.Consumer("memory", "trial", "1", self.scope.repository)
        with self.store.tx() as db:
            self.scope.event(db, "router.input", self.tag, "visible")
            self.scope.event(db, "model.succeeded", self.tag, "derived")
            old, = consumer.claim(db, seconds=-1)
        with self.other.store.tx() as db:
            item, = consumer.claim(db)
            self.assertFalse(consumer.finish(db, old))
            self.assertTrue(consumer.finish(db, item, retry_at="2000"))
        with self.store.tx() as db:
            item, = consumer.claim(db)
        with self.assertRaises(RuntimeError), self.store.tx() as db:
            consumer.finish(db, item, apply=Mock(side_effect=RuntimeError("abort")))
        with self.store.tx() as db:
            self.assertTrue(consumer.finish(db, item))
            self.assertFalse(consumer.finish(db, item))
            self.assertFalse(consumer.claim(db))
            self.assertEqual(len(replace(consumer, mode="live").claim(db)), 1)
            self.assertEqual(len(replace(consumer, name="export").claim(db)), 2)

    def test_generation_publication_delivery_and_retry(self):
        self.evaluator.evaluate = Mock(return_value=EventDecision("answered", "rule", final_answer="answer"))
        rid = self.first.accept(self.event())["receipt_id"]
        result = self.dispatch(rid)
        self.assertFalse(result.get("task_id"))
        row, = self.rows("SELECT id FROM outbox WHERE aggregate_id=? AND topic='thread.answered'", result["thread_id"])
        self.store.acknowledge_outbox(row["id"])
        key, _ = self.store.enqueue_outbound_delivery(
            outbox_id=row["id"], ticket_id=None, thread_id=result["thread_id"], channel=self.tag, milestone="done",
            dedupe_key=self.tag, payload_json="{}", rendered_body="answer", status="pending")
        adapter = Mock()
        adapter.name = self.tag
        adapter.deliver.side_effect = [TimeoutError("excluded"), Mock(delivered=True)]
        dispatcher = OutboxDispatcher(self.store, channels=[adapter], config=self.config)
        self.assertEqual(dispatcher._pump_channel_deliveries(), 0)
        self.store.requeue_outbound_delivery(key)
        self.assertEqual(dispatcher._pump_channel_deliveries(), 1)
        self.store.complete_outbound_delivery(key)
        events = self.history(trace=rid)
        kinds = [e["kind"] for e in events]
        for kind in ("router.input", "router.answer", "outbox.published", "delivery.failed", "delivery.confirmed"):
            self.assertEqual(kinds.count(kind), 1, kinds)
        self.assertNotIn("excluded", str(events))
        self.history(trace=rid)
        self.assertEqual(adapter.deliver.call_count, 2)

    def test_task_binding_stale_finish_and_followup_result(self):
        rid = self.first.accept(self.event())["receipt_id"]
        task = self.dispatch(rid)["task_id"]
        with patch.object(self.store, "next_queued_task", side_effect=lambda db: db.execute(
                "SELECT * FROM tasks WHERE id=?", (task,)).fetchone()):
            assignment = self.first.engine.claim()["assignment_id"]
        with journal.for_task(self.other.store, task, assignment, 1):
            capture.invoke("executor", lambda: "draft")
        for owner in ("stale", assignment, assignment):
            self.first.engine.finish(task, "completed", json.dumps({"summary": "final"}), assignment_id=owner)
        events = self.history(trace=rid)
        result, = [e for e in events if e["kind"].startswith("execution.")]
        self.assertEqual(result["assignment_id"], assignment)
        self.assertIn("final", str(result))
        self.assertIn("draft", str(events))
        self.assertEqual(len([e for e in events if e["kind"] == "execution.completed"]), 1)

    def test_batch_membership_total_and_separate_projects(self):
        class Gateway(batching.RecordingGateway):
            def evaluate_trigger(self, prompt_bundle, slow_input):
                data = super().evaluate_trigger(prompt_bundle, slow_input)
                return dict(data, usage=dict(prompt_tokens=31, completion_tokens=7))

        gateway = Gateway(shuffle=True)
        pipeline = EvaluationPipeline(model_gateway=gateway)
        config = batching._config(repository=self.config.repository)
        scopes = [replace(self.scope, trace=self.tag+str(i)) for i in range(2)]

        def run(i):
            with journal.bind(scopes[i]):
                return pipeline.evaluate(self.event(str(i), text="请开发登录页面" + str(i), thread_key=None), config)
        batching._run_together(2, run)
        self.assertEqual(gateway.sizes(), [2])
        for i in range(2):
            events = self.history(trace=scopes[i].trace)
            self.assertEqual({e["kind"] for e in events}, {"batch.input", "batch.result"})
            self.assertNotIn("请开发登录页面" + str(1-i), str(events))
        totals = self.rows("SELECT DISTINCT u.attempt_id,u.input_tokens FROM interaction_events e "
                           "JOIN event_relations r ON r.origin_id=e.interaction_id "
                           "JOIN model_calls c ON c.interaction_id=r.target_id "
                           "JOIN model_call_attempts a ON a.call_id=c.call_id "
                           "JOIN model_usage u ON u.attempt_id=a.attempt_id WHERE e.repository=?", self.scope.repository)
        self.assertEqual([r["input_tokens"] for r in totals], [31])
        scopes[1].project = "other"
        batching._run_together(2, run)
        self.assertEqual(sorted(gateway.sizes()), [1, 1, 2])


class SQLiteCapture(Contract, unittest.TestCase):
    def open_store(self):
        return intake.Store(self.path)


class PostgresCapture(intake.PostgresFixture, Contract, unittest.TestCase):
    def test_reverse_commit_does_not_skip_late_event(self):
        consumer = feed.Consumer("export", "live", "1", self.scope.repository)
        with self.store.tx() as first:
            earlier, _ = self.scope.event(first, "router.input", self.tag, "first")
            with self.other.store.tx() as second:
                later, _ = self.scope.event(second, "router.input", self.tag+"2", "second")
            with self.other.store.tx() as second:
                item, = consumer.claim(second)
                self.assertEqual(item["interaction_id"], later)
                self.assertTrue(consumer.finish(second, item))
        with self.other.store.tx() as db:
            late, = consumer.claim(db)
            self.assertEqual(late["interaction_id"], earlier)
            self.assertTrue(consumer.finish(db, late))
            self.assertEqual(consumer.claim(db), [])
