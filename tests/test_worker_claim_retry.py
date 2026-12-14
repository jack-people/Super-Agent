import unittest
import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

from super_agent.runtime.workers import Workers
from super_agent.runtime.opensandbox_executor import OpenSandboxExecutor


class WorkerClaimRetryTests(unittest.TestCase):
    def test_sandbox_wait_pulses_without_progress_and_stops_on_error(self):
        executor = object.__new__(OpenSandboxExecutor)
        executor.config = Mock(heartbeat_timeout=0.15, task_timeout=3)
        pulse = threading.Event()
        with self.assertRaises(RuntimeError):
            with executor._command_heartbeat(pulse.set):
                self.assertTrue(pulse.wait(2))
                raise RuntimeError("command failed")
        pulse.clear()
        self.assertFalse(pulse.wait(0.15))

    def test_transient_claim_error_retries_without_executing_twice(self):
        engine = Mock()
        engine.execution_operation.side_effect = nullcontext
        task = {"id": "queued"}
        engine.claim.side_effect = [RuntimeError("database unavailable"), task]
        workers = Workers(engine, Path("."), executor=object())
        workers.stop.wait = Mock()
        workers.execute = Mock(side_effect=lambda _: workers.stop.set())
        with self.assertLogs("super_agent.runtime.workers", level="WARNING"):
            workers.loop()
        workers.stop.wait.assert_called_once_with(1)
        workers.execute.assert_called_once_with(task)
        engine.finish.assert_not_called()
