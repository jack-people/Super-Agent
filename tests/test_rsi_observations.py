"""Metadata-only reflection and lease fencing, with the same contract on both stores."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from time import monotonic
from uuid import uuid4

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure import capture, journal, journal_consumer
from super_agent.rsi import incidents, observations, replay
from super_agent.runtime.background_consumers import BackgroundConsumers
from super_agent.runtime.model_worker import run_tool_loop


class ObservationTests(unittest.TestCase):
    dsn = None

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(repository="lab/" + uuid4().hex, consumer_jobs=("rsi",))
        self.app = Application(Path(tmp.name), self.cfg, database_url=self.dsn)
        self.addCleanup(self.app.close)
        self.store = self.app.store

    def task(self):
        uid = uuid4().hex
        result = self.app.engine.receive(dict(source="manual", external_id=uid, repository=self.cfg.repository,
                                              actor="local-user", kind="issue", thread_key="test:" + uid,
                                              text="请开发合批功能", addressed=True))
        self.assertTrue(result.get("task_id"), result)
        return self.app.engine.claim(worker_id="test-worker")

    def tool(self, task, *, name="read_file", page=1, value="private-text", status="succeeded",
             intent=None, step="S1", generation=1, dispatch=True):
        args = {"page": page, "path": "private-path"}
        with journal.for_task(self.store, task["id"], task["assignment_id"], generation):
            tool = capture.Tool(name, json.dumps(args), proposal=uuid4().hex, step=step)
            if status not in ("blocked", "deduplicated"):
                tool.start(intent)
                if dispatch:
                    with tool.dispatch():
                        capture.authorized(name, args, {"workspace.read"})
            tool.finish({"value": value}, status, intent=intent)
        return tool

    def report(self):
        with self.store.tx(write=False) as db:
            return replay.summary(db, self.cfg, "local-user")

    def test_recovery_without_terminal_event_and_normal_cancellation(self):
        task = self.task()
        self.tool(task, name="write_file", intent="same-intent")
        self.app.engine.recover()
        observations.consume(self.store, self.cfg)
        observations.consume(self.store, self.cfg)
        proposal, = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual(proposal["reasons"], ["interrupted"])
        self.assertEqual(proposal["potential"]["action"], "deny")
        self.assertEqual(self.store.task(task["id"])["task"]["status"], "queued")
        again = self.app.engine.claim(worker_id="test-worker")
        self.assertEqual(again["id"], task["id"])
        self.assertNotEqual(again["assignment_id"], task["assignment_id"])
        self.tool(again, name="write_file", intent="same-intent")
        self.assertEqual(self.report()["flagged_tasks"][incidents.DUPLICATE], 1)
        self.app.engine.finish(again["id"], "cancelled", assignment_id=again["assignment_id"])
        ordinary = self.task()
        self.app.engine.finish(ordinary["id"], "cancelled", assignment_id=ordinary["assignment_id"])
        self.assertEqual(self.report()["flagged_tasks"][incidents.INTERRUPTION], 1)

    def test_unfinished_proposal_and_started_call_have_different_recovery(self):
        task = self.task()
        with journal.for_task(self.store, task["id"], task["assignment_id"]):
            unstarted = capture.Tool("write_file", {})
            lost = capture.Tool("write_file", {})
            lost.start("pending")
        with self.store.tx() as db:
            db.execute("UPDATE interaction_events SET recorded_at='2000-01-01T00:00:00+00:00' "
                       "WHERE interaction_id IN (?,?)", (lost.event, unstarted.event))
        journal_consumer.recover(self.store)
        observations.consume(self.store, self.cfg)
        proposal, = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual(proposal["evidence"], [[lost.event]])
        lost.finish({"ok": True})
        observations.consume(self.store, self.cfg)
        self.assertFalse(self.app.rsi.reflect(self.cfg, "local-user"))
        self.assertFalse(any(self.report()["flagged_tasks"].values()))

    def test_runtime_turns_with_changing_proposal_ids_and_repeated_result(self):
        task = self.task()
        client = Mock()
        client.complete.side_effect = [
            {"tool_calls": [{"id": str(n), "name": "list_files", "arguments": "{}"}]} for n in range(3)
        ] + [{"content": "done"}]

        def read(name, args):
            capture.authorized(name, args, {"workspace.read"})
            return '{"ok":true,"files":[]}'

        with journal.for_task(self.store, task["id"], task["assignment_id"]):
            run_tool_loop(client=client, system_prompt="demo", user_prompt="demo", tools=[{}],
                          execute_tool=read, max_steps=4, deadline=monotonic()+30)
        self.assertEqual(self.report()["flagged_tasks"][incidents.LOOP], 1)
        self.assertEqual(client.complete.call_count, 4)

    def test_repeated_intent_needs_two_starts_and_is_scoped_to_one_task(self):
        first = self.task()
        for state in ("failed", "succeeded", "deduplicated", "blocked"):
            self.tool(first, name="write_file", intent="private-intent", status=state)
        other = self.task()
        self.tool(other, name="write_file", intent="private-intent")
        observations.consume(self.store, self.cfg)
        self.assertFalse(self.app.rsi.reflect(self.cfg, "local-user"))
        self.tool(first, name="write_file", intent="private-intent")
        observations.consume(self.store, self.cfg)
        proposal, = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual(proposal["category"], incidents.DUPLICATE)
        self.assertEqual(proposal["reasons"], ["restart_after_success"])
        self.assertEqual(len(proposal["evidence"][0]), 2)
        self.assertFalse(proposal["automatic_rollout"])
        self.assertNotIn("private", json.dumps(proposal))
        self.assertEqual(self.report()["flagged_tasks"][incidents.DUPLICATE], 1)

    def test_multi_issue_task_preserves_independent_evidence_on_replay(self):
        task = self.task()
        for state in ("unknown", "succeeded"):
            self.tool(task, name="run_command", status=state, intent="private-intent")
        for page in [1, 2] * 3:
            self.tool(task, page=page)
        for _ in range(15):
            if not observations.consume(self.store, self.cfg, limit=7):
                break
        results = {r["category"]: r for r in self.app.rsi.reflect(self.cfg, "local-user")}
        self.assertEqual(results[incidents.INTERRUPTION]["reasons"], ["tool.unknown"])
        self.assertEqual(results[incidents.DUPLICATE]["reasons"], ["unconfirmed_restart"])
        self.assertEqual(results[incidents.LOOP]["reasons"], ["alternating_reads"])
        self.assertEqual(results[incidents.LOOP]["route"], "insufficient")
        self.assertEqual([1, 1, 1], sorted(self.report()["flagged_tasks"].values()))
        rows = self.app.rsi.findings(self.cfg, "local-user")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private", json.dumps(rows))
        self.assertEqual(observations.consume(self.store, self.cfg), 0)
        self.assertEqual(rows, self.app.rsi.findings(self.cfg, "local-user"))

    def test_loop_threshold_uses_independent_tasks_and_clean_metadata(self):
        for _ in range(3):
            task = self.task()
            for _ in range(4):
                self.tool(task)
            observations.consume(self.store, self.cfg)
        proposal, = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual((proposal["category"], proposal["independent_tasks"], proposal["route"]),
                         (incidents.LOOP, 3, "investigate"))
        self.assertEqual(proposal["potential"]["level"], 3)
        self.assertEqual(self.report()["coverage"]["comparable_reads"], 12)
        self.assertEqual(self.store.task(task["id"])["task"]["status"], "running")

    def test_progress_context_and_missing_dispatch_break_cycles(self):
        task = self.task()
        for page in (1, 2, 3):
            self.tool(task, page=page)
        for value in ("A", "B", "C"):
            self.tool(task, value=value)
        for barrier in (dict(step="S2"), dict(generation=2), dict(name="write_file"),
                        dict(dispatch=False), dict(status="blocked"), dict(status="cancelled")):
            self.tool(task)
            self.tool(task)
            self.tool(task, **barrier)
        self.tool(task)
        self.tool(task)
        self.assertFalse(any(self.report()["flagged_tasks"].values()))
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET status='stalled' WHERE id=?", (task["assignment_id"],))
        observations.consume(self.store, self.cfg, limit=500)
        self.assertFalse(self.app.rsi.reflect(self.cfg, "local-user"))
        self.assertEqual(self.report()["coverage"]["stalled"], 1)

    def test_expired_redacted_and_wrong_owner_are_never_evidence(self):
        task = self.task()
        tools = [self.tool(task) for _ in range(6)]
        with self.store.tx() as db:
            for tool, state in zip(tools[1:3], ("redacted", "expired")):
                db.execute("UPDATE interaction_contents SET redaction_state=? WHERE content_ref="
                           "(SELECT result_ref FROM tool_calls WHERE tool_call_id=?)", (state, tool.key))
            db.execute("UPDATE interaction_events SET owner_id='other' WHERE interaction_id=?", (tools[4].event,))
            db.execute("UPDATE interaction_events SET source_epoch='backfill' WHERE interaction_id=?", (tools[5].event,))
        self.assertEqual(self.report()["coverage"]["comparable_reads"], 2)
        self.assertFalse(any(self.report()["flagged_tasks"].values()))
        with self.store.tx(write=False) as db:
            with self.assertRaises(ValueError):
                replay.summary(db, self.cfg, "unauthorized")
            self.assertFalse(any(replay.summary(db, self.cfg, "local-user", "other")["flagged_tasks"].values()))

    def test_read_only_snapshot_does_not_consume_or_read_bodies(self):
        task = self.task()
        for _ in range(3):
            self.tool(task)
        if self.dsn:
            env = SimpleNamespace(environ={"SUPER_AGENT_DATABASE_URL": self.dsn})
            with patch.object(replay, "os", env), replay.snapshot() as db:
                self.assertEqual(db.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"], "on")
                self.assertEqual(replay.summary(db, self.cfg, "local-user")["flagged_tasks"][incidents.LOOP], 1)
        else:
            with self.store.tx(write=False) as tx:
                path = tx.execute("PRAGMA database_list").fetchone()["file"]
            with replay.snapshot(path) as db:
                db.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                                  if table == "interaction_bodies" else sqlite3.SQLITE_OK)
                self.assertEqual(replay.summary(db, self.cfg, "local-user")["flagged_tasks"][incidents.LOOP], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("UPDATE tasks SET status='failed'")
        self.assertFalse(self.app.rsi.findings(self.cfg, "local-user"))
        self.assertGreater(observations.consume(self.store, self.cfg), 0)

    def test_nudge_is_not_a_receipt_and_late_outcome_does_not_duplicate(self):
        task = self.task()
        with self.store.tx() as db:
            scope = journal.task_scope(db, self.store, task["id"], task["assignment_id"])
            scope.event(db, "watchdog.nudge", uuid4().hex, {"private": "never copy this text"})
        consumer = BackgroundConsumers(self.store, self.cfg, None)
        lease = consumer.claim("rsi")
        self.assertGreater(consumer.execute("rsi", lease), 0)
        self.assertFalse(consumer.claim("rsi"))
        with self.store.tx(write=False) as db:
            row = db.execute("SELECT facts FROM rsi_observations WHERE task_id=? AND kind='watchdog.nudge'",
                             (task["id"],)).fetchone()
        self.assertEqual(json.loads(row["facts"])["receipt"], "unknown")
        self.assertNotIn("never copy", row["facts"])
        self.app.engine.finish(task["id"], "ready_for_review", assignment_id=task["assignment_id"])
        observations.consume(self.store, self.cfg)
        self.assertEqual(observations.consume(self.store, self.cfg), 0)
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE id=?", (task["id"],))
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.findings(self.cfg, "local-user")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["outcome"], "accepted")
        self.assertTrue(results[0]["evidence"]["first_pass"])
        self.assertFalse(self.app.rsi.findings(replace(self.cfg, allowed_actors=("other",)), "local-user"))
        self.assertFalse(self.app.rsi.findings(self.cfg, "local-user", "other"))
        self.assertFalse(self.app.rsi.findings(self.cfg, "other"))

    def test_expired_lease_investigates_without_recovery(self):
        task = self.task()
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET lease_until_ms=1 WHERE id=?", (task["assignment_id"],))
        observations.consume(self.store, self.cfg)
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["category"], "investigate_interruption")
        self.assertEqual(results[0]["route"], "investigate")
        self.assertEqual(self.store.task(task["id"])["task"]["status"], "running")

    def test_repeated_failures_cluster_by_independent_task(self):
        for _ in range(3):
            task = self.task()
            self.app.engine.finish(task["id"], "failed", error="private", assignment_id=task["assignment_id"])
        observations.consume(self.store, self.cfg)
        results = self.app.rsi.reflect(self.cfg, "local-user")
        self.assertEqual([(p["independent_tasks"], p["route"]) for p in results], [(3, "investigate")])
        self.assertNotIn("private", json.dumps(results))
        self.assertFalse(self.app.engine.claim(worker_id="test-worker"))


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_RSI_DSN"), "requires isolated RSI database")
class PostgresObservations(ObservationTests):
    @classmethod
    def setUpClass(cls):
        from psycopg.conninfo import conninfo_to_dict
        cls.dsn = os.environ["SUPER_AGENT_TEST_RSI_DSN"]
        if not conninfo_to_dict(cls.dsn)["dbname"].endswith("_test"):
            raise unittest.SkipTest("dedicated test database required")
