"""Recovery, urgent controls, per-recipient acknowledgement and late replies."""
import subprocess
import sys
import unittest
from unittest.mock import patch

from super_agent.application.inbox import ReceiptUnavailable
from super_agent.domain.errors import UserError
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.model_worker import run_tool_loop
from super_agent.runtime.workers import execution_state
from tests import test_persistent_inbox as intake


class Recovery(intake.ReceiptFixture):
    def create(self, key="1", **kwargs):
        return self.dispatch(self.first.accept(self.event(key, **kwargs))["receipt_id"])

    def claim(self, task):
        # Other tests can leave unrelated queued tasks in the same disposable PG database.
        def select(db):
            return db.execute("SELECT * FROM tasks WHERE id=? AND status='queued'", (task,)).fetchone()
        with patch.object(self.first.store, "next_queued_task", side_effect=select):
            return self.first.engine.claim()["assignment_id"]

    def manager(self, task, assignment):
        manager = JITContextManager(ContextStore(self.first.store), owner=assignment, project=self.config.repository)
        manager.start_task(task_id=task, goal="export", constraints=[], acceptance=["valid"],
                           first_step={"id": "s1", "objective": "initial"}, user_prompt="export",
                           instruction_event_id="init-" + task)
        manager.sync_instructions()
        return manager

    def test_control_preempts_slow_route_and_stale_model_without_redelivery(self):
        task = self.create()["task_id"]
        assignment = self.claim(task)
        manager = self.manager(task, assignment)
        blocked = self.first.accept(self.event("2"))
        claim = self.first.repository.claim(blocked["receipt_id"])
        urgent = self.event("3", text="只读，不改代码", kind="comment")
        results = []
        effects = []

        def complete(messages, tools):
            if not results:
                results.append(self.other.accept(urgent))
                return {"content": "stale", "tool_calls": [
                    {"name": "write_file", "id": "bad", "arguments": "{}"}]}
            return {"content": "current", "tool_calls": []}

        def cancelled():
            return False
        cancelled.execution_state = lambda: execution_state(self.first.engine, task, assignment)
        client = type("Client", (), {"complete": staticmethod(complete)})()
        result = run_tool_loop(client=client, system_prompt="test", user_prompt="export",
                               tools=[], execute_tool=lambda *args: effects.append(args), max_steps=3,
                               deadline=1e12, context_manager=manager, cancelled=cancelled)
        self.assertEqual((effects, result["final_text"]), ([], "current"))
        self.assertTrue(manager.state.readonly)
        receipt = results[0]
        self.assertEqual(receipt["status"], "processing")
        self.assertEqual(receipt["directives"][0]["version"], 1)
        self.assertTrue(receipt["directives"][0]["applied_at"])
        self.assertEqual(self.first.accept(urgent)["directives"], receipt["directives"])
        self.assertIsNone(self.other.repository.claim(receipt["receipt_id"]))
        with self.assertRaises(ReceiptUnavailable):
            self.other.accept(dict(urgent, actor="bob", external_id=self.tag + "-bob"))
        self.first._dispatch(claim)
        self.assertEqual(self.first.get(blocked["receipt_id"])["decision"], "clarify")
        self.assertEqual(self.dispatch(receipt["receipt_id"])["decision"], "answered")
        self.assertEqual(len(self.evaluator.calls), 2)
        self.assertEqual(len(self.rows("SELECT * FROM task_directives WHERE task_id=?", task)), 1)

    def test_older_resume_cannot_release_later_pause(self):
        task = self.create()["task_id"]
        resume = self.first.accept(self.event("2", text="恢复任务"))
        pause = self.other.accept(self.event("3", text="暂停", target_task_id=task))
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "paused")
        self.assertEqual(self.dispatch(resume["receipt_id"])["decision"], "clarify")
        self.assertEqual(self.dispatch(pause["receipt_id"])["decision"], "answered")
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "paused")
        self.create("4", text="恢复任务")
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "queued")
        self.other.accept(self.event("5", text="撤销授权"))
        with self.assertRaises(UserError):
            self.first.engine.control(task, "resume")
        self.other.accept(self.event("6", text="取消任务"))
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "cancelled")

    def test_scope_and_ambiguous_hold_do_not_broadcast_cancellation(self):
        first = self.create()
        other = self.create("2", thread_key="web:other-" + self.tag)
        with self.assertRaises(UserError):
            self.first.accept(self.event("3", text="取消任务", target_task_id=other["task_id"]))
        with self.first.store.tx() as db:
            db.execute("UPDATE tickets SET thread_id=? WHERE id=?", (first["thread_id"], other["task_id"]))
        hold = self.first.accept(self.event("4", text="取消任务"))
        self.assertEqual({d["task_id"] for d in hold["directives"]}, {first["task_id"], other["task_id"]})
        self.assertEqual({d["kind"] for d in hold["directives"]}, {"hold"})
        self.assertEqual(self.dispatch(hold["receipt_id"])["decision"], "clarify")
        self.assertEqual(self.rows("SELECT SUM(cancel_requested) AS n FROM tasks WHERE repository=?",
                                   self.config.repository)[0]["n"], 0)

    def test_pause_sent_before_topic_creation_is_rechecked_when_claimed(self):
        create = self.first.accept(self.event())
        pause = self.other.accept(self.event("2", text="暂停"))
        task = self.dispatch(create["receipt_id"])["task_id"]
        applied = self.dispatch(pause["receipt_id"])
        self.assertEqual(applied["directives"][0]["task_id"], task)
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "paused")

    def test_older_explicit_resume_from_different_conversation_is_fenced(self):
        task = self.create()["task_id"]
        resume = self.first.accept(self.event("2", text="恢复任务 " + task, thread_key=None))
        self.other.accept(self.event("3", text="暂停"))
        self.assertEqual(self.dispatch(resume["receipt_id"])["decision"], "clarify")
        self.assertEqual(self.rows("SELECT status FROM tasks WHERE id=?", task)[0]["status"], "paused")

    def test_subscription_apply_rollback_replay_revision_and_memory_origin(self):
        task = self.create()["task_id"]
        assignment = self.claim(task)
        manager = self.manager(task, assignment)
        receipt = self.create("2", text="补充：以后默认输出表格", kind="comment")
        self.assertEqual(len(self.evaluator.calls), 1)
        self.assertEqual(receipt["decision"], "continued")
        self.assertIsNone(receipt["directives"][0]["applied_at"])
        store = self.first.store
        item, = store.poll_assignment_events(assignment, acknowledge=False)
        manager.ingest_event(item)
        original = manager.state.instruction_version
        with patch.object(manager.store, "record_event", side_effect=RuntimeError("interrupt")):
            with self.assertRaises(RuntimeError):
                manager.sync_instructions()
        self.assertEqual(manager.state.instruction_version, original)
        self.assertIsNone(self.other.get(receipt["receipt_id"])["directives"][0]["applied_at"])
        self.assertTrue(manager.ingest_event(item)["duplicate"])
        applied, = manager.sync_instructions()
        self.assertEqual(self.other.get(receipt["receipt_id"])["directives"][0]["state_revision"],
                         applied["revision"])
        self.assertTrue(manager.ingest_event(item)["duplicate"])
        self.assertEqual(manager.sync_instructions(), [])
        self.assertEqual(manager.state.instruction_version, original + 1)
        self.assertTrue(self.rows(
            "SELECT 1 FROM event_relations r JOIN message_inbox m ON m.interaction_id=r.target_id "
            "WHERE r.relation='followup' AND m.receipt_id=?", receipt["receipt_id"]))
        store.ack_assignment_events(assignment, item["thread_id"], item["seq"])
        self.assertFalse(store.poll_assignment_events(assignment))
        delta = {"goal": "revised", "step_objective": "check", "additional_acceptance": ["format"]}
        amended = dict(item, revision=2, text="only this task", directive_kind="update", delta=delta)
        self.assertTrue(manager.ingest_event(amended)["ok"])
        manager.sync_instructions()
        self.assertTrue(manager.ingest_event(amended)["duplicate"])
        self.assertEqual(manager.state.goal, "revised")
        self.assertEqual(manager.state.acceptance, ["valid", "format"])
        self.assertEqual(manager.state.current_step["objective"], "check")
        self.assertEqual(len(self.rows("SELECT * FROM ctx_memory_events WHERE task_id=?", task)), 2)

    def test_unapplied_instruction_survives_cursor_advance_and_reassignment(self):
        task = self.create()["task_id"]
        assignment = self.claim(task)
        self.create("2", text="补充：核对输出格式")
        self.first.store.poll_assignment_events(assignment)
        with self.first.store.tx() as db:
            db.execute("UPDATE assignments SET status='failed' WHERE id=?", (assignment,))
            db.execute("UPDATE tasks SET status='queued',current_assignment_id=NULL WHERE id=?", (task,))
        with patch.object(self.first.store, "next_queued_task",
                          side_effect=lambda db: db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()):
            takeover = self.first.engine.claim()
        self.assertNotEqual(takeover["assignment_id"], assignment)
        self.assertEqual(len(takeover["follow_up_events"]), 1)
        self.assertIsNone(execution_state(self.first.engine, task, assignment))

    def test_restrictive_preference_has_both_control_and_worker_delivery(self):
        task = self.create()["task_id"]
        assignment = self.claim(task)
        receipt = self.first.accept(self.event("2", text="补充：先别改代码，以后优先列出风险", read_only=True))
        self.assertEqual(receipt["directives"][0]["kind"], "readonly")
        result = self.dispatch(receipt["receipt_id"])
        self.assertEqual((result["decision"], result["task_id"]), ("continued", task))
        self.assertEqual({d["kind"]: bool(d["applied_at"]) for d in result["directives"]},
                         {"readonly": True, "preference": False})
        item, = self.first.store.poll_assignment_events(assignment, acknowledge=False)
        self.assertEqual(item["directive_kind"], "preference")
        self.assertEqual(len(self.evaluator.calls), 1)

    def test_retry_only_known_pre_dispatch_error_and_block_same_topic(self):
        rid = self.first.accept(self.event())["receipt_id"]
        second = self.first.accept(self.event("2"))["receipt_id"]
        with patch.object(self.other, "_reconcile", side_effect=TimeoutError("temporary")):
            for attempt in range(3):
                receipt = self.dispatch(rid)
                if attempt < 2:
                    self.assertTrue(receipt["retry_at"])
                    self.assertIsNone(self.other.repository.claim(rid))
                    self.assertIsNone(self.other.repository.claim(second))
                    with self.first.store.tx() as db:
                        db.execute("UPDATE message_inbox SET lease_until='' WHERE receipt_id=?", (rid,))
        self.assertEqual(receipt["error_code"], "retry_exhausted")
        self.assertFalse(self.evaluator.calls)
        self.assertEqual(self.dispatch(second)["status"], "completed")


