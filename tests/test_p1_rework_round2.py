"""Round-2 P1 rework regressions.

The first round still allowed a stale assignment to finish a newer dispatch
when the completion omitted the assignment id, sent an empty/blank id, or
called Engine.finish from a child thread. These cases drive the real Worker ->
Engine -> SQLite path with a controllable executor and assert that assignment
B keeps ownership. The final case pins the Git worktree path preflight.
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from super_agent.config import Config
from super_agent.runtime.workers import Workers


def _config(**overrides):
    base = dict(
        repository="example/demo", allowed_actors=("local-user",), workers=1,
        workspace_mode="isolated", executor_mode="simulation",
        mandate_permissions=("simulation.execute",), step_delay=0, max_attempts=3,
    )
    base.update(overrides)
    return Config(**base)


def _event(external_id):
    return {
        "source": "manual", "external_id": external_id,
        "repository": "example/demo", "actor": "local-user",
        "kind": "issue", "text": "Fix export failure\nAdd test evidence",
        "addressed": True, "thread_key": "web:p1-r2-" + external_id,
    }


class StaleCallbackTests(unittest.TestCase):
    """A late A callback must never settle B, regardless of its thread or id."""

    MODES = ("old", "none", "empty", "blank", "thread", "after_exit")

    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-r2-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _run_mode(self, mode):
        from super_agent.bootstrap.application import Application

        app = Application(self.root / mode / "state", _config())
        self.addCleanup(app.close)
        engine = app.engine
        result = engine.receive(_event("r2-" + mode))
        task_id = result["task_id"]
        a = engine.claim("worker-a")
        self.assertTrue(a["assignment_id"])
        entered, release = threading.Event(), threading.Event()
        late_result = {}
        late_done = threading.Event()
        child = {}

        def late(**kwargs):
            try:
                late_result["out"] = engine.finish(task_id, "failed", error="late_A", **kwargs)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                late_result["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                late_done.set()

        class Executor:
            def execute(self, task, directory, **kwargs):
                entered.set()
                assert release.wait(10)
                if mode == "old":
                    late(assignment_id=a["assignment_id"])
                elif mode == "none":
                    late()
                elif mode == "empty":
                    late(assignment_id="")
                elif mode == "blank":
                    late(assignment_id="   ")
                elif mode == "thread":
                    with ThreadPoolExecutor(1) as pool:
                        pool.submit(late).result(10)
                elif mode == "after_exit":
                    child["thread"] = threading.Thread(target=late, daemon=True)
                    child["thread"].start()
                return {"status": "failed", "error": "worker_return"}

        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(Workers(engine, self.root / mode / "ws", executor=Executor()).execute, a)
            self.assertTrue(entered.wait(10))
            engine.recover()
            b = engine.claim("worker-b")
            self.assertEqual(b["id"], task_id)
            self.assertEqual(app.store.task(task_id)["task"]["current_assignment_id"], b["assignment_id"])
            release.set()
            job.result(10)
        if mode == "after_exit":
            self.assertTrue(late_done.wait(10))
            child["thread"].join(timeout=10)
        else:
            self.assertTrue(late_done.wait(10))

        task = app.store.task(task_id)["task"]
        self.assertEqual(task["status"], "running", late_result)
        self.assertEqual(task["current_assignment_id"], b["assignment_id"], late_result)
        self.assertIsNone(task["error"], late_result)
        assignments = {row["id"]: row for row in app.store.assignments(task_id)}
        self.assertEqual(assignments[a["assignment_id"]]["status"], "interrupted")
        self.assertEqual(assignments[b["assignment_id"]]["status"], "running")
        with app.store.tx(write=False) as db:
            subs = db.execute(
                "SELECT assignment_id,status FROM subscriptions WHERE thread_id=?",
                (result["thread_id"],),
            ).fetchall()
        by_id = {row["assignment_id"]: row["status"] for row in subs}
        self.assertEqual(by_id.get(b["assignment_id"]), "active")
        with app.store.tx(write=False) as db:
            outbox = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,),
            ).fetchall()
        self.assertFalse(outbox, [json.loads(row["payload"]) for row in outbox])
        published = []
        original = engine.event_bus.publish
        engine.event_bus.publish = lambda *args, **kwargs: (published.append(args), original(*args, **kwargs))[1]
        app.delivery.publish_ready = Mock()

        out = engine.finish(task_id, "ready_for_review",
                            result=json.dumps({"summary": "B result"}),
                            workspace=str(self.root / mode / "b-ws"),
                            assignment_id=b["assignment_id"])
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(app.store.task(task_id)["task"]["result"], json.dumps({"summary": "B result"}))
        app.delivery.publish_ready.assert_called_once_with(task_id)
        self.assertEqual(len([p for p in published if p[1] == "task.status"]), 1)
        with app.store.tx(write=False) as db:
            outbox = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,),
            ).fetchall()
        self.assertEqual([json.loads(row["payload"])["status"] for row in outbox], ["ready_for_review"])

    def test_all_stale_callback_variants_keep_new_assignment(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                self._run_mode(mode)


class ExplicitCompletionInterfaceTests(unittest.TestCase):
    """Worker completions and trusted management must be separate interfaces."""

    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-r2-api-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        from super_agent.bootstrap.application import Application

        self.app = Application(self.root / "state", _config())
        self.addCleanup(self.app.close)
        self.engine = self.app.engine
        self.store = self.app.store
        self.task_id = self.engine.receive(_event("api"))["task_id"]
        self.claimed = self.engine.claim("worker-a")

    def test_worker_finish_without_assignment_is_rejected_outside_worker_too(self):
        self.assertIsNone(self.engine.finish(self.task_id, "ready_for_review"))
        self.assertIsNone(self.engine.finish(self.task_id, "ready_for_review", assignment_id=""))
        self.assertIsNone(self.engine.finish(self.task_id, "ready_for_review", assignment_id="  "))
        task = self.store.task(self.task_id)["task"]
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_assignment_id"], self.claimed["assignment_id"])
        self.assertIsNone(task["result"])

    def test_explicit_managed_finish_still_works(self):
        out = self.engine.finish_managed(self.task_id, "ready_for_review",
                                         result=json.dumps({"summary": "managed"}))
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(self.store.task(self.task_id)["task"]["status"], "ready_for_review")
        self.assertEqual(self.store.assignments(self.task_id)[0]["status"], "succeeded")

    def test_pause_release_uses_managed_interface(self):
        self.assertEqual(self.engine.control(self.task_id, "pause")["status"], "pausing")
        self.engine.tickets.finish_managed(
            self.task_id, "ready_for_review", result=json.dumps({"summary": "held"}),
            allowed_states=("pausing",),
        )
        self.assertEqual(self.store.task(self.task_id)["task"]["status"], "paused")
        out = self.engine.control(self.task_id, "resume")
        self.assertEqual(out["status"], "ready_for_review")
        self.assertEqual(self.store.task(self.task_id)["task"]["result"], json.dumps({"summary": "held"}))
        self.assertEqual(self.engine.claim("worker-b"), None)


class GitPathCompatibilityTests(unittest.TestCase):
    """Long worktree paths fail with an actionable diagnostic, not a raw git error."""

    def test_long_worktree_path_is_rejected_before_git(self):
        from super_agent.runtime.executors import (
            WORKTREE_PATH_LIMIT, WorktreePathError, ensure_worktree_paths,
        )

        long_root = Path("workspace") / ("x" * (WORKTREE_PATH_LIMIT + 100))
        with self.assertRaises(WorktreePathError) as ctx:
            ensure_worktree_paths(long_root / "repo", long_root / "worktree")
        message = str(ctx.exception)
        self.assertIn("too long", message.lower())
        self.assertIn("shorter", message.lower())

    def test_short_worktree_path_passes_preflight(self):
        from super_agent.runtime.executors import ensure_worktree_paths

        with TemporaryDirectory(prefix="sa-r2-short-") as tmp:
            root = Path(tmp)
            ensure_worktree_paths(root / "repo", root / "worktree")

    def test_preflight_runs_before_git_worktree_add(self):
        from unittest.mock import patch

        from super_agent.runtime.executors import (
            WORKTREE_PATH_LIMIT, ConfiguredProcessExecutor, WorktreePathError,
        )

        long_root = Path("workspace") / ("x" * (WORKTREE_PATH_LIMIT + 100))
        executor = ConfiguredProcessExecutor.__new__(ConfiguredProcessExecutor)
        executor.git = "git"
        with patch.object(executor, "_binding", return_value=None), \
                patch.object(executor, "_repo_for", return_value=long_root / "repo"), \
                patch("super_agent.runtime.executors.subprocess.run") as run:
            with self.assertRaises(WorktreePathError):
                executor._prepare_worktree({"id": "T-preflight", "attempt": 1}, long_root / "workspace")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
