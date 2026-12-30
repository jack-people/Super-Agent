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
import time
import unittest
from unittest.mock import Mock, patch

from super_agent import model_management as models
from super_agent.adapters.codex_cli import CodexClient
from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.domain.events import validate_event
from super_agent.runtime.model_worker import ModelWorkerError, run_tool_loop, worker_chat
from super_agent.runtime.context.model_window import resolve_window
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget, task_token_usage
from tests.test_execution_book import v2_config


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
        self.assertEqual(len(self.roles), 13)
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

    def test_inheritance_is_per_operation_and_pins_survive_new_defaults(self):
        data = models.settings(self.root, self.cfg)
        groups = data["groups"]
        self.assertEqual(set(groups["core"]), {"router", "worker", "verifier", "memory"})
        self.assertEqual(set(groups["special"]), {"planner", "watchdog"})
        for name, spec in groups["core"].items():
            spec["deepseek"] = "group-" + name
        groups["overrides"]["executor"] = dict(groups["core"]["worker"], deepseek="only-execute")
        groups["overrides"]["summary"] = dict(provider="codex", codex="summary-cli", deepseek="")
        first = models.save_settings(self.root, self.cfg, groups=groups, revision=data["revision"])
        with models.model_session(self.root, self.cfg) as session:
            self.assertEqual({k: session.choose(k)["model"] for k in models.ROLES}, {
                "router": "group-router", "tool_planner": "group-router", "summary": "summary-cli",
                "planner": "group-worker", "watchdog": "group-router", "memory": "group-memory",
                "rsi_planner": "group-worker", "experiment_evaluator": "group-verifier",
                "executor": "only-execute", "context_review": "only-execute",
                "step_verifier": "group-verifier", "test_generator": "group-verifier", "verifier": "group-verifier"})
            pinned = session.choose("executor")
            self.assertEqual(session.choose("executor", "codex")["provider"], "codex")
            original = session.codex("task", worker=True)
            self.assertIs(models.worker_client(self.cfg, "context_review", original, worker_chat), original)
            groups["overrides"].clear()
            groups["overrides"]["context_review"] = dict(groups["core"]["worker"], deepseek="compact")
            groups["special"]["watchdog"]["provider"] = "deepseek"
            groups["special"]["watchdog"]["deepseek"] = "monitor"
            models.save_settings(self.root, self.cfg, groups=groups, revision=first["revision"])
            self.assertEqual(session.choose("summary")["model"], "summary-cli")
        with models.model_session(self.root, self.cfg) as session:
            self.assertEqual(session.choose("summary")["model"], "group-router")
            self.assertEqual(session.choose("watchdog")["model"], "monitor")
            self.assertEqual(session.choose("executor")["model"], "group-worker")
            for _ in range(2):
                worker = models.worker_client(self.cfg, "executor", None, worker_chat, pinned)
                reviewer = models.worker_client(self.cfg, "context_review", worker, worker_chat)
                self.assertEqual((worker.model, reviewer.model), ("only-execute", "compact"))

    def test_legacy_roundtrip_partial_defaults_and_backup_on_atomic_conversion(self):
        path = self.root / "model-settings.json"
        legacy = {role: dict(spec, deepseek="v1-" + role, codex="cli-" + role)
                  for role, spec in self.roles.items()}
        legacy["memory"]["provider"] = "codex"
        legacy["summary"]["deepseek"] = ""
        raw = json.dumps(legacy).encode()
        path.write_bytes(raw)
        data = models.settings(self.root, self.cfg)
        self.assertEqual(data["roles"], legacy)
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse((self.root / "model-settings.v1").exists())
        with models.model_session(self.root, self.cfg) as session:
            before = {r: session.choose(r) for r in legacy}
        saved = models.save_settings(self.root, self.cfg, groups=data["groups"], revision=data["revision"])
        self.assertEqual(saved["roles"], legacy)
        backup = self.root / "model-settings.v1" / path.name
        self.assertEqual(backup.read_bytes(), raw)
        self.assertEqual(json.loads(path.read_bytes())["schema_version"], 2)
        with models.model_session(self.root, self.cfg) as session:
            self.assertEqual({r: session.choose(r) for r in legacy}, before)
        with patch.object(Path, "replace", side_effect=OSError("write interrupted")), self.assertRaises(OSError):
            models.save_settings(self.root, self.cfg, groups=data["groups"], revision=saved["revision"])
        self.assertEqual(models.settings(self.root, self.cfg), saved)
        self.assertFalse(list(self.root.glob("*.tmp")))
        path.write_text(json.dumps({"router": legacy["router"], "executor": legacy["executor"]}))
        session = models.ModelSession(self.root, self.cfg)
        self.assertEqual(session.choose("watchdog")["model"], self.cfg.evaluator_model)
        self.assertEqual(session.choose("tool_planner")["model"], self.cfg.evaluator_model)
        self.assertEqual(session.choose("planner")["model"], self.cfg.executor_model)
        self.assertEqual(session.choose("context_review")["model"], "v1-executor")

    def test_version_race_and_cross_process_lock(self):
        from super_agent.infrastructure.process_lock import StateLock
        data = models.settings(self.root, self.cfg)
        lock = StateLock(self.root, "model-settings.lock")
        try:
            with self.assertRaises(models.ModelSettingsConflict):
                models.save_settings(self.root, self.cfg, groups=data["groups"], revision=data["revision"])
        finally:
            lock.close()
        barrier = threading.Barrier(2)
        outcomes = []

        def update(name):
            groups = json.loads(json.dumps(data["groups"]))
            groups["core"]["memory"]["deepseek"] = name
            barrier.wait(timeout=10)
            try:
                models.save_settings(self.root, self.cfg, groups=groups, revision=data["revision"])
                outcomes.append(name)
            except models.ModelSettingsConflict:
                outcomes.append("conflict")

        threads = [threading.Thread(target=update, args=(name,)) for name in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(outcomes), sorted(["conflict", models.ModelSession(
            self.root, self.cfg).choose("memory")["model"]]))

    def test_planner_isolation_and_invalid_inheritance(self):
        cfg = v2_config(planner_model="initial-pro")
        data = models.settings(self.root, cfg)
        spec = self.roles["executor"]
        self.assertTrue(data["independent_planner"])
        for section, role, model in (("core", "worker", "initial-pro"), ("core", "verifier", "other-pro"),
                                     ("overrides", "context_review", "initial-pro"),
                                     ("overrides", "test_generator", "initial-pro"),
                                     ("overrides", "step_verifier", "initial-pro"),
                                     ("overrides", "planner", self.cfg.executor_model)):
            groups = models.mapping.new_groups()
            groups[section][role] = dict(spec, deepseek=model)
            with self.subTest(role), self.assertRaises(UserError):
                models.save_settings(self.root, cfg, groups=groups, revision=data["revision"])
        for section, role, source in (("core", "worker", "inherit"), ("special", "planner", "worker"),
                                      ("overrides", "unknown", "deepseek"), ("overrides", "summary", "inherit")):
            groups = models.mapping.new_groups()
            groups[section][role] = dict(spec, provider=source)
            with self.subTest(role), self.assertRaises(UserError):
                models.save_settings(self.root, cfg, groups=groups, revision=data["revision"])
        groups = data["groups"]
        groups["core"]["worker"]["deepseek"] = "changed"
        models.save_settings(self.root, cfg, groups=groups, revision=data["revision"])
        with models.model_session(self.root, cfg) as session:
            self.assertEqual(session.choose("planner")["model"], "initial-pro")
            self.assertEqual(session.choose("executor")["model"], "changed")
            with self.assertRaises(UserError):
                session.choose("executor", "codex")
            with self.assertRaises(UserError):
                models.worker_client(cfg, "executor", None, worker_chat, dict(provider="deepseek", model="initial-pro"))

    def test_watchdog_can_still_use_rules_when_inherited_gateway_cannot_open(self):
        from super_agent.watchdog.service import Watchdog
        service = Watchdog(Mock(), self.cfg)
        with patch.object(service, "_semantic_gateway", side_effect=UserError("unavailable")):
            self.assertIsNone(service._run_llm_semantic_check({"ticket_id": "t"}, []))

    def test_v2_case_generator_override_is_scoped_to_the_code_request(self):
        from super_agent.runtime.step_verifier import _case_code
        cfg = v2_config(planner_model="initial-pro")
        data = models.settings(self.root, cfg)
        groups = data["groups"]
        groups["overrides"]["test_generator"] = dict(self.roles["executor"], deepseek="generate-only")
        models.save_settings(self.root, cfg, groups=groups, revision=data["revision"])
        step_gateway = Mock()
        response = json.dumps(dict(choices=[dict(message=dict(content='{"code":"assert True"}'))])).encode()
        with models.model_session(self.root, cfg) as session, patch("urllib.request.urlopen", return_value=BytesIO(response)) as post:
            code = _case_code(step_gateway, dict(goal="g", scope="s", delivery="d", version=2), {}, {}, {})
            self.assertEqual(code, "assert True")
            self.assertEqual(json.loads(post.call_args.args[0].data)["model"], "generate-only")
            self.assertEqual(session.entries[0][0], "test_generator")
            self.assertNotEqual(session.choose("step_verifier")["model"], "generate-only")
            step_gateway.complete_text.assert_not_called()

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

    def test_codex_planning_constrains_the_document_without_nested_json(self):
        from super_agent.application import requirements

        cli = CodexClient("", max_tokens=1500, timeout=10)
        document = dict(goal="象棋", current="规则引擎", scope="页面", delivery="index.html",
                        questions=[], requirements=[dict(text="交替行棋", criteria=[
                            dict(method="test", expected="黑方回合", verify="红方行棋")])])

        def launch(args, **opts):
            schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8"))
            self.assertEqual(set(schema["required"]), set(document))
            self.assertFalse(schema["additionalProperties"])
            events = [dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(document))),
                      dict(type="turn.completed", usage=dict(input_tokens=300, output_tokens=100))]
            opts["stdout"].write(b"".join(json.dumps(event).encode() + b"\n" for event in events))
            return Mock(returncode=0, poll=lambda: 0)

        with patch("super_agent.model_management.worker_client", return_value=cli), \
                patch("super_agent.adapters.codex_cli.Popen", side_effect=launch) as call:
            data = requirements.analyze(Config(), {}, allow_project_context=False)
        self.assertEqual(data, document)
        self.assertEqual(requirements.report(data, 1, "event")["criteria"][0]["method"], "test")
        call.assert_called_once()

    def test_invalid_cli_tool_group_recovery_is_atomic_bounded_and_metered(self):
        cli = CodexClient("", max_tokens=400, timeout=10)
        invalid = [dict(name="write_file", arguments="{}"),
                   dict(name="write_file", arguments='{"bad":"private-fragment')]
        for usage, recover, expected in [(True, True, "completed"), (True, False, "blocked"),
                                         (False, False, "blocked")]:
            replies = [result("", invalid, usage), result("done") if recover else result("", invalid)]

            def launch(args, **opts):
                opts["stdout"].write(replies.pop(0))
                return Mock(returncode=0, poll=lambda: 0)

            with self.subTest(usage=usage, recover=recover), patch(
                    "super_agent.adapters.codex_cli.Popen", side_effect=launch) as call:
                dispatch = Mock()
                outcome = run_tool_loop(client=cli, system_prompt="test", user_prompt="run",
                                        tools=[{"function": {"name": "write_file"}}],
                                        execute_tool=dispatch, max_steps=5, deadline=time.monotonic() + 15)
                self.assertEqual(outcome["status"], expected)
                self.assertEqual(call.call_count, 2 if usage else 1)
                self.assertEqual(outcome["completion_tokens"], 80 if usage else 0)
                self.assertNotIn("private-fragment", str(outcome["messages"]))
                dispatch.assert_not_called()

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
