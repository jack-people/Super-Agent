"""Batch 02/03: run_command — authorization, argv validation, timeout, cancel, output limit."""
from __future__ import annotations

import json
import unittest

from super_agent.tools import create_tool_registry, serialize_for_model
from super_agent.tools.result import CANCELLED, COMMAND_FAILED, INVALID_ARGUMENTS, PERMISSION_DENIED, TIMEOUT
from tests.tool_test_support import context_for, setup_sandbox

FULL = ("workspace.read", "workspace.write", "commands.run")


class RunCommandToolTests(unittest.TestCase):
    def setUp(self):
        self.client, self.sid, self.baseline = setup_sandbox({"app.py": "print('hello')\n"})
        self.addCleanup(self.client.close)
        self.registry = create_tool_registry()

    def _ctx(self, **kwargs):
        kwargs.setdefault("permissions", FULL)
        return context_for(self.client, self.sid, baseline=self.baseline, **kwargs)

    def _run(self, ctx, argv, **extra):
        args = {"argv": argv}
        args.update(extra)
        return self.registry.execute("run_command", args, ctx)

    def test_authorization_requires_commands_run_and_write(self):
        cases = [
            ("workspace.read",),
            ("workspace.read", "workspace.write"),
            ("workspace.read", "commands.run"),
            ("workspace.read", "checks.run"),
        ]
        for perms in cases:
            with self.subTest(perms=perms):
                ctx = self._ctx(permissions=perms)
                res = self._run(ctx, ["python3", "-c", "print(1)"])
                self.assertEqual(res.code, PERMISSION_DENIED)
        self.assertEqual(len(self.client.commands_run), 0)
        ok = self._run(self._ctx(), ["python3", "-c", "print(1)"])
        self.assertTrue(ok.ok, ok.message)
        self.assertEqual(ok.data["exit_code"], 0)
        self.assertEqual(ok.data["stdout"].strip(), "1")

    def test_argument_bounds(self):
        ctx = self._ctx()
        self.assertEqual(self._run(ctx, []).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["x"] * 41).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["a" * 1001]).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["a\x00b"]).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, [""]).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["python3"], timeout_seconds=0).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["python3"], timeout_seconds=-5).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, ["python3"], timeout_seconds=1.5).code, INVALID_ARGUMENTS)
        self.assertEqual(self.registry.execute("run_command", {}, ctx).code, INVALID_ARGUMENTS)
        self.assertEqual(self._run(ctx, "python3").code, INVALID_ARGUMENTS)

    def test_nonzero_exit_is_reported_as_command_failure(self):
        res = self._run(self._ctx(), ["python3", "-c", "import sys; print('oops'); sys.exit(3)"])
        self.assertFalse(res.ok)
        self.assertEqual(res.code, COMMAND_FAILED)
        self.assertEqual(res.data["exit_code"], 3)
        self.assertIn("oops", res.data["stdout"])
        payload = json.loads(serialize_for_model(res))
        self.assertFalse(payload["ok"])
        self.assertIn("error", payload)
        self.assertEqual(payload["exit_code"], 3)

    def test_long_output_is_truncated_and_bounded(self):
        res = self._run(self._ctx(), ["python3", "-c", "print('A' * 20000)"])
        self.assertTrue(res.ok)
        self.assertTrue(res.truncated)
        self.assertIn("[truncated]", res.data["stdout"])
        self.assertLess(len(res.data["stdout"]), 3_000)
        self.assertLessEqual(len(serialize_for_model(res)), 6_000)

    def test_timeout_and_remaining_task_time(self):
        res = self._run(self._ctx(), ["python3", "-c", "import time; time.sleep(5)"], timeout_seconds=1)
        self.assertEqual(res.code, TIMEOUT)
        self.assertFalse(res.ok)

        short = self._ctx(deadline_in=0.8)
        res2 = self._run(short, ["python3", "-c", "import time; time.sleep(5)"], timeout_seconds=10)
        self.assertEqual(res2.code, TIMEOUT)
        self.assertLessEqual(self.client.commands_run[-1]["timeout"], 0.8)

        clamped = self._run(self._ctx(deadline_in=300), ["python3", "-c", "print(1)"], timeout_seconds=999)
        self.assertTrue(clamped.ok)
        self.assertEqual(self.client.commands_run[-1]["timeout"], 120.0)

    def test_cancelled_task_does_not_start_command(self):
        ctx = self._ctx(cancelled=lambda: True)
        res = self._run(ctx, ["python3", "-c", "print(1)"])
        self.assertEqual(res.code, CANCELLED)
        self.assertEqual(len(self.client.commands_run), 0)

    def test_default_timeout_is_60_seconds(self):
        res = self._run(self._ctx(deadline_in=300), ["python3", "-c", "print(1)"])
        self.assertTrue(res.ok)
        self.assertEqual(self.client.commands_run[-1]["timeout"], 60.0)


if __name__ == "__main__":
    unittest.main()
