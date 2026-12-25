"""P1-1: stale assignment completions and heartbeats cannot affect a newer dispatch.

Each test drives the real Worker -> Engine -> SQLite store path (and the event
bus / outbox / delivery seams) instead of only mocking finish().
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.runtime.workers import Workers


def _config(**overrides) -> Config:
    base = dict(
        repository="example/demo", allowed_actors=("local-user",), workers=1,
        workspace_mode="isolated", executor_mode="simulation",
        mandate_permissions=("simulation.execute",), step_delay=0, max_attempts=3,
    )
    base.update(overrides)
    return Config(**base)


def _event(external_id="p1-event", **overrides):
    data = {
        "source": "manual", "external_id": external_id,
        "repository": "example/demo", "actor": "local-user",
        "kind": "issue", "text": "Fix export failure\nAdd test evidence",
        "addressed": True, "thread_key": "web:p1-" + external_id,
    }
    data.update(overrides)
    return data


class StubExecutor:
    """Deterministic executor: signal entry, wait for release, then finish."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = []

    def execute(self, task, directory, heartbeat=None, cancelled=None, stopping=None,
                poll_inbox=None, ack_inbox=None):
        self.calls.append(task.get("assignment_id"))
        self.entered.set()
        if not self.release.wait(timeout=15):
            raise TimeoutError("stub executor was not released")
        if self.error is not None:
            raise self.error
        return self.result or {"status": "ready_for_review",
                               "result": json.dumps({"summary": "stub result"}),
                               "workspace": str(directory)}


class AssignmentOwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-own-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Application(self.root / "state", _config())
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.engine = self.app.engine

    def _receive(self, external_id="p1-event", **overrides):
        result = self.engine.receive(_event(external_id, **overrides))
        self.assertTrue(result.get("task_id"), result)
        return result["task_id"], result["thread_id"]

    def _status_changed(self, task_id):
        with self.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _task(self, task_id):
        return self.store.task(task_id)["task"]

    def _assignments(self, task_id):
        return {row["id"]: row for row in self.store.assignments(task_id)}

    def test_stale_worker_success_cannot_overwrite_new_assignment(self):
        task_id, thread_id = self._receive()
        first = self.engine.claim("worker-a")
        self.assertTrue(first["assignment_id"])
        stub = StubExecutor(result={"status": "ready_for_review",
                                    "result": json.dumps({"summary": "stale A result"}),
                                    "workspace": str(self.root / "stale-ws")})
        workers = Workers(self.engine, self.root / "state" / "workspaces", executor=stub)
        published = []
        original_publish = self.engine.event_bus.publish

        def capture(*args, **kwargs):
            published.append(args)
            return original_publish(*args, **kwargs)

        self.engine.event_bus.publish = capture
        self.app.delivery.publish_ready = Mock()
        thread = threading.Thread(target=workers.execute, args=(first,), daemon=True)
        thread.start()
        self.assertTrue(stub.entered.wait(timeout=5))

        # Recover the running task and let a second worker claim it.
        self.engine.recover()
        self.assertEqual(self._task(task_id)["status"], "queued")
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        self.assertNotEqual(first["assignment_id"], second["assignment_id"])
        self.assertEqual(self._task(task_id)["status"], "running")
        self.assertEqual(self._task(task_id)["current_assignment_id"], second["assignment_id"])
        outbox_before = len(self._status_changed(task_id))
        published_before = len(published)

        stub.release.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())

        task = self._task(task_id)
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_assignment_id"], second["assignment_id"])
        self.assertIsNone(task["result"])
        assignments = self._assignments(task_id)
        self.assertEqual(assignments[first["assignment_id"]]["status"], "interrupted")
        self.assertEqual(assignments[second["assignment_id"]]["status"], "running")
        self.assertEqual(len(self._status_changed(task_id)), outbox_before)
        self.assertEqual(len(published), published_before)
        self.app.delivery.publish_ready.assert_not_called()
        logs = self.store.task(task_id)["logs"]
        self.assertTrue(any("Ignored completion from assignment" in entry["message"] for entry in logs))
        # The new assignment's subscription stays active; the old one was closed.
        with self.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT assignment_id,status FROM subscriptions WHERE thread_id=?", (thread_id,),
            ).fetchall()
        by_assignment = {row["assignment_id"]: row["status"] for row in rows}
        self.assertEqual(by_assignment[second["assignment_id"]], "active")

        # B completes normally and only its result is recorded and delivered once.
        out = self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "B result"}),
            workspace=str(self.root / "b-ws"), assignment_id=second["assignment_id"],
        )
        self.assertEqual(out, "ready_for_review")
        payloads = self._status_changed(task_id)
        self.assertEqual(len(payloads), outbox_before + 1)
        self.assertEqual(payloads[-1]["status"], "ready_for_review")
        self.assertEqual(payloads[-1]["summary"], "B result")
        self.app.delivery.publish_ready.assert_called_once_with(task_id)
        assignments = self._assignments(task_id)
        self.assertEqual(assignments[second["assignment_id"]]["status"], "succeeded")

        # Re-delivering A's stale result (or duplicating B's) changes nothing.
        published_after = len(published)
        self.assertIsNone(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "stale A again"}),
            assignment_id=first["assignment_id"],
        ))
        self.assertIsNone(self.engine.finish(
            task_id, "ready_for_review", result=json.dumps({"summary": "duplicate B"}),
            assignment_id=second["assignment_id"],
        ))
        self.assertEqual(len(self._status_changed(task_id)), outbox_before + 1)
        self.assertEqual(len(published), published_after)
        self.assertEqual(self.app.delivery.publish_ready.call_count, 1)
        self.assertEqual(self._task(task_id)["result"], json.dumps({"summary": "B result"}))

    def test_worker_loop_exception_from_stale_assignment_is_rejected(self):
        task_id, _thread_id = self._receive("loop-exception")
        stub = StubExecutor(error=RuntimeError("late executor failure"))
        workers = Workers(self.engine, self.root / "state" / "workspaces", executor=stub)
        loop_thread = threading.Thread(target=workers.loop, name="p1-worker-1", daemon=True)
        loop_thread.start()
        self.addCleanup(lambda: (workers.stop.set(), self.engine.wake.set(), loop_thread.join(timeout=10)))
        self.assertTrue(stub.entered.wait(timeout=5))
        first_assignment = self._task(task_id)["current_assignment_id"]
        self.assertTrue(first_assignment)

        # Startup recovery cannot steal a live managed dispatch. Expire it
        # through the same locked recovery path used after a lost heartbeat.
        self.engine.recover()
        self.assertEqual(self._task(task_id)["current_assignment_id"], first_assignment)
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET lease_until_ms=0 WHERE id=?", (first_assignment,))
        self.app.watchdog.inspect_once()
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        outbox_before = len(self._status_changed(task_id))

        stub.release.set()
        for _ in range(100):
            if self._task(task_id)["status"] != "running":
                break
            import time
            time.sleep(0.05)
        task = self._task(task_id)
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_assignment_id"], second["assignment_id"])
        self.assertEqual(len(self._status_changed(task_id)), outbox_before)
        self.assertEqual(self._assignments(task_id)[first_assignment]["status"], "interrupted")
        self.assertTrue(any("Ignored completion from assignment" in entry["message"]
                            for entry in self.store.task(task_id)["logs"]))

        workers.stop.set()
        self.engine.wake.set()
        loop_thread.join(timeout=10)
        self.assertFalse(loop_thread.is_alive())

        # Stale failure callbacks and unknown assignment ids are rejected too.
        self.assertIsNone(self.engine.finish(task_id, "failed", error="late failure",
                                             assignment_id=first_assignment))
        self.assertIsNone(self.engine.finish(task_id, "failed", error="forged",
                                             assignment_id="not-an-assignment"))
        self.assertEqual(self._task(task_id)["status"], "running")
        self.assertEqual(len(self._status_changed(task_id)), outbox_before)

    def test_stale_heartbeat_and_progress_do_not_refresh_old_assignment(self):
        task_id, _thread_id = self._receive("heartbeat")
        first = self.engine.claim("worker-a")
        self.engine.recover()
        second = self.engine.claim("worker-b")
        old_before = self._assignments(task_id)[first["assignment_id"]]
        new_before = self._assignments(task_id)[second["assignment_id"]]
        import time
        time.sleep(0.02)
        self.assertFalse(self.engine.heartbeat(task_id, first["assignment_id"], output_bytes=99, force_progress=True))
        self.assertFalse(self.store.record_progress(first["assignment_id"], output_bytes=99, force_progress=True))
        old_after = self._assignments(task_id)[first["assignment_id"]]
        self.assertEqual(old_after["heartbeat_at"], old_before["heartbeat_at"])
        self.assertEqual(old_after["progress_at"], old_before["progress_at"])
        self.assertEqual(old_after["last_output_bytes"], old_before["last_output_bytes"])
        self.assertIs(self.engine.heartbeat(task_id, second["assignment_id"], output_bytes=50, force_progress=True), True)
        new_after = self._assignments(task_id)[second["assignment_id"]]
        self.assertGreaterEqual(new_after["heartbeat_at"], new_before["heartbeat_at"])
        self.assertEqual(new_after["last_output_bytes"], 50)
        self.assertIsNotNone(new_after["effective_progress_at"])

    def test_late_completion_while_requeued_before_next_claim(self):
        task_id, _thread_id = self._receive("inverse-order")
        first = self.engine.claim("worker-a")
        self.engine.recover()
        self.assertEqual(self._task(task_id)["status"], "queued")
        outbox_before = len(self._status_changed(task_id))
        # A arrives before B has claimed: the queued task must stay queued.
        self.assertIsNone(self.engine.finish(task_id, "ready_for_review",
                                             result=json.dumps({"summary": "too late"}),
                                             assignment_id=first["assignment_id"]))
        self.assertEqual(self._task(task_id)["status"], "queued")
        self.assertIsNone(self._task(task_id)["result"])
        self.assertEqual(len(self._status_changed(task_id)), outbox_before)
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        self.assertEqual(self.engine.finish(task_id, "ready_for_review",
                                            result=json.dumps({"summary": "B ok"}),
                                            assignment_id=second["assignment_id"]), "ready_for_review")
        self.assertEqual(len(self._status_changed(task_id)), outbox_before + 1)


if __name__ == "__main__":
    unittest.main()
