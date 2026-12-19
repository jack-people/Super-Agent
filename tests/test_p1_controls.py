"""P1-2: cancel / pause / resume / retry ordering at real transaction commits."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from super_agent.application.engine import Engine
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.worker_budget import WorkerBudget


def _event(external_id, **overrides):
    data = {
        "source": "manual", "external_id": external_id, "repository": "example/demo",
        "actor": "local-user", "kind": "issue",
        "text": "Fix export failure\nAdd test evidence", "addressed": True,
        "thread_key": "web:p1-controls",
    }
    data.update(overrides)
    return data


class ControlOrderingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-controls-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.config = Config(repository="example/demo", allowed_actors=("local-user",),
                             step_delay=0, max_attempts=2)
        self.engine = Engine(self.store, self.config)
        self.engine.delivery = Mock()
        self._seq = 0

    def send(self, text="Fix export failure\nAdd test evidence", **overrides):
        self._seq += 1
        result = self.engine.receive(_event(f"evt-{self._seq}", text=text, **overrides))
        self.assertTrue(result.get("task_id"), result)
        return result

    def add_continued(self, thread_id, task_id, external="continued-1"):
        with self.store.tx() as db:
            stamp = "2026-12-19T06:00:00.000+00:00"
            db.execute(
                "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"ev-{external}", "manual", external, "example/demo",
                 json.dumps({"text": "补充：检查测试边界"}), "continued", "seeded", task_id, stamp),
            )
            db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                       (thread_id, f"ev-{external}", "issue", stamp))

    def task(self, task_id):
        return self.store.task(task_id)["task"]

    def assignments(self, task_id):
        return self.store.assignments(task_id)

    def status_events(self, task_id):
        with self.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? ORDER BY created_at,id",
                (task_id,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # C1: cancel while queued, then try to claim
    def test_c1_cancel_queued_prevents_claim_and_execution(self):
        created = self.send()
        task_id = created["task_id"]
        self.engine.cancel(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "cancelled")
        self.assertEqual(task["cancel_requested"], 1)
        self.assertIsNone(self.engine.claim())
        self.assertEqual(self.assignments(task_id), [])
        self.assertEqual(self.status_events(task_id), [])

    # C2: cancel commits before the success arrives
    def test_c2_cancel_committed_before_success_keeps_cost_and_blocks_delivery(self):
        created = self.send()
        task_id = created["task_id"]
        claimed = self.engine.claim()
        budget = WorkerBudget(self.root / "worker-budget.sqlite", task_id,
                              Config(executor_task_tokens=10000,
                                     executor_input_usd_per_million=1,
                                     executor_output_usd_per_million=1))
        reservation = budget.reserve(300, 100)
        budget.settle(reservation, {"prompt_tokens": 120, "completion_tokens": 30})
        self.engine.cancel(task_id)
        self.assertEqual(self.task(task_id)["status"], "running")
        out = self.engine.finish(task_id, "ready_for_review",
                                 result=json.dumps({"summary": "late success"}),
                                 workspace=str(self.root / "ws"),
                                 assignment_id=claimed["assignment_id"])
        self.assertEqual(out, "cancelled")
        task = self.task(task_id)
        self.assertEqual(task["status"], "cancelled")
        self.assertIsNone(task["result"])
        self.assertIsNone(task["error"])
        events = self.status_events(task_id)
        self.assertEqual([event["status"] for event in events], ["cancelled"])
        self.engine.delivery.publish_ready.assert_not_called()
        self.assertEqual(self.assignments(task_id)[0]["status"], "cancelled")
        self.assertEqual(self.store.task(task_id)["artifacts"], [])
        snapshot = budget.snapshot()
        self.assertEqual(snapshot["task_tokens"], 150)
        self.assertEqual(snapshot["unconfirmed_requests"], 0)

    # C3: completion commits first, then a duplicate cancel
    def test_c3_cancel_after_completion_is_rejected_without_side_effects(self):
        created = self.send()
        task_id = created["task_id"]
        claimed = self.engine.claim()
        self.assertEqual(self.engine.finish(task_id, "ready_for_review",
                                            result=json.dumps({"summary": "done"}),
                                            assignment_id=claimed["assignment_id"]),
                         "ready_for_review")
        events_before = self.status_events(task_id)
        self.engine.delivery.publish_ready.reset_mock()
        with self.assertRaises(UserError):
            self.engine.cancel(task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "ready_for_review")
        self.assertEqual(task["cancel_requested"], 0)
        self.assertEqual(self.status_events(task_id), events_before)
        self.assertEqual(self.engine.delivery.publish_ready.call_count, 0)

    # C4: pause request, executor returns, resume twice
    def test_c4_paused_result_released_once_and_second_resume_rejected(self):
        created = self.send()
        task_id = created["task_id"]
        claimed = self.engine.claim()
        self.assertEqual(self.engine.control(task_id, "pause")["status"], "pausing")
        saved = json.dumps({"snapshot_id": "snap-1", "changed_files": ["app.py"],
                            "artifact": "artifacts/report.json", "summary": "saved"})
        self.assertEqual(self.engine.finish(task_id, "ready_for_review", saved,
                                            workspace=str(self.root / "ws"),
                                            assignment_id=claimed["assignment_id"]), "paused")
        self.assertEqual(self.task(task_id)["status"], "paused")
        self.assertEqual(self.assignments(task_id)[0]["status"], "paused")
        self.engine.delivery.publish_ready.reset_mock()
        outbox_before = len(self.status_events(task_id))
        first = self.engine.control(task_id, "resume")
        self.assertEqual(first["status"], "ready_for_review")
        self.assertEqual(self.task(task_id)["status"], "ready_for_review")
        self.assertEqual(self.engine.delivery.publish_ready.call_count, 1)
        self.assertEqual(len(self.store.task(task_id)["artifacts"]), 1)
        with self.assertRaises(UserError):
            self.engine.control(task_id, "resume")
        self.assertIsNone(self.engine.claim())
        self.assertEqual(len(self.status_events(task_id)), outbox_before + 1)
        self.assertEqual(self.engine.delivery.publish_ready.call_count, 1)
        self.assertEqual(len(self.store.task(task_id)["artifacts"]), 1)
        self.assertEqual(self.task(task_id)["attempt"], 1)

    # C5: amendment arrives while pausing; resume consumes it by cursor
    def test_c5_amendment_during_pause_is_consumed_before_release(self):
        created = self.send()
        task_id, thread_id = created["task_id"], created["thread_id"]
        claimed = self.engine.claim()
        self.assertEqual(self.engine.control(task_id, "pause")["status"], "pausing")
        self.add_continued(thread_id, task_id, "amend-1")
        self.assertEqual(self.engine.finish(task_id, "ready_for_review",
                                            result=json.dumps({"summary": "stale result"}),
                                            workspace=str(self.root / "ws"),
                                            assignment_id=claimed["assignment_id"]), "paused")
        self.assertEqual(self.task(task_id)["status"], "paused")
        with self.store.tx(write=False) as db:
            hold = db.execute("SELECT outcome,cursor_seq FROM task_pauses WHERE ticket_id=?", (task_id,)).fetchone()
        self.assertEqual(hold["outcome"], "queued")
        self.engine.delivery.publish_ready.reset_mock()
        resumed = self.engine.control(task_id, "resume")
        self.assertEqual(resumed["status"], "queued")
        self.assertEqual(self.task(task_id)["status"], "queued")
        self.engine.delivery.publish_ready.assert_not_called()
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        self.assertEqual(second["attempt"], 1)
        self.assertEqual(second["checkpoint_stage"], 0)
        self.assertEqual([ev["seq"] for ev in second.get("follow_up_events") or []], [2])
        self.assertEqual(self.engine.finish(task_id, "ready_for_review",
                                            result=json.dumps({"summary": "amended result"}),
                                            assignment_id=second["assignment_id"]),
                         "ready_for_review")
        events = self.status_events(task_id)
        self.assertEqual([event["status"] for event in events][-1], "ready_for_review")
        self.assertEqual(self.engine.delivery.publish_ready.call_count, 1)
        self.assertEqual(len(self.store.task(task_id)["artifacts"]), 0)

    # C6: cancel during pausing / resume, then restart
    def test_c6_cancel_during_pause_survives_restart(self):
        created = self.send()
        task_id = created["task_id"]
        claimed = self.engine.claim()
        self.engine.control(task_id, "pause")
        self.engine.cancel(task_id)
        self.assertEqual(self.task(task_id)["status"], "pausing")
        self.assertEqual(self.task(task_id)["cancel_requested"], 1)
        restarted = Engine(self.store, self.config)
        restarted.recover()
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.assertIsNone(restarted.claim())
        self.assertEqual(self.assignments(task_id)[0]["status"], "interrupted")

        # Cancelled while paused also stays cancelled across restart.
        other = self.send("Fix export failure\nAdd test evidence", thread_key="web:p1-controls-2")
        other_id = other["task_id"]
        claimed2 = restarted.claim()
        self.assertEqual(claimed2["id"], other_id)
        restarted.control(other_id, "pause")
        restarted.finish(other_id, "ready_for_review", result=json.dumps({"summary": "held"}),
                         assignment_id=claimed2["assignment_id"])
        self.assertEqual(self.task(other_id)["status"], "paused")
        restarted.cancel(other_id)
        self.assertEqual(self.task(other_id)["status"], "cancelled")
        again = Engine(self.store, self.config)
        again.recover()
        self.assertEqual(self.task(other_id)["status"], "cancelled")
        self.assertIsNone(again.claim())

    # C7: retry after failure; stale request from the failed attempt arrives late
    def test_c7_retry_has_one_active_assignment_and_stale_result_is_ignored(self):
        created = self.send()
        task_id = created["task_id"]
        first = self.engine.claim("worker-a")
        self.assertEqual(self.engine.finish(task_id, "failed", error="boom",
                                            assignment_id=first["assignment_id"]), "failed")
        self.assertEqual(self.task(task_id)["status"], "failed")
        self.engine.retry(task_id)
        self.assertEqual(self.task(task_id)["status"], "queued")
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        self.assertEqual(second["attempt"], 2)
        self.assertNotEqual(first["assignment_id"], second["assignment_id"])
        events_before = self.status_events(task_id)
        self.assertIsNone(self.engine.finish(task_id, "ready_for_review",
                                             result=json.dumps({"summary": "stale retry"}),
                                             assignment_id=first["assignment_id"]))
        self.assertIsNone(self.engine.finish(task_id, "failed", error="stale failure",
                                             assignment_id=first["assignment_id"]))
        self.assertEqual(self.task(task_id)["status"], "running")
        self.assertEqual(self.task(task_id)["current_assignment_id"], second["assignment_id"])
        self.assertEqual(self.status_events(task_id), events_before)
        self.assertEqual(self.engine.finish(task_id, "ready_for_review",
                                            result=json.dumps({"summary": "retry ok"}),
                                            assignment_id=second["assignment_id"]),
                         "ready_for_review")
        attempts = {row["id"]: row["status"] for row in self.assignments(task_id)}
        self.assertEqual(attempts[first["assignment_id"]], "failed")
        self.assertEqual(attempts[second["assignment_id"]], "succeeded")
        with self.assertRaises(UserError):
            self.engine.retry(task_id)
        with self.assertRaises(UserError):
            self.engine.cancel(task_id)


if __name__ == "__main__":
    unittest.main()
