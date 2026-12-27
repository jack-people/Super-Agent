"""Actual CLI/config/HTML/API launch smoke test on an ephemeral local port."""
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from super_agent import __version__
from super_agent.core import Application, Config
from super_agent.runtime.executors import SimulatedExecutor
from super_agent.server import make_server


class StartupBannerTests(unittest.TestCase):
    def launch(self, mode, *, role="all", saved=None, **options):
        from super_agent import __main__ as cli

        with TemporaryDirectory() as directory:
            state = Path(directory)
            config = state / "test.json"
            config.write_text(json.dumps(dict(
                executor_mode=mode, workspace_root=directory, executor_command=["example"],
                executor_endpoint="https://example.invalid", executor_model="test-model",
                local_dashboard_access=True, **options,
            )), encoding="utf-8")
            if saved:
                (state / "executor-mode").write_text(saved, encoding="utf-8")
            argv = ["super_agent", "--config", str(config), "--role", role, "--state-dir", directory,
                    "--database-url=", "--web-backend", "legacy"]
            # Let Application resolve the persisted mode. Stop before starting any background work.
            signals = {}
            with (patch.object(cli.sys, "argv", argv),
                  patch.object(cli.signal, "signal", side_effect=signals.__setitem__),
                  patch("super_agent.runtime.workers.create_executor", side_effect=SimulatedExecutor),
                  patch("super_agent.infrastructure.dependency_probe.DependencyProbe.unhealthy", return_value=[]),
                  patch.object(Application, "start", side_effect=lambda: signals[cli.signal.SIGTERM]()),
                  patch.object(cli, "make_server") as server, patch("builtins.print") as output):
                server.return_value.server_port = 8765
                cli.main()
            return "\n".join(call.args[0] for call in output.call_args_list)

    def test_all_executor_banners_for_dashboard_and_worker(self):
        cases = [
            ("simulation", {}, "SIMULATION ONLY"),
            ("local_process", {}, "LOCAL PROCESS (UNSANDBOXED)"),
            ("agy_cli", {"executor_sandbox": True}, "AGY CLI (SANDBOXED)"),
            ("agy_cli", {"executor_sandbox": False}, "AGY CLI (UNSANDBOXED)"),
            ("opensandbox", {}, "OPENSANDBOX (deny_all)"),
            ("opensandbox", {"opensandbox_network_policy": "unrestricted"}, "OPENSANDBOX (unrestricted)"),
            ("direct_model", {}, "DIRECT MODEL (OpenSandbox tools, network=deny_all)"),
            ("direct_model", {"executor_sandbox": False, "opensandbox_network_policy": "unrestricted"},
             "DIRECT MODEL (OpenSandbox tools, network=unrestricted)"),
        ]
        for role in ("all", "worker"):
            for mode, options, label in cases:
                with self.subTest(role=role, mode=mode, options=options):
                    text = self.launch(mode, role=role, **options)
                    first = text.splitlines()[0]
                    self.assertIn(label, first)
                    self.assertIn(f" | mode={mode}", first)
                    if role == "worker":
                        self.assertIn("role=worker", first)
                    if mode != "local_process":
                        self.assertNotIn("local process", text.lower())

    def test_model_only_network_request_does_not_claim_enforcement(self):
        for mode in ("opensandbox", "direct_model"):
            with self.subTest(mode=mode):
                text = self.launch(mode, opensandbox_network_policy="allow_llm_only")
                self.assertIn("allow_llm_only requested, SDK default=allow, no egress rules", text)

    def test_dashboard_uses_saved_mode_and_worker_uses_its_own_config(self):
        self.assertIn("SIMULATION ONLY | mode=simulation", self.launch("direct_model", saved="simulation"))
        self.assertIn(" | mode=direct_model", self.launch("direct_model", role="worker", saved="simulation"))

    def test_control_plane_reports_configuration_without_local_workers(self):
        text = self.launch("direct_model", role="control-plane", workers=3)
        self.assertIn("CONTROL PLANE | configured_mode=direct_model", text)
        self.assertIn("Workers: 0", text)
        self.assertNotIn("LOCAL PROCESS", text)


