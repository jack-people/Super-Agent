"""Offline contract tests for per-role settings, task routing and CLI accounting."""
import json
import os
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from super_agent import model_management as models
from super_agent.adapters.codex_cli import CodexClient
from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.domain.events import validate_event
from super_agent.runtime.model_worker import ModelWorkerError, worker_chat
from super_agent.runtime.context.model_window import resolve_window
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget, task_token_usage


def result(content, calls=None, usage=True):
    reply = {"content": content, "tool_calls": calls or []}
    events = [{"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(reply)}},
              {"type": "turn.completed"}]
    if usage:
        events[-1]["usage"] = dict(input_tokens=501, cached_input_tokens=410, output_tokens=40, reasoning_output_tokens=20)
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


class ModelManagementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "worker-budget.sqlite"
        self.cfg = Config(executor_model="deepseek-flash", evaluator_model="deepseek-v4-flash",
                          evaluator_endpoint="https://example.invalid/v1")
        self.roles = models.settings(self.root, self.cfg)["roles"]
        cli = patch("super_agent.adapters.codex_cli.executable", return_value="codex")
        cli.start()
        self.addCleanup(cli.stop)

    def test_each_role_selectable_and_preferences_do_not_mutate_other_tasks(self):
        self.assertEqual(len(self.roles), 11)
        with models.model_session(self.root, self.cfg) as first:
            for name in self.roles:
                self.roles[name] = dict(provider="codex", deepseek="", codex="test-" + name)
            models.save_settings(self.root, self.cfg, self.roles)
            with models.model_session(self.root, self.cfg) as second:
                for name in self.roles:
                    self.assertEqual(second.choose(name)["model"], "test-" + name)
                self.assertEqual(models.gateway(self.cfg, "summary", HttpJsonModelGateway).model_name, "test-summary")
                self.assertEqual(models.worker_client(self.cfg, "context_review", None, worker_chat).model,
                                 "test-context_review")
            self.assertIs(models.current(), first)
            self.assertEqual(first.choose("executor")["provider"], "deepseek")
        self.assertIsNone(models.current())
        self.assertEqual(models.read_roles(self.root, self.cfg), self.roles)
        self.assertEqual(self.cfg.executor_model, "deepseek-flash")

    def test_local_catalog_and_independent_context_reviewer(self):
        (self.root / "models_cache.json").write_text(json.dumps({"models": [
            dict(slug="local-a", visibility="list", context_window=250000),
            dict(slug="local-b", visibility="list", context_window=125000),
            dict(slug="hidden", visibility="hide", context_window=45000),
        ]}), encoding="utf-8")
        with patch("super_agent.adapters.codex_cli.os.environ", dict(os.environ, CODEX_HOME=str(self.root))):
            data = models.settings(self.root, self.cfg)
            self.assertEqual(data["codex_models"], ["local-a", "local-b"])
            with models.model_session(self.root, self.cfg) as session:
                session.roles.update(data["roles"])
                session.roles["context_review"]["provider"] = "deepseek"
                codex = session.codex("local-a", worker=True)
                self.assertEqual(resolve_window(self.cfg, codex), (250000, "codex_catalog"))
                self.assertEqual(resolve_window(self.cfg, session.codex("")), (125000, "codex_catalog_min"))
                review = models.worker_client(self.cfg, "context_review", codex, worker_chat)
                self.assertNotIsInstance(review, CodexClient)
                self.assertEqual(review.model, self.cfg.executor_model)

    def test_rejects_commands_unknown_fields_and_channel_overrides(self):
        for value in ("a b", "--model", "https://invalid", "../file", "", "x\n", 5):
            row = dict(self.roles["executor"], codex=value)
            if not value:
                row["api_key"] = "invalid"
            with self.assertRaises(UserError):
                models.save_settings(self.root, self.cfg, dict(self.roles, executor=row))
        event = dict(source="github", actor="user", repository="example/demo", addressed=True, text="x",
                     kind="issue", external_id="id", executor_provider="codex")
        with self.assertRaises(UserError):
            validate_event(event)
        with self.assertRaises(UserError):
            validate_event(dict(event, source="manual", executor_provider="shell"))
        self.assertEqual(validate_event(dict(event, source="manual"))["executor_provider"], "codex")

    def test_cli_json_events_run_offline_and_route_only_permitted_tools(self):
        cli = CodexClient("test-id", max_tokens=3000, timeout=15)
        ledger = WorkerBudget(self.path, "task", self.cfg, provider="codex")
        response = result("", [dict(name="read_file", arguments='{"path":"a"}')])

        def launch(args, **opts):
            self.assertFalse(opts["shell"])
            self.assertEqual(args[1], "exec")
            self.assertEqual(args[args.index("--model") + 1], "test-id")
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            self.assertTrue(Path(args[args.index("--output-schema") + 1]).is_file())
            self.assertNotIn("test user input", " ".join(args))
            self.assertNotIn("SUPER_AGENT_DATABASE_URL", opts["env"])
            self.assertNotIn("OPENAI_API_KEY", opts["env"])
            return subprocess.Popen([sys.executable, "-c",
                "import sys; assert b'test user input' in sys.stdin.buffer.read(); sys.stdout.buffer.write("
                + repr(response) + ")"], **opts)

        isolated = dict(os.environ, SUPER_AGENT_DATABASE_URL="unused", OPENAI_API_KEY="unused")
        with patch("super_agent.adapters.codex_cli.os.environ", isolated), \
                patch("super_agent.adapters.codex_cli.Popen", side_effect=launch):
            reply = cli.complete([dict(role="user", content="test user input")],
                                 [{"function": {"name": "read_file"}}], budget=ledger)
        self.assertEqual(reply["tool_calls"][0]["name"], "read_file")
        self.assertEqual(ledger.snapshot()["task_tokens"], 541)
        with models.model_session(self.root, self.cfg, "task"):
            gw = models.gateway(self.cfg, "verifier", HttpJsonModelGateway)
            body = json.dumps(dict(choices=[dict(message=dict(content="ok"))],
                                   usage=dict(prompt_tokens=60, completion_tokens=15))).encode()
            with patch("urllib.request.urlopen", return_value=BytesIO(body)):
                gw.complete_text("check", "evidence")
        usage = task_token_usage(self.path, ["task"])["task"]
        self.assertEqual(usage["total_tokens"], 616)
        self.assertEqual(usage["prompt_tokens"], 561)
        self.assertEqual(usage["completion_tokens"], 55)
        self.assertEqual({u["provider"] for u in usage["breakdown"]}, {"deepseek", "codex"})
        self.assertEqual(ledger.snapshot()["task_tokens"], 541)

    def test_windows_busy_directory_retries_cleanup_without_repeating_or_recharging_turn(self):
        cli = CodexClient("", max_tokens=400, timeout=10)
        ledger = WorkerBudget(self.path, "task", self.cfg, provider="codex")
        busy = PermissionError("busy")
        busy.winerror = 32
        removed = []
        remove = Path.rmdir
        finished = threading.Event()

        def cleanup(path):
            removed.append(str(path))
            if len(removed) == 1:
                raise busy
            remove(path)
            finished.set()

        def launch(args, **opts):
            opts["stdout"].write(result("done"))
            return Mock(returncode=0, poll=lambda: 0)

        with patch("super_agent.adapters.codex_cli.Popen", side_effect=launch) as call, \
                patch.object(Path, "rmdir", new=cleanup):
            reply = cli.complete([], [], budget=ledger)
            self.assertTrue(finished.wait(5))
        self.assertEqual(reply["content"], "done")
        call.assert_called_once()
        self.assertEqual(removed, [call.call_args.kwargs["cwd"]] * 2)
        self.assertFalse(Path(removed[0]).exists())
        self.assertEqual(ledger.snapshot()["task_tokens"], 541)

    def test_cleanup_error_does_not_hide_the_original_cli_error(self):
        cli = CodexClient("", max_tokens=400, timeout=10)
        with patch("super_agent.adapters.codex_cli.Popen", side_effect=OSError("launch failed")) as call, \
                patch.object(Path, "rmdir", side_effect=OSError("cleanup failed")), \
                self.assertLogs("super_agent.adapters.codex_cli", level="WARNING"), \
                self.assertRaises(ModelWorkerError) as error:
            cli.complete([])
        self.addCleanup(shutil.rmtree, call.call_args.kwargs["cwd"])
        self.assertEqual(str(error.exception.__cause__), "launch failed")

    def test_invalid_output_missing_usage_cancellation_and_quota(self):
        cli = CodexClient("", max_tokens=400, timeout=10)
        ledger = WorkerBudget(self.path, "task", self.cfg, provider="codex")

        def launch(args, **opts):
            opts["stdout"].write(result("", [dict(name="not_offered", arguments="{}")], usage=False))
            return Mock(returncode=0, poll=lambda: 0)

        with patch("super_agent.adapters.codex_cli.Popen", side_effect=launch) as call:
            with self.assertRaises(ModelWorkerError):
                cli.complete([], [], budget=ledger)
            usage = task_token_usage(self.path, ["task"])["task"]
            self.assertIsNone(usage["total_tokens"])
            self.assertEqual(usage["unconfirmed_requests"], 1)
            with self.assertRaises(BudgetExceeded):
                cli.complete([], [], budget=WorkerBudget(self.path, "t", Config(executor_task_tokens=1)))
            cli.cancelled = lambda: True
            with self.assertRaises(ModelWorkerError):
                cli.complete([], [], budget=ledger)
            self.assertEqual(call.call_count, 1)
