"""Phase 4 items 2-3: classified, bounded, idempotent recovery decisions."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.progress_evidence import (
    FAILURE_AUTHORIZATION, FAILURE_BUDGET, FAILURE_CONNECTION, FAILURE_DRIFT,
    FAILURE_LOOP, FAILURE_NO_CHANGES, FAILURE_NONE, FAILURE_TIMEOUT, FAILURE_UNKNOWN,
)
from super_agent.config import Config
from super_agent.application.recovery_policy import (
    ACTION_BACKOFF, ACTION_ESCALATE, ACTION_ESCALATE_AUTH, ACTION_ESCALATE_CANCEL,
    ACTION_ESCALATE_CONCURRENT, ACTION_ESCALATE_DEADLOCK, ACTION_RECOVER,
    decide_recovery,
)
from super_agent.core import Application


def _base(**overrides):
    params = dict(
        failure_category=FAILURE_CONNECTION,
        worker_alive=False,
        authorization_valid=True,
        cancel_requested=False,
        paused=False,
        awaiting_review=False,
        attempt=1,
        max_attempts=3,
        dependency_recovered=True,
        repeated_failure_deadlock=False,
        base_seconds=5.0,
        max_seconds=60.0,
    )
    params.update(overrides)
    return decide_recovery(**params)


class RecoveryPolicyTests(unittest.TestCase):
    def test_transient_with_healthy_dependency_recovers_immediately(self):
        d = _base(failure_category=FAILURE_CONNECTION)
        self.assertEqual(d["action"], ACTION_RECOVER)
        self.assertEqual(d["task_status"], "queued")
        self.assertEqual(d["retry_after_seconds"], 0)
        d = _base(failure_category=FAILURE_TIMEOUT)
        self.assertEqual(d["action"], ACTION_RECOVER)

    def test_transient_with_unavailable_dependency_backs_off_without_attempt(self):
        d = _base(failure_category=FAILURE_CONNECTION, dependency_recovered=False)
        self.assertEqual(d["action"], ACTION_BACKOFF)
        self.assertEqual(d["task_status"], "queued")
        self.assertGreater(d["retry_after_seconds"], 0)

    def test_backoff_is_bounded(self):
        d1 = _base(dependency_recovered=False, attempt=1, max_attempts=12, base_seconds=5, max_seconds=60)
        d10 = _base(dependency_recovered=False, attempt=10, max_attempts=12, base_seconds=5, max_seconds=60)
        d99 = _base(dependency_recovered=False, attempt=30, max_attempts=40, base_seconds=5, max_seconds=60)
        self.assertEqual(d1["retry_after_seconds"], 5.0)
        self.assertEqual(d10["retry_after_seconds"], 60)  # 5*2^9 clamped to 60
        self.assertLessEqual(d99["retry_after_seconds"], 60)
        self.assertGreater(d10["retry_after_seconds"], d1["retry_after_seconds"])

    def test_terminal_categories_never_retry(self):
        for cat in (FAILURE_NO_CHANGES, FAILURE_LOOP, FAILURE_DRIFT, FAILURE_BUDGET, FAILURE_AUTHORIZATION):
            d = _base(failure_category=cat)
            self.assertEqual(d["action"], ACTION_ESCALATE, cat)
            self.assertNotIn(d["task_status"], ("queued",))

    def test_terminal_authorization_escalates_auth(self):
        # With an invalid authorization the hard stop takes precedence.
        d = _base(authorization_valid=False)
        self.assertEqual(d["action"], ACTION_ESCALATE_AUTH)
        self.assertEqual(d["task_status"], "failed")

    def test_cancel_pause_review_never_retry(self):
        self.assertEqual(_base(cancel_requested=True)["action"], ACTION_ESCALATE_CANCEL)
        self.assertEqual(_base(paused=True)["task_status"], "paused")
        self.assertEqual(_base(awaiting_review=True)["task_status"], "ready_for_review")

    def test_live_worker_forbids_concurrent_replay(self):
        d = _base(worker_alive=True)
        self.assertEqual(d["action"], ACTION_ESCALATE_CONCURRENT)
        self.assertEqual(d["task_status"], "blocked")

    def test_deadlock_and_budget_stop_recovery(self):
        self.assertEqual(_base(repeated_failure_deadlock=True)["action"], ACTION_ESCALATE_DEADLOCK)
        self.assertEqual(_base(attempt=3, max_attempts=3)["action"], ACTION_ESCALATE)

    def test_unknown_failure_is_conservative(self):
        for cat in (FAILURE_NONE, FAILURE_UNKNOWN):
            d = _base(failure_category=cat)
            self.assertEqual(d["action"], ACTION_ESCALATE, cat)
            self.assertEqual(d["task_status"], "blocked")

    def test_decision_is_deterministic(self):
        a = _base(failure_category=FAILURE_CONNECTION, attempt=2)
        b = _base(failure_category=FAILURE_CONNECTION, attempt=2)
        self.assertEqual(a, b)


class RecoveryIntegrationTests(unittest.TestCase):
    def _event(self, external_id):
        return {
            "source": "manual", "external_id": external_id, "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": f"web:{external_id}",
            "text": "@super-agent fix export", "addressed": True,
        }

    def _stall_assignment(self, app, external_id, *, category=FAILURE_CONNECTION, worker="w", alive=False):
        created = app.engine.receive(self._event(external_id))
        task_id = created["task_id"]
        claimed = app.engine.claim(worker_id=worker)
        aid = claimed["assignment_id"]
        old_hb = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
        evidence = json.dumps({"evidence_type": "none", "failure_category": category, "effective": False})
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET heartbeat_at=?, progress_evidence=? WHERE id=?",
                       (old_hb, evidence, aid))
        return task_id, aid

    def test_transient_dependency_down_sets_backoff_and_queue_waits(self):
        with TemporaryDirectory(prefix="sa-rec-backoff-") as tmp:
            cfg = Config(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0,
                         recovery_retry_base_seconds=30, recovery_retry_max_seconds=60)
            app = Application(Path(tmp) / "state", cfg)
            app.watchdog.dependency_probe = lambda category: False
            try:
                task_id, aid = self._stall_assignment(app, "rec-dep-down")
                app.engine.wake.clear()
                actions = app.watchdog.inspect_once()
                self.assertFalse(app.engine.wake.is_set())
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["action"], ACTION_BACKOFF)
                self.assertGreater(actions[0]["retry_after_seconds"], 0)
                with app.store.tx(write=False) as db:
                    row = db.execute("SELECT status,next_retry_at,failure_category FROM tasks WHERE id=?", (task_id,)).fetchone()
                self.assertEqual(row["status"], "queued")
                self.assertIsNotNone(row["next_retry_at"])
                self.assertEqual(row["failure_category"], FAILURE_CONNECTION)
                # Queue must not hand out the task before next_retry_at.
                future = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE tasks SET next_retry_at=? WHERE id=?", (future, task_id))
                self.assertIsNone(app.engine.claim(worker_id="w2"))
            finally:
                app.close()

    def test_backoff_survives_restart_and_dispatches_once_when_due(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = Config(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0,
                            recovery_retry_base_seconds=60, recovery_retry_max_seconds=120)
            app = Application(root, config)
            try:
                app.watchdog.dependency_probe = lambda category: False
                task_id, previous = self._stall_assignment(app, "restart-backoff")
                self.assertEqual(app.watchdog.inspect_once()[0]["action"], ACTION_BACKOFF)
            finally:
                app.close()

            app = Application(root, config)
            try:
                self.assertIsNone(app.engine.claim(worker_id="early"))
                expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE tasks SET next_retry_at=? WHERE id=?", (expired, task_id))
                retry = app.engine.claim(worker_id="recovered")
                self.assertEqual(retry["id"], task_id)
                self.assertNotEqual(retry["assignment_id"], previous)
                self.assertIsNone(app.engine.claim(worker_id="another"))
            finally:
                app.close()

    def test_transient_dependency_recovered_requeues_immediately(self):
        with TemporaryDirectory(prefix="sa-rec-ok-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0))
            try:
                task_id, aid = self._stall_assignment(app, "rec-dep-ok")
                app.engine.wake.clear()
                actions = app.watchdog.inspect_once()
                self.assertTrue(app.engine.wake.is_set())
                self.assertEqual(actions[0]["action"], ACTION_RECOVER)
                with app.store.tx(write=False) as db:
                    row = db.execute("SELECT status,next_retry_at FROM tasks WHERE id=?", (task_id,)).fetchone()
                self.assertEqual(row["status"], "queued")
                self.assertIsNone(row["next_retry_at"])
            finally:
                app.close()

    def test_authorization_failure_never_auto_requeues(self):
        with TemporaryDirectory(prefix="sa-rec-auth-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0))
            try:
                task_id, aid = self._stall_assignment(app, "rec-auth", category=FAILURE_AUTHORIZATION)
                actions = app.watchdog.inspect_once()
                self.assertEqual(actions[0]["action"], ACTION_ESCALATE)
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")
            finally:
                app.close()

    def test_live_worker_blocks_concurrent_replay(self):
        with TemporaryDirectory(prefix="sa-rec-live-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0))
            try:
                task_id, aid = self._stall_assignment(app, "rec-live", worker="remote-1")
                # Register a live remote lease for the same worker.
                app.store.upsert_worker_node("remote-1", role="worker", pid=424242, status="alive")
                actions = app.watchdog.inspect_once()
                # A live executor lease forbids a concurrent replay: the task is
                # blocked (never requeued), regardless of the escalation label.
                self.assertEqual(len(actions), 1)
                self.assertIn(actions[0]["action"], ("ESCALATE", ACTION_ESCALATE_CONCURRENT))
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")
            finally:
                app.close()

    def test_schema_has_recovery_columns(self):
        with TemporaryDirectory(prefix="sa-rec-schema-") as tmp:
            app = Application(Path(tmp) / "state", Config(step_delay=0))
            try:
                cols = {r[1] for r in app.store.db.execute("PRAGMA table_info(tasks)").fetchall()}
                self.assertIn("next_retry_at", cols)
                self.assertIn("failure_category", cols)
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
