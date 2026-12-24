import json
import sqlite3
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.model_worker import OpenAICompatibleChatClient, run_tool_loop
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget, task_token_usage


def response(tool=True, n=1):
    message = {"content": "ok"}
    if tool:
        message.update(reasoning_content="protocol-marker", tool_calls=[
            {"id": str(n), "function": {"name": "read_file", "arguments": "{}"}}
        ])
    return BytesIO(json.dumps({"choices": [{"message": message}],
                               "usage": {"prompt_tokens": 100, "completion_tokens": 10}}).encode())


def execute(**options):
    return run_tool_loop(client=OpenAICompatibleChatClient(endpoint="https://example.invalid",
                         api_key="", model="test", thinking=True, max_tokens=100),
                         system_prompt="s", user_prompt="u", tools=[{"type": "function"}],
                         max_steps=5, deadline=float("inf"), **options)


class WorkerControls(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.sqlite"

    def test_usage_is_per_task_and_excludes_unconfirmed_reservations(self):
        self.assertEqual(task_token_usage(self.path, ["a"]), {})
        self.assertFalse(self.path.exists())
        first = WorkerBudget(self.path, "a", Config())
        request = first.reserve(800, 300)
        first.settle(request, dict(prompt_tokens=150, completion_tokens=12))
        first.settle(request, dict(prompt_tokens=400, completion_tokens=42))
        retry = WorkerBudget(self.path, "a", Config())
        retry.settle(retry.reserve(300, 100), dict(prompt_tokens=80, completion_tokens=0))
        retry.settle(retry.reserve(100, 200), None)
        WorkerBudget(self.path, "b", Config()).reserve(200, 50)
        usage = task_token_usage(self.path, ["a", "b", "c"])
        self.assertEqual(usage["a"], dict(total_tokens=242, prompt_tokens=230, completion_tokens=12,
                                         unconfirmed_requests=1))
        self.assertIsNone(usage["b"]["total_tokens"])
        self.assertEqual(usage["b"]["unconfirmed_requests"], 1)
        self.assertNotIn("c", usage)
        self.assertGreater(retry.snapshot()["task_tokens"], 242)
        with self.assertRaises(BudgetExceeded):
            WorkerBudget(self.path, "a", Config(executor_task_tokens=500)).reserve(1, 1)

    def test_legacy_charges_keep_total_without_inventing_a_split(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE charges(id INTEGER PRIMARY KEY, task TEXT, day TEXT,"
                       " tokens INTEGER, nano_usd INTEGER, pending INTEGER)")
            db.execute("INSERT INTO charges VALUES (1, 'a', '2026-01-01', 500, 0, 0)")
        self.assertEqual(task_token_usage(self.path, ["a"])["a"]["total_tokens"], 500)
        budget = WorkerBudget(self.path, "a", Config())
        budget.settle(budget.reserve(50, 50), dict(prompt_tokens=10, completion_tokens=4))
        self.assertEqual(task_token_usage(self.path, ["a"])["a"],
                         dict(total_tokens=514, prompt_tokens=None, completion_tokens=None, unconfirmed_requests=0))

    def test_task_quota_compacts_completed_history_without_repeating_writes(self):
        budget = WorkerBudget(self.path, "task", Config(executor_task_tokens=200000))
        store = ContextStore.sqlite(self.path.with_name("context.sqlite"))
        self.addCleanup(store.close)
        settings = ContextSettings(enabled=True, provider_window_tokens=1048576, reserve_tokens=16384,
                                   session_log_enabled=True, shadow_rebuild_enabled=True)
        manager = JITContextManager(store, settings, task_id="task", owner="local")
        manager.start_task(task_id="task", goal="work", constraints=["keep API"], acceptance=[],
                           user_prompt="work", instruction_event_id="init",
                           first_step={"id": "S1", "objective": "work"})
        client = OpenAICompatibleChatClient(endpoint="https://example.invalid", api_key="",
                                            model="test", max_tokens=16384)
        # The first five replies total 100,107 tokens. The sixth request fits
        # the model window, but the ledger has room for only 83,253 body bytes.
        replies = []
        for i in range(5):
            name = "write_file" if i == 4 else "read_file"
            args = {"path": f"file{i}.txt"}
            if i == 4:
                args["content"] = "x" * 16000
            msg = {"content": "", "reasoning_content": "思" * 8500, "tool_calls": [
                {"id": str(i), "function": {"name": name, "arguments": json.dumps(args)}}]}
            replies.append(BytesIO(json.dumps({
                "choices": [{"message": msg}],
                "usage": {"prompt_tokens": 11000, "completion_tokens": 9000 if i < 4 else 9107},
            }).encode()))
        replies.append(response(False))
        executed = []
        with patch("urllib.request.urlopen", side_effect=replies) as send:
            result = run_tool_loop(client=client, system_prompt="rules", user_prompt="work", tools=[],
                                   max_steps=6, deadline=float("inf"), context_manager=manager,
                                   budget=budget, execute_tool=lambda name, args: executed.append(name) or "ok")
        self.assertEqual(result["status"], "completed", result["error"])
        self.assertEqual(executed, ["read_file"] * 4 + ["write_file"])
        self.assertEqual(send.call_count, 6)
        self.assertEqual(budget.snapshot()["task_tokens"], 100217)
        self.assertEqual(budget.snapshot()["unconfirmed_requests"], 0)
        self.assertTrue(all("checkpoint_task_quota" not in row["degradation_actions"]
                            for row in result["context_metrics"][:-1]))
        metrics = result["context_metrics"][-1]
        self.assertEqual(metrics["task_byte_limit"], 83253)
        self.assertGreater(metrics["before_checkpoint_bytes"], 83253)
        self.assertLessEqual(metrics["request_bytes"], 83253)
        self.assertIn("checkpoint_task_quota", metrics["degradation_actions"])
        self.assertEqual(metrics["compression_status"], "below_threshold")
        self.assertEqual(manager.shadow_stats["requests"][-1]["status"], "matched")
        body = send.call_args.args[0].data
        self.assertEqual(metrics["request_bytes"], len(body))
        self.assertIn(b"keep API", body)
        self.assertIn(b"file4.txt", body)
        self.assertIn(b"context_ref", body)
        self.assertNotIn(b"reasoning_content", body)
        self.assertNotIn(b"x" * 1000, body)

    def test_even_a_checkpoint_must_fit_before_dispatch(self):
        budget = WorkerBudget(self.path, "task", Config(executor_task_tokens=5000))
        store = ContextStore.sqlite(self.path.with_name("context.sqlite"))
        self.addCleanup(store.close)
        manager = JITContextManager(store, ContextSettings(enabled=True), task_id="task", owner="local")
        manager.start_task(task_id="task", goal="work", constraints=[], acceptance=[],
                           user_prompt="work", instruction_event_id="init",
                           first_step={"id": "S1", "objective": "work"})
        # Simulate a concurrent pending charge after the first reply.
        def execute_tool(*_):
            budget.reserve(4200, 100)
            return "ok"

        with patch("urllib.request.urlopen", side_effect=[response()]) as send:
            result = execute(execute_tool=execute_tool, context_manager=manager, budget=budget)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(result["error"], "task_tokens")
        self.assertEqual(result["reservation_failure"]["remaining"], 334)
        metrics = result["context_metrics"][-1]
        self.assertGreater(metrics["checkpoint_request_bytes"], metrics["task_byte_limit"])
        self.assertNotIn("checkpoint_task_quota", metrics["degradation_actions"])
        self.assertEqual(budget.snapshot()["unconfirmed_requests"], 1)

    def test_advisory_limit_is_not_an_authorization_or_a_charge(self):
        config = Config(executor_task_tokens=5000)
        budget = WorkerBudget(self.path, "task", config)
        available = budget.task_byte_limit(200)
        self.assertEqual(available, 4544)
        self.assertEqual(budget.snapshot()["task_tokens"], 0)
        WorkerBudget(self.path, "task", config).reserve(100, 200)
        with self.assertRaisesRegex(BudgetExceeded, "task_tokens") as error:
            budget.reserve(available, 200)
        self.assertEqual(error.exception.details["remaining"], 4444)
        self.assertEqual(error.exception.details["required"], 5000)
        self.assertEqual(budget.snapshot()["unconfirmed_requests"], 1)

    def test_independent_thinking_and_history(self):
        for setting in (None, False, True):
            gateway = HttpJsonModelGateway(Config(evaluator_endpoint="https://example.invalid",
                                                 evaluator_thinking=setting))
            for strict in (True, False):
                body = gateway._build_request({"system_prompt": "s", "user_prompt": "u"},
                                              "", strict_json=strict)[2]
                self.assertEqual(body.get("thinking"), None if setting is None else
                                 {"type": "enabled" if setting else "disabled"})
        budget = WorkerBudget(self.path, "task", Config(executor_task_tokens=10000))
        with patch("urllib.request.urlopen", side_effect=[response(), response(n=2), response(False)]) as send:
            result = execute(execute_tool=lambda *args: "1", budget=budget)
        payload = json.loads(send.call_args.args[0].data)
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual([m["reasoning_content"] for m in payload["messages"] if m["role"] == "assistant"],
                         ["protocol-marker"] * 2)
        self.assertNotIn("protocol-marker", json.dumps(result))
        self.assertEqual(budget.snapshot()["task_tokens"], 330)

    def test_retries_share_task_limit_and_missing_usage_keeps_reservation(self):
        cfg = Config(executor_task_tokens=900)
        first = WorkerBudget(self.path, "t", cfg)
        first.settle(first.reserve(300, 100), {})
        second = WorkerBudget(self.path, "t", cfg)
        with patch("urllib.request.urlopen") as send:
            result = execute(execute_tool=lambda *args: "", budget=second)
            send.assert_not_called()
        self.assertEqual(result["error"], "task_tokens")
        self.assertEqual(second.snapshot()["unconfirmed_requests"], 1)

    def test_daily_limit_atomic_across_workers(self):
        cfg = Config(executor_daily_usd=.001, executor_input_usd_per_million=1,
                     executor_output_usd_per_million=1)
        def reserve(i):
            try:
                WorkerBudget(self.path, str(i), cfg).reserve(300, 100)
                return "ok"
            except BudgetExceeded as exc:
                return str(exc)
        with ThreadPoolExecutor(4) as pool:
            self.assertCountEqual(pool.map(reserve, range(4)), ["ok"] + ["daily_usd"] * 3)

    def test_task_cost_and_validation(self):
        budget = WorkerBudget(self.path, "t", Config(executor_task_usd=.001,
                              executor_input_usd_per_million=1, executor_output_usd_per_million=2))
        budget.settle(budget.reserve(100, 100), {"prompt_tokens": 100, "completion_tokens": 200})
        self.assertEqual(budget.snapshot()["task_estimated_usd"], .0005)
        with self.assertRaisesRegex(BudgetExceeded, "task_usd"):
            budget.reserve(100, 100)
        for opts in ({"executor_task_usd": 1}, {"executor_task_tokens": -1},
                     {"executor_daily_usd": float("nan")}, {"executor_thinking": "false"}):
            with self.assertRaises(UserError):
                Config(**opts)

    def test_repeated_or_failed_rounds(self):
        for output, reason in [("same", "repeated_tools"), ('{"error":"failure"}', "stalled_tools")]:
            with patch("urllib.request.urlopen", side_effect=[response(), response(), response()]):
                result = execute(execute_tool=lambda *args: output, repeat_limit=3, stall_limit=2)
            self.assertEqual(result["error"], reason)
            self.assertEqual(result["status"], "blocked")
