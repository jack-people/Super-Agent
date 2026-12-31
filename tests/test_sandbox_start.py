"""Tests for S2 sandbox start policies (eager / parallel / lazy)."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_direct_model_executor as dm
from test_sandbox_session import FakeSandboxClient

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.context.tools import ALL_CONTEXT_TOOLS
from super_agent.runtime.executors import create_executor
from super_agent.runtime.sandbox_session import SandboxCleanupRegistry, SandboxSession, pending_cleanups
from super_agent.runtime.sandbox_start import (
    SANDBOX_START_EAGER,
    SANDBOX_START_LAZY,
    SANDBOX_START_PARALLEL,
    SandboxPreparePool,
    SandboxStartController,
    normalize_sandbox_start_policy,
    workspace_free_exit_allowed,
)
from super_agent.tools import create_tool_registry, make_context, tool_capabilities
from super_agent.tools.context import SandboxUnavailable
from super_agent.tools.mcp.adapter import RemoteTool


class OrderedSandboxClient(dm.LocalSandboxClient):
    """LocalSandboxClient with event ordering and controllable barriers."""

    def __init__(self):
        super().__init__()
        self._event_lock = threading.Lock()
        self.events: list[tuple[str, dict]] = []
        self.upload_count = 0
        self.upload_gate: threading.Event | None = None
        self.upload_started = threading.Event()
        self.upload_done = threading.Event()
        self.upload_error: BaseException | None = None

    def record(self, name: str, **extra) -> None:
        with self._event_lock:
            self.events.append((name, dict(extra)))

    def names(self) -> list[str]:
        with self._event_lock:
            return [name for name, _ in self.events]

    def create_sandbox(self, **kwargs):
        self.record("create_start")
        sid = super().create_sandbox(**kwargs)
        self.record("create_done", id=sid)
        return sid

    def upload_files(self, sandbox_id, files):
        self.upload_count += 1
        self.record("upload_start", id=sandbox_id)
        self.upload_started.set()
        if self.upload_gate is not None:
            self.upload_gate.wait(5)
        if self.upload_error is not None:
            raise self.upload_error
        super().upload_files(sandbox_id, files)
        self.record("upload_done", id=sandbox_id)
        self.upload_done.set()

    def run_command(self, sandbox_id, argv, cwd, timeout):
        self.record("command", argv=list(argv))
        return super().run_command(sandbox_id, argv, cwd, timeout)

    def download_changes(self, sandbox_id):
        self.record("download", id=sandbox_id)
        return super().download_changes(sandbox_id)

    def delete_sandbox(self, sandbox_id):
        self.record("delete", id=sandbox_id)
        return super().delete_sandbox(sandbox_id)


class EventChatClient(dm.FakeChatClient):
    """FakeChatClient that records when the first model request is issued."""

    def __init__(self, replies, on_request=None, on_second_request=None):
        super().__init__(replies)
        self.on_request = on_request
        self.on_second_request = on_second_request
        self.request_event = threading.Event()
        self.request_count = 0

    def complete(self, messages, tools=None, **kwargs):
        self.request_event.set()
        if self.on_request is not None:
            self.on_request()
        self.request_count += 1
        if self.request_count == 2 and self.on_second_request is not None:
            self.on_second_request()
        return super().complete(messages, tools)


class SandboxStartTests(unittest.TestCase):
    def _config(self, repo: Path, **overrides) -> Config:
        values = dict(
            executor_mode="direct_model",
            workspace_root=str(repo),
            evaluator_provider="openai_compatible",
            evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="deepseek-v4-flash",
            executor_model="deepseek-v4-pro",
            evaluator_api_key_env="SA_TEST_UNUSED_KEY",
            opensandbox_domain="http://127.0.0.1:8080",
            opensandbox_image="python:3.12-slim",
            opensandbox_network_policy="deny_all",
            opensandbox_timeout_seconds=120,
            step_delay=0,
            task_timeout=60,
            mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        )
        values.update(overrides)
        return Config(**values)

    def _run_direct(self, root: Path, cfg: Config, sandbox, chat, *, task=None,
                    cancelled=None, stopping=None):
        repo = root / "repo"
        if not repo.exists():
            dm._init_git_repo(repo)
        executor = create_executor(cfg, client=sandbox)
        executor.chat_client = chat
        payload = {"id": "s2-task", "attempt": 1, "title": "Inspect", "text": "Inspect app.py and report"}
        payload.update(task or {})
        return executor.execute(
            payload, root / "attempt", heartbeat=lambda **_: None,
            cancelled=cancelled or (lambda: False),
            stopping=stopping or threading.Event(),
        )

    @staticmethod
    def _report(result: dict) -> dict:
        meta = result
        raw = result.get("result")
        if isinstance(raw, str):
            try:
                meta = json.loads(raw)
            except ValueError:
                meta = result
        artifact = meta.get("artifact") if isinstance(meta, dict) else None
        if artifact and Path(artifact).exists():
            return json.loads(Path(artifact).read_text(encoding="utf-8"))
        return {}

    def _wait_deleted(self, sandbox: OrderedSandboxClient, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if sandbox.deleted_sandboxes:
                return
            time.sleep(0.02)

    # -- configuration and declarations ---------------------------------
    def test_config_policy_defaults_validation_and_sample_json(self):
        self.assertEqual(Config().direct_model_sandbox_start, "eager")
        root = Path(__file__).resolve().parents[1]
        sample = json.loads((root / "config" / "executors" / "direct-model.json").read_text(encoding="utf-8"))
        self.assertEqual(sample["direct_model_sandbox_start"], "eager")
        # S4 replacement stays off by default in the sample configuration.
        self.assertEqual(sample["direct_model_sandbox_replace_enabled"], False)
        self.assertEqual(sample["direct_model_sandbox_max_replacements"], 1)
        loaded = Config(**sample)
        self.assertEqual(loaded.direct_model_sandbox_start, "eager")
        self.assertEqual(loaded.direct_model_sandbox_replace_enabled, False)
        self.assertEqual(loaded.direct_model_sandbox_max_replacements, 1)
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            dm._init_git_repo(repo)
            for policy in (SANDBOX_START_EAGER, SANDBOX_START_PARALLEL, SANDBOX_START_LAZY):
                self.assertEqual(self._config(repo, direct_model_sandbox_start=policy).direct_model_sandbox_start, policy)
            for bad in ("fast", "", None, 1, True):
                with self.assertRaises(UserError):
                    self._config(repo, direct_model_sandbox_start=bad)
                with self.assertRaises(UserError):
                    normalize_sandbox_start_policy(bad)

    def test_tool_capability_declarations_and_unclassified_tools_wait_conservatively(self):
        registry = create_tool_registry()
        expected = {
            "list_files": (True, False), "read_file": (True, False), "search_text": (True, False),
            "write_file": (True, True), "edit_file": (True, True), "get_diff": (True, False),
            "run_command": (True, True), "apply_patch": (True, True), "run_check": (True, False),
            "find_symbol": (True, False), "list_symbols": (True, False), "repo_map": (True, False),
            "read_artifact": (False, False),
        }
        for name, (requires_sandbox, side_effects) in expected.items():
            caps = tool_capabilities(registry.get_tool(name))
            self.assertTrue(caps.classified, name)
            self.assertEqual((caps.requires_sandbox, caps.has_side_effects), (requires_sandbox, side_effects), name)
        for tool in ALL_CONTEXT_TOOLS:
            caps = tool_capabilities(tool)
            self.assertTrue(caps.classified, tool.name)
            self.assertFalse(caps.requires_sandbox, tool.name)
            expected_side = tool.name in {"memory_save", "memory_pin", "memory_release",
                                          "update_task_state", "step_complete"}
            self.assertEqual(caps.has_side_effects, expected_side, tool.name)
        remote = RemoteTool("ns", {"timeout_seconds": 5}, "query", {
            "description": "remote", "parameters": {"type": "object", "properties": {}},
            "permissions": ["mcp.access"],
        })
        remote_caps = tool_capabilities(remote)
        self.assertTrue(remote_caps.classified)
        self.assertEqual((remote_caps.requires_sandbox, remote_caps.has_side_effects), (False, True))
        for unclassified in (None, object(), SimpleNamespace(name="custom")):
            caps = tool_capabilities(unclassified)
            self.assertFalse(caps.classified)
            self.assertTrue(caps.requires_sandbox)
            self.assertTrue(caps.has_side_effects)
        # Empty sandbox id without a provider is never treated as ready.
        context = make_context(task_id="t", permissions={"workspace.read"}, deadline=1e12,
                               cancelled=lambda: False, heartbeat=lambda **_: None)
        with self.assertRaises(SandboxUnavailable):
            context.require_sandbox()
        provider_context = make_context(
            task_id="t", sandbox_id="", sandbox_client=object(),
            sandbox_provider=lambda: SimpleNamespace(sandbox_id="sb-ready"),
            permissions={"workspace.read"}, deadline=1e12,
            cancelled=lambda: False, heartbeat=lambda **_: None,
        )
        self.assertEqual(provider_context.require_sandbox(), ("sb-ready", provider_context.sandbox_client))
        empty_provider = make_context(
            task_id="t", sandbox_id="", sandbox_client=object(),
            sandbox_provider=lambda: SimpleNamespace(sandbox_id=""),
            permissions={"workspace.read"}, deadline=1e12,
            cancelled=lambda: False, heartbeat=lambda **_: None,
        )
        with self.assertRaises(SandboxUnavailable):
            empty_provider.require_sandbox()

    def test_workspace_free_exit_requires_contract_and_local_checks(self):
        base = {"allow_no_workspace": True}
        self.assertTrue(workspace_free_exit_allowed(
            base, writable=False, policy=SANDBOX_START_LAZY, sandbox_started=False, jit_manager=None))
        for policy in (SANDBOX_START_EAGER, SANDBOX_START_PARALLEL):
            self.assertFalse(workspace_free_exit_allowed(
                base, writable=False, policy=policy, sandbox_started=False, jit_manager=None))
        self.assertFalse(workspace_free_exit_allowed(
            base, writable=False, policy=SANDBOX_START_LAZY, sandbox_started=True, jit_manager=None))
        self.assertFalse(workspace_free_exit_allowed(
            {}, writable=False, policy=SANDBOX_START_LAZY, sandbox_started=False, jit_manager=None))
        self.assertFalse(workspace_free_exit_allowed(
            {"allow_no_workspace": "yes"}, writable=False, policy=SANDBOX_START_LAZY,
            sandbox_started=False, jit_manager=None))
        self.assertFalse(workspace_free_exit_allowed(
            base, writable=True, policy=SANDBOX_START_LAZY, sandbox_started=False, jit_manager=None))
        self.assertFalse(workspace_free_exit_allowed(
            base, writable=False, policy=SANDBOX_START_LAZY, sandbox_started=False,
            jit_manager=object()))

    # -- parallel --------------------------------------------------------
    def test_parallel_sends_model_request_before_upload_and_tools_wait_for_upload(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            sandbox.upload_gate = threading.Event()
            chat = EventChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"})),
                dm._reply_text("app.py returns v1"),
            ], on_request=lambda: sandbox.record("model_request"))
            cfg = self._config(root / "repo", direct_model_sandbox_start="parallel",
                               mandate_permissions=("workspace.read",))
            box: dict = {}

            def run():
                try:
                    box["result"] = self._run_direct(root, cfg, sandbox, chat)
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(chat.request_event.wait(5))
            self.assertTrue(sandbox.upload_started.wait(5))
            self.assertFalse(sandbox.upload_done.is_set())
            names = sandbox.names()
            self.assertIn("model_request", names)
            self.assertNotIn("command", names)
            sandbox.upload_gate.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box, box.get("error"))
            result = box["result"]
            self.assertEqual(result["status"], "ready_for_review", result)
            names = sandbox.names()
            self.assertLess(names.index("model_request"), names.index("upload_done"))
            self.assertLess(names.index("upload_done"), names.index("command"))
            tool_msgs = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
            self.assertIn("1: def run():", tool_msgs[0]["content"])
            report = self._report(result)
            self.assertEqual(report["sandbox_start"], "parallel")
            self.assertFalse(report["sandbox_prepare_failed"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def test_parallel_prepare_failure_blocks_delivery_and_keeps_model_consumption(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            sandbox.upload_gate = threading.Event()
            sandbox.upload_error = RuntimeError("upload boom")
            chat = EventChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"})),
                dm._reply_text("cannot read"),
            ], on_request=lambda: sandbox.record("model_request"))
            cfg = self._config(root / "repo", direct_model_sandbox_start="parallel",
                               mandate_permissions=("workspace.read",))
            box: dict = {}

            def run():
                try:
                    box["result"] = self._run_direct(root, cfg, sandbox, chat)
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(chat.request_event.wait(5))
            self.assertTrue(sandbox.upload_started.wait(5))
            sandbox.upload_gate.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box, box.get("error"))
            result = box["result"]
            self.assertEqual(result["status"], "blocked")
            report = self._report(result)
            self.assertEqual(report["stop_reason"], "sandbox_prepare_failed")
            self.assertTrue(report["sandbox_prepare_failed"])
            self.assertEqual(report["steps"], 2)
            self.assertEqual(report["prompt_tokens"], 200)
            self.assertEqual(report["completion_tokens"], 40)
            self.assertIn("upload boom", report["completion_error"])
            tool_msgs = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
            self.assertIn("SANDBOX_UNAVAILABLE", tool_msgs[0]["content"])
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            self.assertEqual(pending_cleanups(), [])

    def test_parallel_cancel_while_uploading_cleans_sandbox_and_skips_tool(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            sandbox.upload_gate = threading.Event()
            chat = EventChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"})),
                dm._reply_text("done"),
            ], on_request=lambda: sandbox.record("model_request"))
            cancel_flag = threading.Event()
            cfg = self._config(root / "repo", direct_model_sandbox_start="parallel",
                               mandate_permissions=("workspace.read",))
            box: dict = {}

            def run():
                try:
                    box["result"] = self._run_direct(
                        root, cfg, sandbox, chat, cancelled=lambda: cancel_flag.is_set())
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(chat.request_event.wait(5))
            self.assertTrue(sandbox.upload_started.wait(5))
            cancel_flag.set()
            sandbox.upload_gate.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box, box.get("error"))
            self.assertEqual(box["result"]["status"], "cancelled")
            self.assertNotIn("command", sandbox.names())
            self._wait_deleted(sandbox)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            self.assertEqual(pending_cleanups(), [])

    def test_parallel_timeout_while_uploading_skips_tool_and_releases_sandbox(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            sandbox.upload_gate = threading.Event()
            chat = EventChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"})),
                dm._reply_text("done"),
            ], on_request=lambda: sandbox.record("model_request"))
            cfg = self._config(root / "repo", direct_model_sandbox_start="parallel",
                               task_timeout=1, mandate_permissions=("workspace.read",))
            box: dict = {}

            def run():
                try:
                    box["result"] = self._run_direct(root, cfg, sandbox, chat)
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(chat.request_event.wait(5))
            self.assertTrue(sandbox.upload_started.wait(5))
            time.sleep(1.15)
            sandbox.upload_gate.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(box.get("error"), TimeoutError)
            self.assertNotIn("command", sandbox.names())
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            self.assertEqual(pending_cleanups(), [])

    # -- lazy ------------------------------------------------------------
    def test_lazy_compliant_no_workspace_task_exits_with_zero_creations(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            chat = EventChatClient([dm._reply_text("app.py returns v1")],
                                   on_request=lambda: sandbox.record("model_request"))
            cfg = self._config(root / "repo", direct_model_sandbox_start="lazy",
                               mandate_permissions=("workspace.read",))
            result = self._run_direct(root, cfg, sandbox, chat, task={"allow_no_workspace": True})
            self.assertEqual(result["status"], "ready_for_review", result)
            report = self._report(result)
            self.assertEqual(report["sandbox_start"], "lazy")
            self.assertEqual(report["sandbox_id"], "")
            self.assertFalse(report["sandbox_prepare_failed"])
            self.assertEqual(report["changed_files"], [])
            self.assertEqual(sandbox.created_sandboxes, [])
            self.assertEqual(sandbox.upload_count, 0)
            self.assertNotIn("create_start", sandbox.names())
            self.assertIn("model_request", sandbox.names())

    def test_lazy_read_only_without_contract_and_write_tasks_still_create_at_delivery(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            chat = EventChatClient([dm._reply_text("app.py returns v1")],
                                   on_request=lambda: sandbox.record("model_request"))
            cfg = self._config(root / "repo", direct_model_sandbox_start="lazy",
                               mandate_permissions=("workspace.read",))
            result = self._run_direct(root, cfg, sandbox, chat)
            self.assertEqual(result["status"], "ready_for_review", result)
            names = sandbox.names()
            self.assertLess(names.index("model_request"), names.index("create_start"))
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            self.assertEqual(self._report(result)["sandbox_id"], "sb-1")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            chat = dm.FakeChatClient([dm._reply_text("No code change is needed.")])
            cfg = self._config(root / "repo", direct_model_sandbox_start="lazy")
            result = self._run_direct(root, cfg, sandbox, chat, task={"allow_no_workspace": True})
            self.assertEqual(result["status"], "blocked")
            report = self._report(result)
            self.assertEqual(report["completion_error"], "模型已运行，但本轮没有产生可验收的文件变更。")
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def test_lazy_first_turn_multiple_tool_calls_create_sandbox_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            chat = dm.FakeChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"}), ("list_files", {})),
                dm._reply_text("both read"),
            ])
            cfg = self._config(root / "repo", direct_model_sandbox_start="lazy",
                               mandate_permissions=("workspace.read",))
            result = self._run_direct(root, cfg, sandbox, chat)
            self.assertEqual(result["status"], "ready_for_review", result)
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.upload_count, 1)
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            tool_msgs = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
            self.assertEqual(len(tool_msgs), 2)
            self.assertIn("app.py", tool_msgs[1]["content"])

    def test_lazy_rechecks_authorization_after_waiting_for_sandbox(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = OrderedSandboxClient()
            self.addCleanup(sandbox.close)
            sandbox.upload_gate = threading.Event()
            mandate = {"scope": "example/demo", "permissions": ["workspace.read"]}
            chat = EventChatClient([
                dm._reply_tool(("read_file", {"path": "app.py"})),
                dm._reply_text("done"),
            ], on_request=lambda: sandbox.record("model_request"),
                on_second_request=lambda: mandate.__setitem__("permissions", ["workspace.read"]))
            cfg = self._config(root / "repo", direct_model_sandbox_start="lazy",
                               mandate_permissions=("workspace.read",))
            box: dict = {}

            def run():
                try:
                    box["result"] = self._run_direct(root, cfg, sandbox, chat, task={"mandate": mandate})
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(chat.request_event.wait(5))
            self.assertTrue(sandbox.upload_started.wait(5))
            mandate["permissions"] = ["workspace.write"]
            sandbox.upload_gate.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", box, box.get("error"))
            self.assertEqual(box["result"]["status"], "ready_for_review", box.get("result"))
            self.assertNotIn("command", sandbox.names())
            tool_msgs = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
            self.assertIn("PERMISSION_DENIED", tool_msgs[0]["content"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def test_lazy_two_concurrent_requests_create_only_once(self):
        client = FakeSandboxClient()
        client.create_gate = threading.Event()
        registry = SandboxCleanupRegistry()
        session = SandboxSession(
            client, image="python:3.12-slim", timeout_seconds=120, env={},
            network_policy="deny_all", upload_bundle={"app.py": b"v1"},
            owner="lazy-owner", generation=1, registry=registry,
        )
        controller = SandboxStartController(session, policy=SANDBOX_START_LAZY)
        handles: list[str] = []
        errors: list[BaseException] = []

        def waiter():
            try:
                handles.append(controller.ensure_ready().sandbox_id)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=waiter) for _ in range(2)]
        for thread in threads:
            thread.start()
        self.assertTrue(client.create_started.wait(2))
        self.assertEqual(controller.state.value, "preparing")
        client.create_gate.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(handles, ["sb-1", "sb-1"])
        self.assertEqual(len(client.create_calls), 1)
        self.assertEqual(len(client.upload_calls), 1)
        self.assertEqual(controller.error, None)
        controller.close()
        self.assertEqual(client.delete_calls, ["sb-1"])
        self.assertEqual(registry.pending(), [])

    # -- shared pool / recovery -----------------------------------------
    def test_prepare_pool_enforces_concurrency_cap(self):
        pool = SandboxPreparePool(limit=1)
        gate = threading.Event()
        started = [threading.Event() for _ in range(3)]
        done: list[int] = []

        def work(index: int) -> None:
            started[index].set()
            gate.wait(5)
            done.append(index)

        threads = [pool.submit(lambda index=index: work(index)) for index in range(3)]
        self.assertTrue(started[0].wait(2))
        time.sleep(0.1)
        self.assertEqual(pool.active, 1)
        self.assertEqual(pool.peak, 1)
        self.assertEqual(pool.submitted, 3)
        self.assertEqual(done, [])
        gate.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sorted(done), [0, 1, 2])
        self.assertEqual(pool.peak, 1)
        self.assertEqual(pool.active, 0)

    def test_review_retry_runs_each_round_under_parallel_and_lazy(self):
        for policy in (SANDBOX_START_PARALLEL, SANDBOX_START_LAZY):
            with self.subTest(policy=policy), TemporaryDirectory() as tmp, patch(
                "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                side_effect=['{"op":"run","argv":["python","-m","py_compile","added.py"]}',
                             dm._verdict(dm._judgment("failed", "fix syntax", "E1")),
                             '{"op":"run","argv":["python","-m","py_compile","added.py"]}',
                             dm._verdict(dm._judgment(ref="E1"))],
            ), patch("super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError):
                root = Path(tmp)
                fixture = dm.DirectModelExecutorTests()
                cfg = fixture._config(
                    root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                    verifier_model="review-only", verifier_max_revisions=2,
                    verifier_permissions=["workspace.read", "checks.run"],
                    mandate_permissions=["workspace.read", "workspace.write", "checks.run"],
                    direct_model_sandbox_start=policy,
                )
                chat = dm.FakeChatClient([
                    dm._reply_tool(("write_file", {"path": "added.py", "content": "bad syntax!"})),
                    dm._reply_text("Done"),
                    dm._reply_tool(("read_file", {"path": "added.py"})),
                    dm._reply_tool(("write_file", {"path": "added.py", "content": "x = 2\n"})),
                    dm._reply_text("Fixed"),
                ])
                _, sandbox, details, report = fixture._run(root, cfg, chat)
                self.assertEqual(details["task"]["status"], "ready_for_review",
                                 (details["task"].get("error"), (report or {}).get("completion_error")))
                self.assertEqual([r["status"] for r in report["review_history"]], ["rejected", "approved"])
                self.assertEqual(report["sandbox_start"], policy)
                self.assertEqual(len(sandbox.created_sandboxes), 4)
                self.assertEqual(len(sandbox.deleted_sandboxes), 4)

    def test_unbounded_task_works_under_each_policy(self):
        for policy in (SANDBOX_START_EAGER, SANDBOX_START_PARALLEL, SANDBOX_START_LAZY):
            with self.subTest(policy=policy), TemporaryDirectory() as tmp:
                root = Path(tmp)
                sandbox = OrderedSandboxClient()
                self.addCleanup(sandbox.close)
                cfg = self._config(
                    root / "repo", direct_model_sandbox_start=policy, task_timeout=None,
                    opensandbox_timeout_seconds=None, executor_llm_timeout=None, evaluator_timeout=3600,
                    mandate_permissions=("workspace.read",),
                )
                chat = dm.FakeChatClient([
                    dm._reply_tool(("read_file", {"path": "app.py"})),
                    dm._reply_text("v1"),
                ])
                with patch("super_agent.runtime.direct_model_executor.run_tool_loop",
                           wraps=dm.run_tool_loop) as loop:
                    result = self._run_direct(root, cfg, sandbox, chat)
                self.assertEqual(result["status"], "ready_for_review", result)
                self.assertEqual(loop.call_args.kwargs["deadline"], float("inf"))
                report = self._report(result)
                self.assertEqual(report["sandbox_start"], policy)
                self.assertIsNone(sandbox.created_sandboxes[0]["timeout_seconds"])
                self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
                if policy == SANDBOX_START_EAGER:
                    names = sandbox.names()
                    self.assertLess(names.index("upload_done"), names.index("command"))
                elif policy == SANDBOX_START_LAZY:
                    names = sandbox.names()
                    self.assertLess(names.index("create_start"), names.index("command"))


if __name__ == "__main__":
    unittest.main()
