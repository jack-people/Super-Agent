"""Model library integration with isolated state, credentials and loopback HTTP."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from super_agent import model_library as library, model_management as models
from super_agent.adapters.codex_cli import CodexClient
from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.domain.events import validate_event
from super_agent.runtime.context.model_window import resolve_window
from super_agent.runtime.model_worker import worker_chat, ModelWorkerError
from super_agent.runtime.worker_budget import WorkerBudget, task_token_usage


class ModelLibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = root / "state"
        self.state.mkdir()
        self.keys = root / "home" / ".super-agent" / "model-keys"
        home = patch.object(Path, "home", return_value=root / "home")
        home.start()
        self.addCleanup(home.stop)
        self.config = Config(executor_model="original", evaluator_model="original",
                             evaluator_endpoint="https://example.invalid/v1")
        self.calls = []
        calls = self.calls
        self.key = uuid.uuid4().hex
        key = self.key

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization"), None))
                self.reply({"data": [{"id": "local:1"}, {"id": "../invalid"}, {"id": key}]})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers.get("Authorization"), payload))
                if self.path.startswith("/redirect"):
                    self.send_response(307)
                    self.send_header("Location", "/v1/chat/completions")
                    self.end_headers()
                elif self.path.startswith("/denied"):
                    self.reply({"error": key}, 403)
                else:
                    message = {"content": "OK"}
                    if payload["model"] == "worker-test":
                        if not any(m.get("role") == "tool" for m in payload["messages"]):
                            fn = dict(name="write_file", arguments=json.dumps(dict(path="notes.md", content="v1")))
                            message = dict(content="", tool_calls=[dict(id="call_1", type="function", function=fn)])
                        else:
                            message = {"content": "submit"}
                    reason = "tool_calls" if message.get("tool_calls") else "stop"
                    self.reply({"choices": [{"message": message, "finish_reason": reason}],
                                "usage": {"prompt_tokens": 12, "completion_tokens": 3}})

            def reply(self, body, status=200):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.draft = dict(kind="api", base_url=self.url + "/v1", model="local:1", key=self.key,
                          name="Local test", window=65536, enabled=True)

    def action(self, action, data):
        return models.manage(self.state, self.config, action, data)

    def test_desktop_cli_fallback_requires_installed_executable(self):
        cli = library.codex_cli
        cli._desktop_cli.cache_clear()
        self.addCleanup(cli._desktop_cli.cache_clear)
        shell = self.state / "System32/WindowsPowerShell/v1.0/powershell.exe"
        shell.parent.mkdir(parents=True)
        shell.touch()
        binary = self.state / "app/resources/codex.exe"
        environment = SimpleNamespace(environ={"SystemRoot": str(self.state)})
        with patch.object(cli, "os", environment), patch.object(cli.subprocess, "run") as run:
            run.return_value.stdout = str(self.state).encode()
            self.assertIsNone(cli._desktop_cli())
            binary.parent.mkdir(parents=True)
            binary.touch()
            cli._desktop_cli.cache_clear()
            self.assertEqual(cli._desktop_cli(), str(binary))
            self.assertIn("Get-AppxPackage -Name OpenAI.Codex", run.call_args.args[0][-1])

    def test_discover_verify_and_key_lifecycle(self):
        self.assertEqual(self.action("discover", dict(self.draft, model="")), {"models": ["local:1"]})
        self.assertEqual(self.action("verify", self.draft), {"ok": True})
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertFalse(self.keys.exists())
        saved = self.action("save", self.draft)
        profile = saved["profiles"][0]
        self.assertTrue(profile["has_key"])
        self.assertNotIn(self.key, json.dumps(saved))
        self.assertNotIn("slot", profile)
        self.assertNotIn(self.key, (self.state / "model-library.json").read_text())
        path, = self.keys.glob("*.key")
        if os.name == "nt":
            self.assertNotIn(self.key.encode(), path.read_bytes())
        else:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        data = dict(self.draft, key="", id=profile["id"])
        self.assertEqual(self.action("verify", data), {"ok": True})
        self.assertTrue(all(call[1] == "Bearer " + self.key for call in self.calls))
        with self.assertRaises(UserError):
            self.action("discover", dict(data, base_url=self.url + "/different"))
        self.assertEqual(len(self.calls), 3)
        self.action("save", dict(data, key=uuid.uuid4().hex))
        self.assertFalse(path.exists())
        self.action("save", dict(data, clear_key=True))
        self.assertFalse(list(self.keys.glob("*.key")))
        self.action("verify", data)
        self.assertIsNone(self.calls[-1][1])
        self.action("save", dict(data, key=self.key))
        self.assertFalse(self.action("remove", {"id": profile["id"]})["profiles"])
        self.assertFalse(list(self.keys.glob("*.key")))

    def test_openai_profile_uses_completion_limit_for_probe_worker_and_gateway(self):
        draft = dict(self.draft, base_url="https://api.openai.com/v1", model="gpt-5.4-mini", key="")
        with patch.object(library, "open_request") as request:
            request.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
            self.assertEqual(self.action("verify", draft), {"ok": True})
            saved = self.action("save", draft)
            for row in saved["roles"].values():
                row["provider"] = saved["profiles"][0]["id"]
            models.save_settings(self.state, self.config, saved["roles"])
            with models.model_session(self.state, self.config):
                worker = models.worker_client(self.config, "executor", None, worker_chat)
                gateway = models.gateway(self.config, "verifier", HttpJsonModelGateway)
                self.assertEqual(worker.complete([], [])["content"], "OK")
                self.assertEqual(gateway.complete_text("test", "check", max_tokens=128), "OK")
            self.assertEqual(request.call_count, 3)
            for call, limit in zip(request.call_args_list, (64, worker.max_tokens, 128)):
                req = call.args[0]
                self.assertEqual(req.full_url, draft["base_url"] + "/chat/completions")
                body = json.loads(req.data)
                self.assertEqual(body["max_completion_tokens"], limit)
                self.assertNotIn("max_tokens", body)

    def test_custom_worker_gateway_and_usage(self):
        saved = self.action("save", self.draft)
        identifier = saved["profiles"][0]["id"]
        for row in saved["roles"].values():
            row["provider"] = identifier
        models.save_settings(self.state, self.config, saved["roles"])
        with models.model_session(self.state, self.config, "task") as session:
            for role in models.ROLES:
                self.assertEqual(session.choose(role)["model"], "local:1")
            worker = models.worker_client(self.config, "executor", None, worker_chat)
            self.assertEqual(resolve_window(self.config, worker), (65536, "model_profile"))
            budget = WorkerBudget(self.state / "worker-budget.sqlite", "task", self.config, provider=identifier)
            self.assertEqual(worker.complete([], [], budget=budget)["content"], "OK")
            gateway = models.gateway(self.config, "verifier", HttpJsonModelGateway)
            self.assertEqual(gateway.complete_text("test", "check"), "OK")
            session.roles["context_review"]["provider"] = "deepseek"
            other = models.worker_client(self.config, "context_review", worker, worker_chat)
            self.assertIsNot(other, worker)
            self.assertNotEqual(other.api_key, self.key)
        self.assertEqual(len(self.calls), 2)
        for path, authorization, body in self.calls:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(authorization, "Bearer " + self.key)
            self.assertEqual(body["model"], "local:1")
            self.assertIn("max_tokens", body)
            self.assertNotIn("max_completion_tokens", body)
            self.assertNotIn("thinking", body)
        usage = task_token_usage(self.state / "worker-budget.sqlite", ["task"])["task"]
        self.assertEqual(usage["total_tokens"], 30)
        self.assertEqual({row["provider"] for row in usage["breakdown"]}, {identifier})
        self.assertEqual({row["role"] for row in usage["breakdown"]}, {"verifier", "executor"})
        with self.assertRaises(UserError):
            self.action("remove", {"id": identifier})
        with self.assertRaises(UserError):
            self.action("save", dict(self.draft, id=identifier, enabled=False))

    def test_manual_model_survives_approval_and_uses_sandbox_tools(self):
        from io import BytesIO
        import test_direct_model_executor as dm

        repo = self.state.parent / "repo"
        dm._init_git_repo(repo)
        case = dm.DirectModelExecutorTests()
        cfg = case._config(repo, evaluator_mode="model_gateway", executor_review_enabled=True,
                           context_management_enabled=True, verifier_model="review-test")
        app = dm.Application(self.state, cfg)
        original = app.workers.executor.client
        sandbox = app.workers.executor.client = dm.LocalSandboxClient()
        self.addCleanup(sandbox.close)
        self.addCleanup(app.close)
        if hasattr(original, "close"):
            original.close()
        profile = models.manage(self.state, cfg, "save", dict(self.draft, model="worker-test"))["profiles"][0]
        replies = iter([json.dumps(dm._draft()), dm._verdict(dm._judgment(ref="file:notes.md"))])

        def original_endpoint(request, **opts):
            self.assertNotIn(self.key, str(request.headers))
            return BytesIO(json.dumps(dict(choices=[dict(message=dict(content=next(replies)))],
                                           usage=dict(prompt_tokens=11, completion_tokens=3))).encode())

        with patch("urllib.request.urlopen", side_effect=original_endpoint):
            event = case.event(thread_key="custom-model-task")
            draft = app.engine.receive(dict(event, executor_provider=profile["id"]))
            self.assertEqual(draft["decision"], "clarify")
            self.assertFalse(self.calls)
            approval = draft["clarification_prompt"].split("「")[-1].split("」")[0]
            created = app.engine.receive(dict(event, external_id="approved", text=approval))
            claimed = app.engine.claim(worker_id="custom-worker")
            self.assertEqual(claimed["execution_model"]["provider"], profile["id"])
            app.workers.execute(claimed)
        task = app.with_token_usage([app.store.task(created["task_id"])["task"]])[0]
        self.assertEqual(task["status"], "ready_for_review", task["error"])
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.calls[0][2]["tools"])
        self.assertEqual(task["token_usage"]["total_tokens"], 58)
        with app.store.tx(write=False) as db:
            calls = db.execute(
                "SELECT c.model_role,c.legacy_role,c.operation,a.provider,a.status,u.input_tokens,u.output_tokens FROM model_calls c "
                "JOIN model_call_attempts a ON a.call_id=c.call_id JOIN model_usage u ON u.attempt_id=a.attempt_id "
                "JOIN interaction_events e ON e.interaction_id=c.interaction_id WHERE e.task_id=?",
                (created["task_id"],)).fetchall()
            bodies = [r["body"] for r in db.execute("SELECT body FROM interaction_bodies")]
            actions = [r["kind"] for r in db.execute(
                "SELECT kind FROM interaction_events WHERE assignment_id=?", (claimed["assignment_id"],))]
        self.assertEqual(sum(r["input_tokens"] + r["output_tokens"] for r in calls), 58)
        worker = [r for r in calls if r["model_role"] == "worker"]
        self.assertEqual([r["operation"] for r in worker if r["legacy_role"] == "planner"], ["analyze_requirements"])
        self.assertEqual([r["provider"] for r in worker if r["operation"] == "execute_task"], [profile["id"]]*2)
        self.assertIn("tool.authorized", actions)
        self.assertIn("tool.returned", actions)
        self.assertIn("execution.ready_for_review", actions)
        self.assertFalse(any(self.key in body or self.url in body for body in bodies))
        self.assertNotIn(self.key, json.dumps(task))
        self.assertNotIn(self.url, json.dumps(task))
        self.assertFalse((repo / "notes.md").exists())
        self.assertEqual((Path(json.loads(task["result"])["worktree"]) / "notes.md").read_text(), "v1")

    def test_group_profiles_legacy_migration_hidden_references_and_planner_boundary(self):
        from tests.test_execution_book import v2_config
        profile = self.action("save", self.draft)["profiles"][0]
        identifier = profile["id"]
        spec = dict(provider=identifier, deepseek="", codex="")
        path = self.state / "model-settings.json"
        path.write_text(json.dumps(dict(router=spec, memory=spec)))
        saved = models.settings(self.state, self.config)
        self.assertNotIn(self.key, json.dumps(saved))
        self.assertNotIn(self.url, json.dumps(saved["groups"]))
        groups = saved["groups"]
        groups["overrides"]["memory"] = dict(provider="deepseek", deepseek="", codex="")
        groups["core"]["router"] = groups["overrides"]["memory"].copy()
        models.save_settings(self.state, self.config, groups=groups, revision=saved["revision"])
        with self.assertRaises(UserError):
            self.action("remove", dict(id=identifier))
        with self.assertRaises(UserError):
            self.action("save", dict(self.draft, id=identifier, enabled=False))
        cfg = v2_config(planner_model="initial-pro")
        data = models.settings(self.state, cfg)
        data["groups"]["special"]["planner"] = spec
        data["groups"]["core"]["worker"] = spec
        with self.assertRaises(UserError):
            models.save_settings(self.state, cfg, groups=data["groups"], revision=data["revision"])
        self.assertFalse(self.calls)

    def test_changed_connection_cannot_take_over_confirmed_task(self):
        profile = self.action("save", self.draft)["profiles"][0]
        identifier = profile["id"]
        session = models.ModelSession(self.state, self.config)
        choice = session.choose("executor", identifier)
        self.assertNotIn(self.url, json.dumps(choice))
        self.assertNotIn(self.key, json.dumps(choice))
        self.action("save", dict(self.draft, id=identifier, model="other"))
        with models.model_session(self.state, self.config):
            with self.assertRaises(UserError):
                models.worker_client(self.config, "executor", None, worker_chat, choice)
        self.action("save", dict(self.draft, id=identifier, enabled=False))
        with self.assertRaises(UserError):
            models.ModelSession(self.state, self.config).choose("executor", identifier)
        self.assertFalse(self.calls)

    def test_connection_validation_and_no_redirects_or_error_body_leaks(self):
        for url in ("file:///home", "http://example.com", "https://user@host", "http://169.254.169.254",
                    self.url + "?key=hidden", "https://example.com/#fragment", self.url + "/../api"):
            with self.assertRaises(UserError):
                self.action("verify", dict(self.draft, base_url=url))
        with self.assertRaises(UserError):
            self.action("save", dict(self.draft, key_env="PATH"))
        self.assertFalse(self.calls)
        for path in ("/redirect", "/denied"):
            with self.assertRaises(UserError) as exc:
                self.action("verify", dict(self.draft, base_url=self.url + path))
            self.assertNotIn(self.key, str(exc.exception))
        self.assertEqual(len(self.calls), 2)
        saved = self.action("save", dict(self.draft, base_url=self.url + "/denied"))
        identifier = saved["profiles"][0]["id"]
        with models.model_session(self.state, self.config) as session:
            worker = models.worker_client(self.config, "executor", None, worker_chat, session.choose("executor", identifier))
            with self.assertRaises(ModelWorkerError) as exc:
                worker.complete([])
            self.assertNotIn(self.key, str(exc.exception))

    def test_codex_profile_and_manual_scope(self):
        with patch("super_agent.adapters.codex_cli.executable", return_value="codex"):
            data = dict(kind="codex", name="CLI test", model="cli-test")
            profile = self.action("save", data)["profiles"][0]
            with self.assertRaises(UserError):
                self.action("save", dict(data, key=self.key))
            with models.model_session(self.state, self.config) as session:
                choice = session.choose("executor", profile["id"])
                chat = models.worker_client(self.config, "executor", None, worker_chat, choice)
                self.assertIsInstance(chat, CodexClient)
                self.assertEqual(chat.requested_model, "cli-test")
        event = dict(source="manual", actor="user", repository="example/demo", addressed=True, text="x",
                     kind="issue", external_id="id", executor_provider=profile["id"])
        self.assertEqual(validate_event(event)["executor_provider"], profile["id"])
        with self.assertRaises(UserError):
            validate_event(dict(event, source="github"))
