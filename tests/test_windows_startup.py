"""Lock/port selection and an isolated Windows launcher restart."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from super_agent.domain.errors import UserError
from super_agent.infrastructure import windows_processes as win

ROOT = Path(__file__).resolve().parents[1]


class StartupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sa launcher ")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve()
        self.config = SimpleNamespace(runtime_role="all", feishu_enabled=False)

    def test_retained_lock_file_is_not_an_active_owner(self):
        path = self.state / "host.lock"
        path.write_bytes(b"0")
        self.assertIsNone(win.lock_owner(path))
        self.assertEqual(path.read_bytes(), b"0")

    def test_worker_skips_http_and_host_checks(self):
        self.config.runtime_role = "worker"
        with patch.object(win, "lock_owner") as lock, patch.object(win, "listener_pids") as listeners:
            self.assertEqual(win.startup_owners(self.state, 8765, self.config), {"host": None, "feishu": None})
            lock.assert_not_called()
            listeners.assert_not_called()

    def test_control_plane_checks_its_own_lock_and_previous_receiver(self):
        self.config.runtime_role = "control-plane"
        with patch.object(win, "lock_owner", side_effect=[21, 22]) as lock:
            self.assertEqual(win.startup_owners(self.state, 0, self.config), {"host": 21, "feishu": 22})
            self.assertEqual([c.args[0].name for c in lock.call_args_list], ["control-plane.lock", "feishu.lock"])

    def test_different_port_owner_blocks_restart(self):
        with patch.object(win, "lock_owner", return_value=21), patch.object(win, "listener_pids", return_value={42}):
            with self.assertRaisesRegex(UserError, "Port 8765.*PID 42"):
                win.startup_owners(self.state, 8765, self.config)

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_restart_real_host_and_preserve_unrelated_listener(self):
        # Copy just the launcher to avoid importing the developer's .env or configuration.
        root = self.state
        state = root / "isolated-test-state"
        state.mkdir()
        config = root / "simulation.json"
        config.write_text('{"executor_mode":"simulation","feishu_enabled":false}', encoding="utf-8")
        shutil.copy(ROOT / "run.ps1", root)
        scripts = root / "scripts"
        scripts.mkdir()
        shutil.copy(ROOT / "scripts/start-services.ps1", scripts)
        (scripts / "runtime-python.ps1").write_text(
            "function Get-SuperAgentPython { return $env:TEST_PYTHON }", encoding="ascii")
        env = dict(os.environ, PYTHONPATH=str(ROOT), TEST_PYTHON=sys.executable,
                   SUPER_AGENT_DATABASE_URL="", SUPER_AGENT_TOKEN="", PYTHONUTF8="1")
        old = subprocess.Popen([sys.executable, "-B", "-m", "super_agent", "--port", "0",
                                "--state-dir", str(state), "--config", str(config)],
                               cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def wait_for(predicate):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if result := predicate():
                    return result
                time.sleep(0.1)
            self.fail("Launcher did not finish switching hosts")

        shell = ["powershell.exe", "-NoProfile", "-NonInteractive"]

        def launcher(port):
            return shell + ["-File", str(root / "run.ps1"), "-Database", "sqlite", "-Port", str(port),
                            "-StateDir", str(state), "-Config", str(config)]

        new = None
        lock = state / "host.lock"
        try:
            wait_for(lambda: lock.exists() and win.lock_owner(lock) == old.pid)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                conflict = subprocess.run(launcher(port), cwd=root, env=env, capture_output=True, timeout=30)
                self.assertNotEqual(conflict.returncode, 0)
                self.assertIn(f"PID {os.getpid()}".encode(), conflict.stderr)
                self.assertIsNone(old.poll())
            new = subprocess.Popen(launcher(port), cwd=root, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.assertEqual(old.wait(timeout=30), 0, "previous host should exit through its shutdown handler")
            owners = wait_for(lambda: win.listener_pids(port))
            self.assertEqual(owners, {win.lock_owner(lock)})
            self.assertNotIn(old.pid, owners)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/status")
                self.assertEqual(json.loads(conn.getresponse().read())["database_backend"], "sqlite")
            finally:
                conn.close()
        finally:
            # Only signal the test host holding our fresh, isolated directory.
            owner = win.lock_owner(lock)
            if owner:
                subprocess.run(shell + ["-Command",
                    rf"[Threading.EventWaitHandle]::OpenExisting('Local\SuperAgent.Stop.{owner}').Set()"],
                    capture_output=True, check=True, timeout=10)
            old.wait(timeout=10)
            if new is not None:
                new.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
