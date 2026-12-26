"""Durable web intake contract. All events use synthetic identities and local evaluators."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from super_agent.application.engine import Engine
from super_agent.application.evaluation import EventDecision
from super_agent.application.inbox import MessageInbox, ReceiptConflict, ReceiptUnavailable
from super_agent.config import Config
from super_agent.infrastructure import inbox_store
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.memory import ContextMemory
from super_agent.runtime.context.storage import ContextStore


class Evaluator:
    def __init__(self):
        self.calls = []

    def evaluate(self, event, config, **kwargs):
        self.calls.append(event["external_id"])
        return EventDecision("accepted", "synthetic")


class ReceiptFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.sqlite"
        self.tag = uuid.uuid4().hex
        self.config = Config(repository="example/" + self.tag, allowed_actors=("alice", "bob"))
        self.evaluator = Evaluator()
        self.first = self.connect()
        self.other = self.connect()

    def connect(self):
        store = self.open_store()
        self.addCleanup(store.close)
        inbox = MessageInbox(Engine(store, self.config, evaluator=self.evaluator), sync_wait=0.05)
        self.addCleanup(inbox.close)
        return inbox

    def event(self, suffix="1", **kwargs):
        base = dict(source="manual", external_id=self.tag + suffix, actor="alice", kind="issue",
                    repository=self.config.repository, addressed=True, text="Implement export " + suffix,
                    thread_key="web:" + self.tag)
        return {**base, **kwargs}

    def rows(self, sql, *args):
        with self.first.store.tx(write=False) as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def dispatch(self, rid):
        claim = self.other.repository.claim(rid)
        self.assertIsNotNone(claim)
        self.other._dispatch(claim)
        return self.first.get(rid)


class ReceiptContract(ReceiptFixture):
    def test_inflight_heartbeat_after_same_claim_commits_is_not_lease_loss(self):
        rid = self.first.accept(self.event())["receipt_id"]
        repository = self.first.repository
        claim = repository.claim(rid)
        # The renewal tick is already due but admission commits before it gets the row lock.
        done = Mock()
        done.wait.side_effect = [False, True]
        renew = repository.renew

        def delayed(tick):
            self.first._dispatch(claim)
            return renew(tick)

        with patch.object(repository, "renew", side_effect=delayed), \
                patch("super_agent.application.inbox.count_event") as count:
            self.first._heartbeat(claim, done)
        self.assertEqual(self.first.get(rid)["status"], "completed")
        self.assertFalse(any(call.args[-1] == "inbox_lease_failures" for call in count.call_args_list))
        self.assertEqual(done.wait.call_count, 1)
        self.assertEqual(self.rows("SELECT owner_id,lease_until FROM message_inbox WHERE receipt_id=?", rid),
                         [{"owner_id": None, "lease_until": None}])
        with self.first.store.tx() as db, self.assertRaises(inbox_store.LeaseLost):
            repository.current(db, claim)

    def test_heartbeat_does_not_extend_retry_delay(self):
        rid = self.first.accept(self.event())["receipt_id"]
        claim = self.first.repository.claim(rid)
        retry = inbox_store.deadline(30)
        with self.first.store.tx() as db:
            inbox_store.transition(db, claim, "queued", error="retry_wait")
            db.execute("UPDATE message_inbox SET lease_until=? WHERE receipt_id=?", (retry, rid))
        self.assertFalse(self.first.repository.renew(claim))
        self.assertEqual(self.rows("SELECT lease_until FROM message_inbox WHERE receipt_id=?", rid),
                         [{"lease_until": retry}])

    def test_heartbeat_after_reassignment_still_reports_loss(self):
        rid = self.first.accept(self.event())["receipt_id"]
        claim = self.first.repository.claim(rid)
        self.assertTrue(self.first.repository.renew(claim))
        with self.first.store.tx() as db:
            db.execute("UPDATE message_inbox SET lease_until='' WHERE receipt_id=?", (rid,))
        with self.assertRaises(inbox_store.LeaseLost):
            self.first.repository.renew(claim)
        new = self.other.repository.claim(rid)
        self.assertGreater(new["generation"], claim["generation"])
        done = Mock()
        done.wait.side_effect = [False, True]
        with patch("super_agent.application.inbox.count_event") as count:
            self.first._heartbeat(claim, done)
        count.assert_called_once_with(self.first.store, "inbox_lease_failures")
        self.other._dispatch(new)
        with self.assertRaises(inbox_store.LeaseLost):
            self.first.repository.renew(claim)

    def test_commit_precedes_routing_and_ids_survive_reopen(self):
        event = self.event()
        receipt = self.first.accept({**event, "headers": {"ignored": "not-for-storage"}})
        rid = receipt["receipt_id"]
        self.assertEqual(self.other.find("manual", event["external_id"]), receipt)
        self.assertEqual(self.other.get(rid), receipt)
        row, = self.rows("SELECT m.payload,m.sequence,i.kind,i.principal_id FROM message_inbox m "
                         "JOIN interaction_events i ON m.interaction_id=i.interaction_id WHERE m.receipt_id=?", rid)
        self.assertEqual(json.loads(row["payload"]), event)
        self.assertEqual((row["sequence"], row["kind"], row["principal_id"]), (1, "message.received", "alice"))
        self.assertFalse(self.rows("SELECT id FROM events WHERE external_id=?", event["external_id"]))
        self.assertEqual(self.evaluator.calls, [])
        result = self.dispatch(rid)
        self.assertEqual(result["status"], "completed")
        again = self.connect()
        self.assertEqual(again.find("manual", event["external_id"]), result)
        self.assertEqual(again.get(rid), result)
        self.assertTrue(again.accept(event)["duplicate"])
        self.assertEqual(self.evaluator.calls, [event["external_id"]])

    def test_parallel_retry_normalization_and_changed_payload(self):
        event = self.event()
        gate = threading.Barrier(2)

        def accept(inbox):
            gate.wait(timeout=10)
            return inbox.accept(event)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(accept, [self.first, self.other]))
        self.assertEqual(len({r["receipt_id"] for r in results}), 1)
        self.assertEqual(sum(r["duplicate"] for r in results), 1)
        self.assertTrue(self.other.accept({**event, "thread_key": "  " + event["thread_key"]})["duplicate"])
        with self.assertRaises(ReceiptConflict):
            self.other.accept({**event, "text": "changed"})
        with self.assertRaises(ReceiptUnavailable):
            self.other.accept({**event, "actor": "bob"})
        done = self.dispatch(results[0]["receipt_id"])
        code, result = self.first.submit_sync(event)
        self.assertEqual((code, result["task_id"], result["duplicate"]), (200, done["task_id"], True))
        self.assertEqual(len(self.evaluator.calls), 1)

    def test_aliases_fifo_expired_claim_and_stale_writer(self):
        first = self.first.accept(self.event())
        done = self.dispatch(first["receipt_id"])
        alias = "thread:" + done["thread_id"]
        second = self.first.accept(self.event("2", thread_key=alias))
        third = self.other.accept(self.event("3"))
        self.assertEqual(self.rows("SELECT sequence FROM message_inbox WHERE repository=? ORDER BY sequence",
                                   self.config.repository), [{"sequence": n} for n in (1, 2, 3)])
        self.assertEqual(self.other.accept(self.event("2"))["receipt_id"], second["receipt_id"])
        old = self.first.repository.claim(second["receipt_id"])
        self.assertIsNone(self.other.repository.claim(third["receipt_id"]))
        with self.first.store.tx() as db:
            db.execute("UPDATE message_inbox SET lease_until='' WHERE receipt_id=?", (second["receipt_id"],))
        new = self.other.repository.claim(second["receipt_id"])
        self.assertGreater(new["generation"], old["generation"])
        self.first._dispatch(old)
        self.assertEqual(len(self.evaluator.calls), 1)
        self.other._dispatch(new)
        self.assertEqual(self.dispatch(third["receipt_id"])["status"], "completed")

    def test_review_blocks_only_its_topic_and_requires_current_generation(self):
        one = self.first.accept(self.event())
        two = self.first.accept(self.event("2"))
        three = self.first.accept(self.event("3", thread_key=None))
        rid = one["receipt_id"]
        with patch.object(self.evaluator, "evaluate", side_effect=TimeoutError("sensitive detail")):
            result = self.dispatch(rid)
        self.assertTrue(result["needs_review"])
        self.assertNotIn("sensitive detail", str(result))
        self.assertFalse(self.other.repository.claim(two["receipt_id"]))
        self.assertEqual(self.dispatch(three["receipt_id"])["status"], "completed")
        with self.assertRaises(ReceiptConflict):
            self.first.resolve(rid, actor="alice", generation=0)
        self.first.resolve(rid, actor="alice", generation=1)
        self.assertEqual(self.first.get(rid)["error_code"], "review_closed")
        self.assertEqual(self.dispatch(two["receipt_id"])["status"], "completed")

    def test_inflight_expiry_does_not_repeat_model(self):
        rid = self.first.accept(self.event())["receipt_id"]
        self.first.repository.claim(rid)
        with self.first.store.tx() as db:
            db.execute("UPDATE message_inbox SET routing_at='started',lease_until='' WHERE receipt_id=?", (rid,))
        self.assertTrue(self.dispatch(rid)["needs_review"])
        self.assertEqual(self.evaluator.calls, [])
        self.first.resolve(rid, actor="alice", generation=2, retry=True)
        self.assertEqual(self.dispatch(rid)["status"], "completed")
        self.assertEqual(len(self.evaluator.calls), 1)

    def test_legacy_event_materializes_only_in_scope_without_new_source_version(self):
        event = self.event()
        accepted = self.first.engine.receive(event)
        self.assertIsNone(self.other.find("manual", event["external_id"], actor="bob"))
        self.assertEqual(self.rows("SELECT * FROM message_inbox WHERE external_id=?", event["external_id"]), [])
        old = self.other.find("manual", event["external_id"], actor="alice")
        self.assertEqual(old["task_id"], accepted["task_id"])
        self.assertEqual(self.first.get(old["receipt_id"]), old)
        self.assertFalse(self.rows("SELECT * FROM interaction_versions v JOIN message_inbox m "
                                   "ON v.interaction_id=m.interaction_id WHERE receipt_id=?", old["receipt_id"]))
        self.assertTrue(self.first.accept(event)["duplicate"])
        with self.assertRaises(ReceiptConflict):
            self.first.accept(self.event(text="different"))
        self.assertEqual(self.evaluator.calls, [event["external_id"]])

    def project(self):
        with self.first.store.tx() as db:
            db.execute("INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,status,created_at,updated_at)"
                       " VALUES(?,?,'alice','managed','Test','','active','t','t')", (self.tag, self.config.repository))
            db.execute("INSERT INTO project_access(project_id,principal,source,created_at) VALUES(?,'alice','manual','t')",
                       (self.tag,))

    def test_mapped_project_and_revocation_across_connections(self):
        self.project()
        config = Config(repository=self.config.repository, allowed_actors=("alice", "bob"),
                        workspace_mode="isolated", channel_project_mappings={"manual": self.tag})
        self.first.engine.config = config
        event = self.event()
        rid = self.first.accept(event)["receipt_id"]
        self.assertTrue(self.other.accept(self.event(project_id=self.tag))["duplicate"])
        self.assertIsNone(self.other.get(rid, actor="bob"))
        self.assertIsNone(self.other.find("manual", event["external_id"], project_id="other"))
        with self.other.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (self.tag,))
        self.assertIsNone(self.other.get(rid))
        with self.assertRaises(ReceiptUnavailable):
            self.first.accept(event)
        self.other._dispatch(self.other.repository.claim(rid))
        self.assertFalse(self.evaluator.calls)
        self.assertEqual(self.rows("SELECT status FROM message_inbox WHERE receipt_id=?", rid), [{"status": "failed"}])

    def test_rollback_before_ack_and_failure_during_admission(self):
        event = self.event()
        insert = inbox_store.insert

        def fail_after_insert(*args, **kwargs):
            insert(*args, **kwargs)
            raise RuntimeError("rollback")

        with patch.object(inbox_store, "insert", side_effect=fail_after_insert), self.assertRaises(RuntimeError):
            self.first.submit(event)
        self.assertFalse(self.rows("SELECT * FROM interaction_events WHERE repository=?", self.config.repository))
        self.assertIsNone(self.other.find("manual", event["external_id"]))
        rid = self.first.accept(event)["receipt_id"]
        transition = inbox_store.transition

        def fail_completion(db, row, status, **kwargs):
            transition(db, row, status, **kwargs)
            if status == "completed":
                raise RuntimeError("rollback business")

        with patch.object(inbox_store, "transition", side_effect=fail_completion):
            self.assertTrue(self.dispatch(rid)["needs_review"])
        self.assertFalse(self.rows("SELECT * FROM tasks WHERE repository=?", self.config.repository))
        self.assertFalse(self.rows("SELECT * FROM events WHERE repository=?", self.config.repository))
        self.first.resolve(rid, actor="alice", generation=1)

    def test_postcommit_callback_failure_cannot_undo_success(self):
        rid = self.first.accept(self.event())["receipt_id"]
        with patch.object(self.other.engine, "_on_admitted", side_effect=RuntimeError("wake failed")):
            self.assertEqual(self.dispatch(rid)["status"], "completed")
        self.assertEqual(len(self.evaluator.calls), 1)

    def test_reconcile_already_decided_event_does_not_reenter_evaluator(self):
        event = self.event()
        rid = self.first.accept(event)["receipt_id"]
        prior = self.other.engine.receive(event)
        result = self.dispatch(rid)
        self.assertEqual(result["task_id"], prior["task_id"])
        self.assertTrue(result["duplicate"])
        self.assertEqual(len(self.evaluator.calls), 1)

    def test_stale_generation_cannot_commit_after_evaluation(self):
        rid = self.first.accept(self.event())["receipt_id"]

        def expire(*args, **kwargs):
            with self.first.store.tx() as db:
                db.execute("UPDATE message_inbox SET lease_until='' WHERE receipt_id=?", (rid,))
            replacement = self.first.repository.claim(rid)
            self.first._dispatch(replacement)
            return EventDecision("accepted", "late")

        with patch.object(self.evaluator, "evaluate", side_effect=expire):
            result = self.dispatch(rid)
        self.assertTrue(result["needs_review"])
        self.assertFalse(self.rows("SELECT id FROM events WHERE repository=?", self.config.repository))
        self.first.resolve(rid, actor="alice", generation=2)

    def test_inflight_revocation_rolls_back_task(self):
        self.project()
        rid = self.first.accept(self.event(project_id=self.tag))["receipt_id"]

        def revoke(*args, **kwargs):
            with self.first.store.tx() as db:
                db.execute("DELETE FROM project_access WHERE project_id=?", (self.tag,))
            return EventDecision("accepted", "no longer authorized")

        with patch.object(self.evaluator, "evaluate", side_effect=revoke):
            self.assertIsNone(self.dispatch(rid))
        self.assertFalse(self.rows("SELECT id FROM tasks WHERE repository=?", self.config.repository))
        self.assertFalse(self.rows("SELECT id FROM events WHERE repository=?", self.config.repository))

    def test_delayed_initial_prompt_keeps_web_receipt_order(self):
        older = self.first.accept(self.event())
        newer = self.first.accept(self.event("2", thread_key=None))
        context = ContextStore(self.first.store)
        for receipt, expected in ((newer, True), (older, False)):
            result = self.dispatch(receipt["receipt_id"])
            task = result["task_id"]
            info = ContextMemory(context, ContextSettings(enabled=True)).save(
                task, info_type="user_context", content="example", content_ref="user_prompt", source_step="instruction")
            seq = context.append_memory_event(task, "instruction", info_id=info["id"])
            decision = self.first.store.commit_memory_decision(
                repository=self.config.repository, kind="lesson", title="style", content=task,
                scope="resident", source_task_id=task, source_event_seq=seq)
            self.assertEqual(decision["applied"], expected)


class SQLiteReceipts(ReceiptContract, unittest.TestCase):
    def open_store(self):
        return Store(self.path)

    def test_crash_immediately_after_accept_then_restart(self):
        event = self.event()
        program = """
