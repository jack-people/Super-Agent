"""Additional config, input-budget and cancellation boundary tests."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.core import Application, Config, UserError, validate_event


class LimitsTests(unittest.TestCase):
    def event(self):
        return {"source": "manual", "external_id": "limits-1", "repository": "example/demo", "actor": "local-user", "kind": "issue", "text": "Check export", "addressed": True}

    def test_config_rejects_scalar_allowlists_and_invalid_values(self):
        for values in ({"allowed_actors": "local-user"}, {"allowed_actors": []}, {"proactive_kinds": "issue"}, {"workers": True}, {"auto_accept": "false"}, {"step_delay": float("nan")}, {"task_timeout": float("inf")}):
            with self.subTest(values=values), self.assertRaises(UserError):
                Config(**values)

    def test_config_copies_allowlist_before_authorization_use(self):
        actors = ["local-user"]
        config = Config(allowed_actors=actors, proactive_kinds=["issue"])
        actors.append("attacker")
        self.assertEqual(config.allowed_actors, ("local-user",))
        self.assertEqual(config.proactive_kinds, ("issue",))

    def test_event_bounds_and_explicit_boolean(self):
        for overrides in ({"text": "x" * 12001}, {"external_id": "x" * 201}, {"addressed": "true"}, {"actor": " "}, {"source": "unknown"}):
            with self.subTest(overrides=overrides), self.assertRaises(UserError):
                validate_event({**self.event(), **overrides})

    def test_worker_time_budget_is_enforced(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory), Config(step_delay=0, task_timeout=1))
            try:
                app.engine.receive(self.event())
                claimed = app.engine.claim()
                with patch("super_agent.core.time.monotonic", side_effect=[0, 2]):
                    with self.assertRaisesRegex(TimeoutError, "budget exceeded"):
                        app.workers.execute(claimed)
                self.assertFalse(list(Path(directory).rglob("report.json")))
            finally:
                app.close()

    def test_cancelled_worker_writes_no_report(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory), Config(step_delay=0))
            try:
                task_id = app.engine.receive(self.event())["task_id"]
                claimed = app.engine.claim()
                app.engine.cancel(task_id)
                app.workers.execute(claimed)
                self.assertEqual(app.store.task(task_id)["task"]["status"], "cancelled")
                self.assertFalse(list(Path(directory).rglob("report.json")))
            finally:
                app.close()

    def test_cooperative_shutdown_requeues_attempt(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory), Config(step_delay=0))
            try:
                task_id = app.engine.receive(self.event())["task_id"]
                claimed = app.engine.claim()
                app.workers.stop.set()
                app.workers.execute(claimed)
                task = app.store.task(task_id)["task"]
                self.assertEqual(task["status"], "queued")
                self.assertEqual(task["attempt"], 1)
                self.assertIsNone(task["result"])
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
