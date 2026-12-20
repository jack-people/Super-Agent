"""P1 rework: failure-first cases for the independent acceptance findings.

R1/R2 reproduce stale assignment execution started after reassignment and
TypeError-based executor replay. The remaining cases pin ownership, pausing,
cancel-event consistency and temporary-path URI compatibility. The signature
case also covers a `**kwargs` wrapper that forwards to a concrete executor
without declaring `ack_inbox`.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.clock import now
from super_agent.infrastructure.sqlite_store import Store
from super_agent.application.engine import Engine
from super_agent.runtime.cross_node import cross_node_preflight, explain_preflight
from super_agent.runtime.workers import Workers


def _config(**overrides):
    base = dict(
        repository="example/demo", allowed_actors=("local-user",), workers=1,
        workspace_mode="isolated", executor_mode="simulation",
        mandate_permissions=("simulation.execute",), step_delay=0, max_attempts=3,
    )
    base.update(overrides)
    return Config(**base)


def _event(external_id="p1-rework", **overrides):
    data = {
        "source": "manual", "external_id": external_id,
        "repository": "example/demo", "actor": "local-user",
        "kind": "issue", "text": "Fix export failure\nAdd test evidence",
        "addressed": True, "thread_key": "web:p1-rework-" + external_id,
    }
    data.update(overrides)
    return data


def _append(marker: Path) -> None:
    with marker.open("ab") as handle:
        handle.write(b"x")


class MarkerExecutor:
    """Records entry and writes one byte per call; no real model or file action."""

    def __init__(self, marker: Path, *, first_error=None, release=None, entered=None, second_entered=None,
                 poll_first=False, inject=None):
        self.marker = marker
        self.calls = []
        self.cancelled_seen = []
        self.first_error = first_error
        self.release = release
        self.entered = entered
        self.second_entered = second_entered
        self.poll_first = poll_first
        self.inject = inject

    def execute(self, task, directory, heartbeat=None, cancelled=None, stopping=None,
                poll_inbox=None, ack_inbox=None):
        self.calls.append(task.get("assignment_id"))
        self.cancelled_seen.append(bool(cancelled()) if cancelled else None)
        _append(self.marker)
        if self.poll_first and len(self.calls) == 1 and poll_inbox is not None:
            poll_inbox()
            if self.inject is not None:
                self.inject()
        if len(self.calls) == 1 and self.entered is not None:
            self.entered.set()
            if self.release is not None and not self.release.wait(timeout=10):
                raise TimeoutError("marker executor was not released")
        elif len(self.calls) == 2 and self.second_entered is not None:
            self.second_entered.set()
        if len(self.calls) == 1 and self.first_error is not None:
            raise self.first_error
        return {"status": "ready_for_review", "result": json.dumps({"summary": "marker"}),
                "workspace": str(directory)}


class ReworkBlockerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-rework-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Application(self.root / "state", _config())
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.engine = self.app.engine
        self.marker = self.root / "marker.txt"

    def _receive(self, external_id="blockers"):
        result = self.engine.receive(_event(external_id))
        self.assertTrue(result.get("task_id"), result)
        return result["task_id"], result["thread_id"]

    def _statuses(self, task_id):
        with self.store.tx(write=False) as db:
            return [json.loads(row["payload"])["status"] for row in db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,)).fetchall()]

    def _add_continued(self, thread_id, task_id, external):
        with self.store.tx() as db:
            stamp = now()
            db.execute(
                "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"ev-{external}", "manual", external, "example/demo",
                 json.dumps({"text": "补充：继续检查"}), "continued", "seeded", task_id, stamp),
            )
            db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                       (thread_id, f"ev-{external}", "issue", stamp))

    # R1: the old assignment must not start after a new one was claimed.
    def test_r1_stale_assignment_start_is_rejected_before_execution(self):
        task_id, thread_id = self._receive("r1-start")
        first = self.engine.claim("worker-a")
        self.assertTrue(first["assignment_id"])
        self.engine.recover()
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        self.assertNotEqual(first["assignment_id"], second["assignment_id"])
        executor = MarkerExecutor(self.marker)
        workers = Workers(self.engine, self.root / "state" / "workspaces", executor=executor)

        workers.execute(first)

        self.assertEqual(executor.calls, [], "stale assignment must not enter the executor")
        self.assertFalse(self.marker.exists())
        task = self.store.task(task_id)["task"]
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_assignment_id"], second["assignment_id"])
        self.assertEqual(self._statuses(task_id), [])
        self.assertFalse((self.root / "state" / "workspaces" / task_id).exists())
        with self.store.tx(write=False) as db:
            rows = db.execute("SELECT assignment_id,status FROM subscriptions WHERE thread_id=?",
                              (thread_id,)).fetchall()
        self.assertEqual([row["status"] for row in rows if row["assignment_id"] == second["assignment_id"]],
                         ["active"])
        out = self.engine.finish(task_id, "ready_for_review", result=json.dumps({"summary": "B"}),
                                 assignment_id=second["assignment_id"])
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(self._statuses(task_id), ["ready_for_review"])

    # R1: the ownership guard must also run before a later continuation wave.
    def test_r1_late_wave_does_not_execute_after_new_assignment(self):
        task_id, thread_id = self._receive("r1-wave")
        first = self.engine.claim("worker-a")
        self._add_continued(thread_id, task_id, "r1-wave-continued")
        entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
        executor = MarkerExecutor(
            self.marker, release=release, entered=entered, second_entered=second_entered,
            poll_first=True,
            inject=lambda: self._add_continued(thread_id, task_id, "r1-wave-late"),
        )
        workers = Workers(self.engine, self.root / "state" / "workspaces", executor=executor)
        thread = threading.Thread(target=workers.execute, args=(first,), daemon=True)
        thread.start()
        self.assertTrue(entered.wait(timeout=10))
        # Model the reassignment window directly so the first assignment's
        # subscription remains active; this isolates the ownership guard from
        # recover()'s normal subscription cleanup.
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='queued',current_assignment_id=NULL WHERE id=?", (task_id,))
            db.execute("UPDATE assignments SET status='interrupted',ended_at=? WHERE id=?",
                       (now(), first["assignment_id"]))
        second = self.engine.claim("worker-b")
        self.assertIsNotNone(second)
        release.set()
        thread.join(timeout=15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(executor.calls), 1, "a superseded assignment must not enter wave 2")
        self.assertFalse(second_entered.is_set())
        self.assertEqual(self.marker.read_bytes(), b"x")
        task = self.store.task(task_id)["task"]
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_assignment_id"], second["assignment_id"])
        self.assertEqual(self._statuses(task_id), [])

    # R1: legacy NULL ownership and an explicit cancellation are also ineligible.
    def test_r1_null_owner_and_cancelled_execution_are_rejected(self):
        task_id, _thread_id = self._receive("r1-null")
        first = self.engine.claim("worker-a")
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET current_assignment_id=NULL WHERE id=?", (task_id,))
        executor = MarkerExecutor(self.marker)
        workers = Workers(self.engine, self.root / "state" / "workspaces", executor=executor)
        workers.execute(first)
        self.assertEqual(executor.calls, [])
        self.assertFalse(self.marker.exists())

        task_id, _thread_id = self._receive("r1-cancel")
        second = self.engine.claim("worker-b")
        self.engine.cancel(task_id)
        executor2 = MarkerExecutor(self.root / "marker2.txt")
        workers2 = Workers(self.engine, self.root / "state" / "workspaces", executor=executor2)
        workers2.execute(second)
        self.assertEqual(executor2.calls, [])
        self.assertFalse(executor2.marker.exists())

    # R2: an internal TypeError must not replay the whole executor.
    def test_r2_internal_typeerror_is_not_replayed(self):
        for keyword in ("poll_inbox", "ack_inbox"):
            with self.subTest(keyword=keyword):
                task_id, _thread_id = self._receive("r2-" + keyword)
                claimed = self.engine.claim("worker-a")
                marker = self.root / f"marker-{keyword}.txt"
                error = TypeError(f"internal {keyword} processing failed")
                executor = MarkerExecutor(marker, first_error=error)
                workers = Workers(self.engine, self.root / "state" / "workspaces", executor=executor)
                with self.assertRaises(TypeError) as caught:
                    workers.execute(claimed)
                self.assertIn(keyword, str(caught.exception))
                self.assertEqual(len(executor.calls), 1, "executor must not be replayed on internal TypeError")
                self.assertEqual(marker.read_bytes(), b"x")
                self.assertEqual(self.store.task(task_id)["task"]["status"], "running")

    # R2: the signature adapter still supports old, full and **kwargs executors.
    def test_r2_executor_signature_compatibility(self):
        class OldSignature:
            def __init__(self, marker):
                self.marker, self.calls = marker, 0

            def execute(self, task, directory, heartbeat=None, cancelled=None, stopping=None):
                self.calls += 1
                _append(self.marker)
                return {"status": "ready_for_review", "result": json.dumps({"summary": "old"})}

        class FullSignature(MarkerExecutor):
            pass

        class KwArgsSignature:
            def __init__(self, marker):
                self.marker, self.calls = marker, 0

            def execute(self, task, directory, **kwargs):
                self.calls += 1
                _append(self.marker)
                return {"status": "ready_for_review", "result": json.dumps({"summary": "kwargs"})}

        executors = (
            OldSignature(self.root / "old-0.txt"),
            FullSignature(self.root / "full-1.txt"),
            KwArgsSignature(self.root / "kwargs-2.txt"),
        )
        for index, executor in enumerate(executors):
            with self.subTest(executor=type(executor).__name__):
                task_id, _thread_id = self._receive(f"compat-{index}")
                claimed = self.engine.claim("worker-a")
                workers = Workers(self.engine, self.root / "state" / "workspaces", executor=executor)
                workers.execute(claimed)
                call_count = len(executor.calls) if isinstance(executor.calls, list) else executor.calls
                self.assertEqual(call_count, 1)
                self.assertEqual(executor.marker.read_bytes(), b"x")
                self.assertEqual(self.store.task(task_id)["task"]["status"], "ready_for_review")


class ReworkConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-rework-cons-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.engine = Engine(self.store, _config())
        self.engine.delivery = None

    def _receive(self, external_id):
        result = self.engine.receive(_event(external_id))
        self.assertTrue(result.get("task_id"), result)
        return result["task_id"], result["thread_id"]

    # A normal worker using the compatibility entry must not finish an active assignment.
    def test_finish_without_assignment_id_is_rejected_inside_worker(self):
        task_id, _thread_id = self._receive("compat-worker")
        claimed = self.engine.claim("worker-a")

        class CompatExecutor:
            def __init__(self):
                self.calls = 0

            def execute(self, task, directory, **kwargs):
                self.calls += 1
                self.engine_finish = self.engine.finish(
                    task["id"], "failed", error="late_error")
                return {"status": "ready_for_review", "result": json.dumps({"summary": "ok"})}

        executor = CompatExecutor()
        executor.engine = self.engine
        workers = Workers(self.engine, self.root / "workspaces", executor=executor)
        workers.execute(claimed)
        self.assertIsNone(executor.engine_finish, "worker compat completion must be rejected")
        task = self.store.task(task_id)["task"]
        self.assertEqual(task["status"], "ready_for_review")
        self.assertIsNone(task["error"])
        self.assertEqual(task["current_assignment_id"], None)

    # Explicit trusted management keeps the legacy completion path; ordinary
    # Worker completion must use finish() with a claimed assignment id.
    def test_trusted_managed_finish_without_assignment_id_still_works(self):
        task_id, _thread_id = self._receive("trusted")
        claimed = self.engine.claim("worker-a")
        out = self.engine.finish_managed(task_id, "ready_for_review",
                                         result=json.dumps({"summary": "trusted"}))
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(self.store.task(task_id)["task"]["status"], "ready_for_review")
        self.assertEqual(self.store.assignments(task_id)[0]["id"], claimed["assignment_id"])

    # Heartbeats must bind task, assignment and active state together.
    def test_heartbeat_binds_task_and_assignment(self):
        task_a, _ = self._receive("hb-a")
        task_b, _ = self._receive("hb-b")
        a = self.engine.claim("worker-a")
        b = self.engine.claim("worker-b")
        self.assertIs(self.engine.heartbeat(task_a, a["assignment_id"], output_bytes=10), True)
        self.assertFalse(self.engine.heartbeat(task_b, a["assignment_id"], output_bytes=99))
        self.assertFalse(self.engine.heartbeat(task_a, b["assignment_id"], output_bytes=99))
        self.assertFalse(self.store.record_progress(a["assignment_id"], output_bytes=99,
                                                    task_id=task_b))
        with ThreadPoolExecutor(max_workers=2) as pool:
            good = pool.submit(self.engine.heartbeat, task_b, b["assignment_id"], 40, True)
            bad = pool.submit(self.engine.heartbeat, task_a, b["assignment_id"], 99, True)
            self.assertIs(good.result(timeout=10), True)
            self.assertIs(bad.result(timeout=10), False)
        self.assertEqual(self.store.assignments(task_b)[0]["last_output_bytes"], 40)

    # Pausing must retain the owner until the held result lands.
    def test_pause_keeps_owner_until_result_lands(self):
        task_id, _thread_id = self._receive("pause-owner")
        claimed = self.engine.claim("worker-a")
        self.assertEqual(self.engine.control(task_id, "pause")["status"], "pausing")
        task = self.store.task(task_id)["task"]
        self.assertEqual(task["status"], "pausing")
        self.assertEqual(task["current_assignment_id"], claimed["assignment_id"])
        out = self.engine.finish(task_id, "ready_for_review", result=json.dumps({"summary": "held"}),
                                 assignment_id=claimed["assignment_id"])
        self.assertEqual(out, "paused")
        self.assertIsNone(self.store.task(task_id)["task"]["current_assignment_id"])

    # A legacy NULL row while pausing must not authorize a late worker.
    def test_legacy_null_owner_while_pausing_is_rejected(self):
        task_id, _thread_id = self._receive("pause-null")
        claimed = self.engine.claim("worker-a")
        self.engine.control(task_id, "pause")
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET current_assignment_id=NULL WHERE id=?", (task_id,))
        marker = self.root / "pause-marker.txt"
        executor = MarkerExecutor(marker)
        workers = Workers(self.engine, self.root / "workspaces", executor=executor)
        workers.execute(claimed)
        self.assertEqual(executor.calls, [])
        self.assertFalse(marker.exists())

    # The emitted task.status payload must use the state actually committed.
    def test_cancelled_event_matches_persisted_error(self):
        task_id, _thread_id = self._receive("cancel-event")
        claimed = self.engine.claim("worker-a")
        self.engine.cancel(task_id)
        published = []
        original = self.engine.event_bus.publish
        self.engine.event_bus.publish = lambda *args, **kwargs: (published.append(args), original(*args, **kwargs))[1]
        out = self.engine.finish(task_id, "failed", error="late_error",
                                 assignment_id=claimed["assignment_id"])
        self.assertEqual(out, "cancelled")
        task = self.store.task(task_id)["task"]
        self.assertEqual(task["status"], "cancelled")
        self.assertIsNone(task["error"])
        payload = published[-1][2]
        self.assertEqual(payload["status"], "cancelled")
        self.assertIsNone(payload["error"])
        with self.store.tx(write=False) as db:
            outbox = [json.loads(row["payload"]) for row in db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,)).fetchall()]
        self.assertEqual(outbox[-1]["status"], "cancelled")
        self.assertIsNone(outbox[-1]["error"])


class ReworkPathTests(unittest.TestCase):
    def _config(self, **overrides):
        base = dict(
            executor_mode="direct_model", workspace_root="/tmp/workspace",
            evaluator_provider="openai_compatible", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="deepseek-v4-flash", executor_model="deepseek-v4-pro",
            evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        )
        base.update(overrides)
        return Config(**base)

    def test_ledger_uri_survives_special_characters_in_temp_path(self):
        # SQLite URI built by string concatenation truncates at '#'.
        with TemporaryDirectory(prefix="sa-p1-rework-uri-", suffix="#hash") as tmp:
            root = Path(tmp)
            state = root / "shared-state"
            state.mkdir()
            artifacts, baseline = root / "artifacts", root / "repo"
            artifacts.mkdir()
            baseline.mkdir()
            ledger = sqlite3.connect(state / "worker-budget.sqlite")
            try:
                ledger.execute("CREATE TABLE charges (id TEXT PRIMARY KEY, amount REAL NOT NULL)")
                ledger.commit()
            finally:
                ledger.close()
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            result = cross_node_preflight(cfg, dsn="postgresql://user:pw@db.internal/sa")
            self.assertTrue(result["ok"], explain_preflight(result))
            self.assertEqual(result["status"], "ready")


if __name__ == "__main__":
    unittest.main()