class SQLiteRecovery(Recovery, unittest.TestCase):
    open_store = intake.SQLiteReceipts.open_store

    def test_v9_upgrade_keeps_pending_receipts_and_is_repeatable(self):
        task = self.create()["task_id"]
        pending = self.first.accept(self.event("2"))
        with self.first.store.tx() as db:
            db.execute("DROP TABLE task_directives")
            db.execute("PRAGMA user_version=9")
        for _ in range(2):
            reopened = self.connect()
            self.assertEqual(reopened.get(pending["receipt_id"]), pending)
        control = reopened.accept(self.event("3", text="暂停"))
        self.assertEqual(control["directives"][0]["task_id"], task)

    def test_process_dies_during_routing_requires_review(self):
        rid = self.first.accept(self.event())["receipt_id"]
        code = """
import os, sys
from super_agent.application.engine import Engine
from super_agent.application.inbox import MessageInbox
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store
class Interrupted:
    def evaluate(self, *args, **kwargs):
        os._exit(41)
inbox = MessageInbox(Engine(Store(sys.argv[1]), Config(repository=sys.argv[3], allowed_actors=("alice",)),
                            evaluator=Interrupted()))
inbox._dispatch(inbox.repository.claim(sys.argv[2]))
"""
        proc = subprocess.run([sys.executable, "-B", "-c", code, str(self.path), rid, self.config.repository],
                              timeout=40, capture_output=True)
        self.assertEqual(proc.returncode, 41, proc.stderr)
        with self.other.store.tx() as db:
            db.execute("UPDATE message_inbox SET lease_until='' WHERE receipt_id=?", (rid,))
        self.assertTrue(self.dispatch(rid)["needs_review"])
        self.assertFalse(self.evaluator.calls)


class PostgresRecovery(intake.PostgresFixture, Recovery, unittest.TestCase):
    pass
