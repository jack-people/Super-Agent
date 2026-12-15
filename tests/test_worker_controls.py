import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.model_worker import OpenAICompatibleChatClient, run_tool_loop
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget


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