import json, os, sys
from super_agent.application.engine import Engine
from super_agent.application.inbox import MessageInbox
from super_agent.infrastructure.sqlite_store import Store
from super_agent.config import Config
event = json.loads(sys.argv[2])
app = MessageInbox(Engine(Store(sys.argv[1]), Config(repository=event["repository"], allowed_actors=("alice",))))
print(app.accept(event)["receipt_id"], flush=True)
os._exit(0)
"""
        process = subprocess.run([sys.executable, "-B", "-c", program, str(self.path), json.dumps(event)],
                                 capture_output=True, text=True, check=True, timeout=30)
        rid = process.stdout.strip()
        self.assertEqual(self.first.get(rid)["status"], "processing")
        self.assertEqual(self.dispatch(rid)["status"], "completed")

    def test_upgrade_v8_twice_recovers_legacy_decision(self):
        event = self.event()
        result = self.first.engine.receive(event)
        with self.first.store.tx() as db:
            db.execute("DROP TABLE message_inbox")
            db.execute("PRAGMA user_version=8")
        upgraded = self.connect()
        row = upgraded.find("manual", event["external_id"])
        again = self.connect()
        self.assertEqual(again.store.db.execute("PRAGMA user_version").fetchone()[0], 11)
        self.assertEqual(again.get(row["receipt_id"])["task_id"], result["task_id"])

    @unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_INBOX_MIGRATION_DSN"), "requires an empty *_test target")
    def test_offline_copy_preserves_completed_pending_and_project_access(self):
        from psycopg.conninfo import conninfo_to_dict
        from scripts.migrate_sqlite_to_postgres import migrate
        from super_agent.infrastructure.postgres_store import PostgresStore
        dsn = os.environ["SUPER_AGENT_TEST_INBOX_MIGRATION_DSN"]
        if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
            self.skipTest("requires a dedicated *_test database")
        self.project()
        done = self.dispatch(self.first.accept(self.event())["receipt_id"])
        pending = self.first.accept(self.event("2", thread_key=None, project_id=self.tag))
        control = self.first.accept(self.event("3", text="先别改代码"))
        ContextStore(self.first.store).append_instruction(done["task_id"], "ref-" + self.tag, "check")
        from super_agent.infrastructure import capture, journal
        with journal.for_task(self.first.store, done["task_id"]):
            capture.invoke("executor", lambda: {"content": "test", "prompt_tokens": 3, "completion_tokens": 1})
            tool = capture.Tool("read", {"path": "demo"})
            tool.start()
            tool.finish({"ok": True})
        self.first.store.close()
        self.other.store.close()
        report = migrate(self.path, dsn, apply=True)
        self.assertEqual(report["copied"]["message_inbox"], 3)
        self.assertEqual(report["copied"]["task_directives"], 1)
        self.assertEqual(report["copied"]["ctx_instructions"], 1)
        self.assertEqual(report["copied"]["model_usage"], 1)
        self.assertEqual(report["copied"]["tool_calls"], 1)
        pg = PostgresStore(dsn)
        self.addCleanup(pg.close)
        with pg.tx(write=False) as db:
            events = journal.timeline(db, trace=done["receipt_id"], actor="alice", channel="manual",
                                      repository=self.config.repository, bodies=True)
            self.assertTrue(any(e["kind"] == "tool.succeeded" and e["body"]["result"]["ok"] for e in events))
            self.assertEqual(db.execute("SELECT input_tokens FROM model_usage").fetchone()["input_tokens"], 3)
        inbox = MessageInbox(Engine(pg, self.config, evaluator=self.evaluator))
        self.assertEqual(inbox.get(done["receipt_id"]), done)
        self.assertEqual(inbox.get(control["receipt_id"]), control)
        self.assertEqual(ContextStore(pg).pending_instructions(done["task_id"], 0)[0]["text"], "check")
        self.assertEqual(inbox.get(pending["receipt_id"], project_id=self.tag), pending)
        self.assertTrue(inbox.accept(self.event("2", thread_key=None, project_id=self.tag))["duplicate"])


class PostgresFixture:
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_POSTGRES_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires an isolated *_test database")
        from psycopg.conninfo import conninfo_to_dict
        if not conninfo_to_dict(cls.dsn).get("dbname", "").endswith("_test"):
            raise unittest.SkipTest("requires a dedicated *_test database")

    def open_store(self):
        from super_agent.infrastructure.postgres_store import PostgresStore
        return PostgresStore(self.dsn)


class PostgresReceipts(PostgresFixture, ReceiptContract, unittest.TestCase):
    pass
