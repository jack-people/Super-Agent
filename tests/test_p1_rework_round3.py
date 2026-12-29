"""Round-3 P1 closeout regressions.

Two remaining independent findings are pinned here: (1) the trusted management
completion must not accept an assignment id, and (2) worktree test roots must
be cleaned strictly, with no residual directories and no swallowed errors.
"""
from __future__ import annotations

from contextlib import contextmanager
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p1_test_paths  # noqa: E402

from super_agent.config import Config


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
        "addressed": True, "thread_key": "web:p1-r3-" + external_id,
    }


class ManagedCompletionOwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-r3-api-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        from super_agent.bootstrap.application import Application

        self.app = Application(self.root / "state", _config())
        self.addCleanup(self.app.close)
        self.engine = self.app.engine
        self.store = self.app.store

    def _outbox(self, task_id):
        with self.store.tx(write=False) as db:
            return [json.loads(row["payload"]) for row in db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                (task_id,),
            ).fetchall()]

    def test_managed_completion_has_no_assignment_parameter(self):
        self.assertNotIn("assignment_id", inspect.signature(self.engine.finish_managed).parameters)
        self.assertNotIn("assignment_id", inspect.signature(self.engine.tickets.finish_managed).parameters)

    def test_explicit_old_assignment_is_rejected_without_state_change(self):
        task_id = self.engine.receive(_event("managed-old"))["task_id"]
        a = self.engine.claim("A")
        self.engine.recover()
        b = self.engine.claim("B")
        self.assertEqual(self.store.task(task_id)["task"]["current_assignment_id"], b["assignment_id"])
        outbox_before = self._outbox(task_id)

        with self.assertRaises(TypeError):
            self.engine.finish_managed(task_id, "failed", assignment_id=a["assignment_id"], error="old")

        row = self.store.task(task_id)["task"]
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["current_assignment_id"], b["assignment_id"])
        self.assertIsNone(row["error"])
        self.assertIsNone(row["result"])
        assignments = {item["id"]: item for item in self.store.assignments(task_id)}
        self.assertEqual(assignments[a["assignment_id"]]["status"], "interrupted")
        self.assertEqual(assignments[b["assignment_id"]]["status"], "running")
        with self.store.tx(write=False) as db:
            subs = db.execute(
                "SELECT assignment_id,status FROM subscriptions WHERE thread_id=?",
                (self.engine._task_thread_id(task_id),),
            ).fetchall()
        self.assertEqual({r["assignment_id"]: r["status"] for r in subs}[b["assignment_id"]], "active")
        self.assertEqual(self._outbox(task_id), outbox_before)

        out = self.engine.finish(task_id, "ready_for_review",
                                 result=json.dumps({"summary": "B ok"}),
                                 assignment_id=b["assignment_id"])
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(self.store.task(task_id)["task"]["result"], json.dumps({"summary": "B ok"}))
        self.assertEqual(len(self._outbox(task_id)), len(outbox_before) + 1)

    def test_managed_completion_without_assignment_still_works(self):
        task_id = self.engine.receive(_event("managed-ok"))["task_id"]
        claimed = self.engine.claim("worker-a")
        out = self.engine.finish_managed(task_id, "ready_for_review",
                                         result=json.dumps({"summary": "managed"}))
        self.assertEqual(out, "ready_for_review")
        self.assertEqual(self.store.task(task_id)["task"]["status"], "ready_for_review")
        self.assertEqual(self.store.assignments(task_id)[0]["id"], claimed["assignment_id"])

    def test_pause_release_still_uses_managed_transaction(self):
        task_id = self.engine.receive(_event("managed-pause"))["task_id"]
        self.engine.claim("worker-a")
        self.assertEqual(self.engine.control(task_id, "pause")["status"], "pausing")
        self.engine.tickets.finish_managed(
            task_id, "ready_for_review", result=json.dumps({"summary": "held"}),
            allowed_states=("pausing",),
        )
        self.assertEqual(self.store.task(task_id)["task"]["status"], "paused")
        self.assertEqual(self.engine.control(task_id, "resume")["status"], "ready_for_review")