class LaunchTests(unittest.TestCase):
    def test_direct_dashboard_access_disabled_on_wildcard_bind(self):
        from http.server import ThreadingHTTPServer
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = Application(Path(temp.name), Config(local_dashboard_access=True))
        self.addCleanup(app.close)
        # Exercise the wildcard policy without exposing a test server outside loopback.
        with patch("super_agent.server.ThreadingHTTPServer",
                   side_effect=lambda address, handler: ThreadingHTTPServer(("127.0.0.1", 0), handler)):
            server = make_server(app, 0, os.urandom(16).hex(), host="0.0.0.0", backend="legacy")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/status")
        self.assertFalse(json.loads(conn.getresponse().read())["authenticated"])
        conn.request("POST", "/api/events", "{}", {"Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 401)

    def test_local_dashboard_without_login_preserves_request_boundaries(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = Application(Path(temp.name), Config(local_dashboard_access=True))
        self.addCleanup(app.close)
        server = make_server(app, 0, os.urandom(16).hex())
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, body=None, **headers):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                if body is None:
                    conn.request("GET", path, headers=headers)
                else:
                    conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json", **headers})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        self.assertTrue(request("/api/status")[1]["authenticated"])
        self.assertEqual(request("/api/route-traces")[0], 200)
        event = dict(source="manual", actor="local-user", repository="example/demo",
                     external_id="direct-local", kind="issue", text="Add dashboard test", addressed=True)
        self.assertEqual(request("/api/events", event, Origin="https://example.com")[0], 403)
        self.assertEqual(request("/api/events", event, Host="example.com")[0], 403)
        code, task = request("/api/events", event)
        self.assertEqual(code, 200)
        self.assertEqual(task["decision"], "accepted")
        self.assertEqual(request("/api/tasks/" + task["task_id"] + "/cancel", {})[0], 200)
        self.assertEqual(request("/api/settings/executor-mode", {})[0], 401)
        self.assertEqual(request("/api/feishu/events", {})[0], 401)

    def test_dashboard_switches_configured_executor_and_persists_selection(self):
        with TemporaryDirectory(prefix="super-agent-switch-") as directory:
            state_dir = Path(directory)
            config = Config(executor_mode="opensandbox", executor_command=("python",), workspace_root=directory)
            with patch("super_agent.runtime.workers.create_executor", side_effect=SimulatedExecutor) as build:
                app = Application(state_dir, config, start_in_simulation=True)
                server = make_server(app, 0, "switch-test-token-123456")
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)

                def request(path, data=None, *, authenticated=True):
                    headers = {"X-Super-Agent-Token": "switch-test-token-123456"} if authenticated else {}
                    if data is None:
                        connection.request("GET", path, headers=headers)
                    else:
                        headers["Content-Type"] = "application/json"
                        connection.request("POST", path, json.dumps(data), headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())

                endpoint = "/api/settings/executor-mode"
                try:
                    _, status = request("/api/status")
                    self.assertEqual(status["mode"], "simulation")
                    self.assertEqual(status["executor_modes"], ["opensandbox", "simulation"])
                    self.assertEqual(request(endpoint, {"mode": "opensandbox"}, authenticated=False)[0], 401)
                    self.assertEqual(request(endpoint, {"mode": "local_process"})[0], 400)
                    with app.engine.execution_operation():
                        self.assertEqual(request(endpoint, {"mode": "opensandbox"})[0], 400)
                    self.assertEqual(request(endpoint, {"mode": "opensandbox"}), (200, {"mode": "opensandbox"}))
                    _, status = request("/api/status")
                    self.assertEqual((status["mode"], status["database_backend"]), ("opensandbox", "sqlite"))
                    self.assertEqual(app.workers.executor.config.executor_mode, "opensandbox")
                    self.assertIs(app.engine.dispatcher.config, app.engine.router.config)
                    _, event = request("/api/events", {
                        "source": "manual", "external_id": "switch-event", "repository": config.repository,
                        "actor": config.allowed_actors[0], "kind": "issue", "text": "Add settings test", "addressed": True,
                    })
                    self.assertEqual(event["decision"], "accepted")
                    self.assertEqual(request(endpoint, {"mode": "simulation"})[0], 400)
                    app.engine.cancel(event["task_id"])
                    self.assertEqual(request(endpoint, {"mode": "simulation"})[0], 200)
                    self.assertEqual(request(endpoint, {"mode": "opensandbox"})[0], 200)
                    self.assertEqual(build.call_count, 2)
                finally:
                    connection.close()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                    app.close()

                reopened = Application(state_dir, config, start_in_simulation=True)
                try:
                    self.assertEqual(reopened.engine.config.executor_mode, "opensandbox")
                finally:
                    reopened.close()

    def test_cli_serves_dashboard_and_accepts_authenticated_event(self):
        root = Path(__file__).resolve().parent.parent
        with TemporaryDirectory(prefix="super-agent-launch-") as directory:
            environment = dict(os.environ, PYTHONUTF8="1", SUPER_AGENT_DATABASE_URL="", SUPER_AGENT_TOKEN="launch-test-token-123456", SUPER_AGENT_WEBHOOK_SECRET="")
            process = subprocess.Popen(
                [sys.executable, "-u", "-B", "-m", "super_agent", "--port", "0", "--state-dir", directory, "--config", str(root / "config/default.example.json")],
                cwd=root, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8",
            )
            deadline = threading.Timer(10, process.kill)
            deadline.start()
            connection = None
            try:
                first = process.stdout.readline()
                match = re.search(r"http://127\.0\.0\.1:(\d+)", first)
                self.assertIsNotNone(match, first)
                self.assertIn(f"Super-Agent {__version__}", first)
                self.assertIn("SIMULATION ONLY", first)
                connection = http.client.HTTPConnection("127.0.0.1", int(match.group(1)), timeout=5)
                connection.request("GET", "/")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn("text/html", response.getheader("Content-Type"))
                self.assertIn("Super-Agent 研发协作控制台", response.read().decode("utf-8"))
                connection.request("GET", "/api/status")
                response = connection.getresponse()
                status = json.loads(response.read())
                self.assertEqual(status["mode"], "simulation")
                self.assertEqual(status["repository"], "example/demo")
                self.assertFalse(status["github_webhook_enabled"])
                body = json.dumps({"source": "manual", "external_id": "launch-event", "repository": "example/demo", "actor": "local-user", "kind": "issue", "text": "Add CLI smoke test", "addressed": True})
                connection.request("POST", "/api/events", body, {"Content-Type": "application/json", "X-Super-Agent-Token": environment["SUPER_AGENT_TOKEN"]})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["decision"], "accepted")
            finally:
                if connection:
                    connection.close()
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
                deadline.cancel()
                process.stdout.close()


if __name__ == "__main__":
    unittest.main()