class StrictWorktreeCleanupTests(unittest.TestCase):
    def setUp(self):
        # Match short_temporary_directory(), which resolves the configured root.
        # Windows CI can expose the temp directory through an 8.3 short name.
        self.root = (Path(tempfile.gettempdir()) / "sa-p1-r3-cleanup").resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _template_calls(self):
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            return TemporaryDirectory(**kwargs)

        return calls, factory

    @contextmanager
    def _override_temp_root(self, value):
        # Restoring an entire os.environ via patch.dict can drop inherited
        # empty-valued variables from the native Windows environment.
        key = "SA_P1_TEST_TMP_ROOT"
        previous = os.environ.get(key)
        os.environ[key] = value
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous

    def test_short_temporary_directory_does_not_swallow_cleanup_errors(self):
        calls, factory = self._template_calls()
        with patch.object(p1_test_paths, "TemporaryDirectory", factory), \
                self._override_temp_root(str(self.root)):
            tmp = p1_test_paths.short_temporary_directory("sa-p1-r3-strict-")
            path = Path(tmp.name)
            (path / "child").mkdir()
            (path / "child" / "file.txt").write_text("x", encoding="utf-8")
            tmp.cleanup()
        self.assertEqual(calls, [{"prefix": "sa-p1-r3-strict-", "dir": str(self.root)}])
        self.assertFalse(path.exists())
        self.assertFalse(list(self.root.glob("sa-p1-r3-strict-*")))

    def test_default_temporary_directory_does_not_swallow_cleanup_errors(self):
        calls, factory = self._template_calls()
        with patch.object(p1_test_paths, "TemporaryDirectory", factory), \
                self._override_temp_root(""), \
                patch.object(p1_test_paths, "DEFAULT_PATH_LIMIT", 10000):
            tmp = p1_test_paths.short_temporary_directory("sa-p1-r3-default-")
            path = Path(tmp.name)
            tmp.cleanup()
        self.assertEqual(calls, [{"prefix": "sa-p1-r3-default-"}])
        self.assertFalse(path.exists())

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_temp_root_overrides_preserve_empty_inherited_git_config(self):
        code = """import subprocess
import sys
import unittest
from tests.test_p1_rework_round3 import StrictWorktreeCleanupTests

names = [
    "test_default_temporary_directory_does_not_swallow_cleanup_errors",
    "test_short_temporary_directory_does_not_swallow_cleanup_errors",
]
suite = unittest.TestSuite(StrictWorktreeCleanupTests(name) for name in names)
if not unittest.TextTestRunner().run(suite).wasSuccessful():
    raise SystemExit(1)
result = subprocess.run(["git", "init", sys.argv[1]], capture_output=True)
if result.returncode:
    sys.stderr.buffer.write(result.stderr)
    raise SystemExit(result.returncode)
"""
        environment = dict(os.environ, GIT_CONFIG_COUNT="1",
                           GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0="")
        temporary = p1_test_paths.short_temporary_directory("sa-p1-git-env-")
        self.addCleanup(p1_test_paths.cleanup_temporary_directory, temporary)
        result = subprocess.run([sys.executable, "-B", "-c", code, temporary.name],
                                cwd=Path(__file__).resolve().parents[1],
                                env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cleanup_failure_is_not_swallowed(self):
        class Locked:
            name = str(self.root / "sa-p1-r3-locked")
            calls = 0

            def cleanup(self):
                self.calls += 1
                raise OSError(32, "The process cannot access the file because it is being used", None, 32)

        locked = Locked()
        with patch.object(p1_test_paths.time, "sleep", return_value=None) as slept:
            with self.assertRaises(OSError):
                p1_test_paths.cleanup_temporary_directory(locked)
        expected_calls = len(p1_test_paths.CLEANUP_RETRY_DELAYS) + 1 if os.name == "nt" else 1
        expected_sleeps = len(p1_test_paths.CLEANUP_RETRY_DELAYS) if os.name == "nt" else 0
        self.assertEqual(locked.calls, expected_calls)
        self.assertEqual(slept.call_count, expected_sleeps)

    @unittest.skipUnless(os.name == "nt", "Windows-specific cleanup errors")
    def test_cleanup_retries_transient_windows_errors_then_succeeds(self):
        class Flaky:
            name = str(self.root / "sa-p1-r3-flaky")
            calls = 0

            def cleanup(self):
                self.calls += 1
                path = Path(self.name)
                path.mkdir(exist_ok=True)
                if self.calls == 1:
                    raise OSError(code, "transient cleanup failure", None, code)
                path.rmdir()

        for code in (32, 145):
            with self.subTest(code=code), patch.object(p1_test_paths.time, "sleep") as slept:
                flaky = Flaky()
                p1_test_paths.cleanup_temporary_directory(flaky)
                self.assertEqual(flaky.calls, 2)
                self.assertEqual(slept.call_count, 1)
                self.assertFalse(Path(flaky.name).exists())


if __name__ == "__main__":
    unittest.main()
