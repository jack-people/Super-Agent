"""Tests for the direct_model executor: host-side tool loop + sandboxed tools."""
from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.executors import create_executor
from super_agent.runtime.model_worker import (
    ModelOutputTruncated,
    ModelWorkerError,
    OpenAICompatibleChatClient,
)


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_dir / "app.py").write_text("def run():\n    return 'v1'\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)


class LocalSandboxClient:
    """OpenSandboxClient double backed by a temporary directory.

    Mirrors the SDK contract: files live under a /workspace-like root, commands
    run with that root as cwd, and download_changes returns base64 contents.
    """

    def __init__(self):
        self._tmp = TemporaryDirectory(prefix="sa-dm-sbx-")
        self.root = Path(self._tmp.name)
        self.created_sandboxes: list[dict] = []
        self.deleted_sandboxes: list[str] = []
        self.commands_run: list[dict] = []
        self._counter = 0

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        self._counter += 1
        sid = f"sb-{self._counter}"
        self.created_sandboxes.append({
            "id": sid, "image": image, "timeout_seconds": timeout_seconds,
            "env": dict(env), "network_policy": network_policy,
        })
        return sid

    def upload_files(self, sandbox_id, files):
        for rel, content in files.items():
            if ".." in Path(rel).parts or Path(rel).is_absolute():
                raise RuntimeError(f"unsafe upload path: {rel}")
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    def run_command(self, sandbox_id, argv, cwd, timeout):
        argv = list(argv)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable
        self.commands_run.append({"sandbox_id": sandbox_id, "argv": list(argv), "cwd": cwd, "timeout": timeout})
        try:
            proc = subprocess.run(
                argv, cwd=str(self.root), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout, shell=False,
            )
            return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        except FileNotFoundError as exc:
            return {"exit_code": 127, "stdout": "", "stderr": str(exc)}

    def download_changes(self, sandbox_id):
        files = {}
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(self.root).as_posix()
            if any(part.casefold() == ".git" for part in Path(rel).parts):
                continue
            files[rel] = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"files": files, "deleted": []}

    def delete_sandbox(self, sandbox_id):
        self.deleted_sandboxes.append(sandbox_id)

    def close(self):
        self._tmp.cleanup()


def _reply_tool(*calls, content=""):
    return {
        "content": content,
        "tool_calls": [
            {"id": f"call_{i + 1}", "name": name, "arguments": json.dumps(args, ensure_ascii=False)}
            for i, (name, args) in enumerate(calls)
        ],
        "finish_reason": "tool_calls",
        "prompt_tokens": 100,
        "completion_tokens": 20,
    }


def _reply_text(text):
    return {"content": text, "tool_calls": [], "finish_reason": "stop", "prompt_tokens": 100, "completion_tokens": 20}


class FakeChatClient:
    model = "fake-worker-model"

    def __init__(self, replies):
        self._replies = list(replies)
        self.requests: list[dict] = []

    def complete(self, messages, tools=None):
        self.requests.append({
            "messages": json.loads(json.dumps(messages)),
            "tools": json.loads(json.dumps(tools or [])),
        })
        if not self._replies:
            raise AssertionError("FakeChatClient ran out of scripted replies")
        nxt = self._replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class DirectModelExecutorTests(unittest.TestCase):
    def event(self, **overrides):
        base = {
            "source": "manual",
            "external_id": "dm-1",
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "text": "Update app.py so run() returns v2 and verify it",
            "addressed": True,
        }
        base.update(overrides)
        return base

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
        )
        values.update(overrides)
        return Config(**values)

    def _run(self, root: Path, config: Config, chat_client, event=None, mutate_repo=None):
        repo = root / "repo"
        if not repo.exists():
            _init_git_repo(repo)
        sandbox = LocalSandboxClient()
        app = Application(root / "state", config)
        old_client = getattr(app.workers.executor, "client", None)
        app.workers.executor.client = sandbox
        app.workers.executor.chat_client = chat_client
        if hasattr(old_client, "close"):
            old_client.close()
        try:
            created = app.engine.receive(event or self.event())
            claimed = app.engine.claim(worker_id="w-dm")
            self.assertIsNotNone(claimed)
            app.workers.execute(claimed)
            details = app.store.task(created["task_id"])
            report = None
            result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
            if result.get("artifact") and Path(result["artifact"]).exists():
                report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
            return app, sandbox, details, report
        finally:
            app.close()
            sandbox.close()

    def test_tool_loop_reads_edits_verifies_and_reports(self):
        with TemporaryDirectory(prefix="sa-dm-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("list_files", {}), ("read_file", {"path": "app.py"})),
                _reply_tool(
                    ("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"}),
                    ("run_command", {"argv": ["python3", "-c", "import app; print(app.run())"]}),
                ),
                _reply_text("Changed app.py to return v2. Verified with python3: printed v2."),
            ])
            cfg = self._config(root / "repo")
            old_secret = os.environ.get("AMBIENT_HOST_SECRET")
            os.environ["AMBIENT_HOST_SECRET"] = "MUST_NOT_LEAK"
            try:
                app, sandbox, details, report = self._run(root, cfg, chat)
            finally:
                if old_secret is None:
                    os.environ.pop("AMBIENT_HOST_SECRET", None)
                else:
                    os.environ["AMBIENT_HOST_SECRET"] = old_secret

            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertIsNotNone(report)
            self.assertEqual(report["mode"], "direct_model")
            self.assertEqual(report["return_code"], 0)
            self.assertEqual(report["steps"], 3)
            self.assertEqual(report["tool_calls"], 4)
            self.assertEqual(report["model"], "fake-worker-model")
            self.assertIsNone(report["completion_error"])
            self.assertTrue(any("app.py" in item for item in report["changed_files"]))
            self.assertIn("v2", report["final_summary"])
            self.assertEqual(report["prompt_tokens"], 300)
            self.assertEqual(report["completion_tokens"], 60)

            # Sandbox lifecycle: strict env isolation, deny_all, teardown, and changes applied to the worktree
            self.assertEqual(len(sandbox.created_sandboxes), 1)
            self.assertEqual(sandbox.created_sandboxes[0]["env"], {})
            self.assertEqual(sandbox.created_sandboxes[0]["network_policy"], "deny_all")
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            wt = Path(report["worktree"])
            self.assertIn("return 'v2'", (wt / "app.py").read_text(encoding="utf-8"))
            self.assertIn("return 'v1'", (root / "repo" / "app.py").read_text(encoding="utf-8"))

            # The first model call advertises the writable toolset and carries the worker prompt
            first = chat.requests[0]
            tool_names = [t["function"]["name"] for t in first["tools"]]
            self.assertEqual(tool_names, ["list_files", "read_file", "write_file", "run_command"])
            self.assertIn("Update app.py so run() returns v2", first["messages"][1]["content"])
            self.assertIn("write_file", first["messages"][0]["content"])
            self.assertIn("run_command", first["messages"][0]["content"])
            # The verification command really ran inside the sandbox and its output was fed back to the model
            second_req = chat.requests[1]
            tool_msgs = [m for m in second_req["messages"] if m["role"] == "tool"]
            self.assertEqual(len(tool_msgs), 2)
            self.assertIn("1: def run():", tool_msgs[1]["content"])
            third_req = chat.requests[2]
            run_result = [m for m in third_req["messages"] if m["role"] == "tool"][-1]["content"]
            self.assertEqual(json.loads(run_result)["exit_code"], 0)
            self.assertIn("v2", json.loads(run_result)["stdout"])
            # Transcript log written for audit
            self.assertIn("[step 1] list_files", report["stdout"])

    def test_read_only_mandate_offers_only_read_tools_and_rejects_writes(self):
        with TemporaryDirectory(prefix="sa-dm-ro-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("list_files", {}), ("read_file", {"path": "app.py"})),
                _reply_tool(("write_file", {"path": "app.py", "content": "hacked"})),
                _reply_text("Diagnosis: app.py line 2 returns v1. Recommend changing it to v2."),
            ])
            cfg = self._config(root / "repo", mandate_permissions=("workspace.read",))
            app, sandbox, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertEqual(report["changed_files"], [])
            self.assertIn("Diagnosis", report["final_summary"])
            tool_names = [t["function"]["name"] for t in chat.requests[0]["tools"]]
            self.assertEqual(tool_names, ["list_files", "read_file"])
            self.assertIn("READ-ONLY", chat.requests[0]["messages"][0]["content"])
            last_tools = [m for m in chat.requests[-1]["messages"] if m["role"] == "tool"]
            self.assertIn("PermissionError", last_tools[-1]["content"])
            self.assertIn("return 'v1'", (root / "repo" / "app.py").read_text(encoding="utf-8"))

    def test_write_task_with_zero_changes_is_blocked(self):
        with TemporaryDirectory(prefix="sa-dm-zero-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([_reply_text("No code change is needed.")])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["completion_error"], "模型已运行，但本轮没有产生可验收的文件变更。")
            result = json.loads(details["task"]["result"])
            self.assertEqual(result.get("block_reason"), "no_file_changes")

    def test_budget_stop_preserves_partial_changes(self):
        from unittest.mock import patch
        from io import BytesIO
        with TemporaryDirectory(prefix="sa-budget-") as tmp:
            root = Path(tmp)
            cfg = self._config(root / "repo", executor_task_tokens=50000, executor_thinking=True)
            chat = OpenAICompatibleChatClient(endpoint="https://example.invalid", model="test",
                                              api_key="", thinking=True)
            answer = {"choices": [{"message": {"tool_calls": [{
                "id": "w", "function": {"name": "write_file",
                "arguments": json.dumps({"path": "app.py", "content": "x = 42"})}}]}}],
                "usage": {"prompt_tokens": 49000, "completion_tokens": 20}}
            with patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(answer).encode())) as send:
                _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["stop_reason"], "task_tokens")
            self.assertIn("M app.py", report["changed_files"])
            self.assertEqual((Path(report["worktree"]) / "app.py").read_text(), "x = 42")
            self.assertEqual(report["budget"]["task_tokens"], 49020)

    def test_max_steps_exhausted_is_blocked(self):
        with TemporaryDirectory(prefix="sa-dm-steps-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("read_file", {"path": "app.py"})),
                _reply_tool(("list_files", {})),
            ])
            app, sandbox, details, report = self._run(root, self._config(root / "repo", executor_max_steps=2), chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["steps"], 2)
            self.assertIn("最大步数上限（2 步）", report["completion_error"])
            result = json.loads(details["task"]["result"])
            self.assertEqual(result.get("block_reason"), "max_steps_exceeded")

    def test_model_endpoint_failure_marks_task_failed(self):
        with TemporaryDirectory(prefix="sa-dm-fail-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([ModelWorkerError("worker model HTTP 401: invalid api key")])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "failed")
            self.assertEqual(report["return_code"], 1)
            self.assertIn("HTTP 401", report["stderr"])
            self.assertIn("HTTP 401", report["notice"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def test_write_file_rejects_escaping_and_git_paths(self):
        with TemporaryDirectory(prefix="sa-dm-path-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(
                    ("write_file", {"path": "../escape.txt", "content": "pwned"}),
                    ("write_file", {"path": ".git/config", "content": "pwned"}),
                    ("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"}),
                ),
                _reply_text("Updated app.py."),
            ])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertFalse((root / "escape.txt").exists())
            self.assertFalse((root / "repo" / ".git" / "config").read_text(encoding="utf-8").startswith("pwned"))
            msgs = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
            self.assertIn("error", msgs[0]["content"])
            self.assertIn("error", msgs[1]["content"])
            self.assertIn("written", msgs[2]["content"])
            self.assertNotIn("../escape.txt", report["rejected_paths"])

    def test_config_validation_and_factory(self):
        with TemporaryDirectory(prefix="sa-dm-cfg-") as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            base = dict(
                executor_mode="direct_model", workspace_root=str(repo),
                evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="m", opensandbox_domain="http://127.0.0.1:8080",
            )
            with self.assertRaises(UserError):
                Config(**{**base, "workspace_root": ""})
            with self.assertRaises(UserError):
                Config(**{**base, "evaluator_provider": "anthropic"})
            with self.assertRaises(UserError):
                Config(**{**base, "evaluator_endpoint": ""})
            with self.assertRaises(UserError):
                Config(**{**base, "evaluator_model": ""})
            with self.assertRaises(UserError):
                Config(**{**base, "executor_max_steps": 0})
            with self.assertRaises(UserError):
                Config(**{**base, "executor_max_tokens": 64})
            with self.assertRaises(UserError):
                Config(**{**base, "executor_llm_timeout": 1.0})
            cfg = Config(**base)
            sandbox = LocalSandboxClient()
            try:
                executor = create_executor(cfg, client=sandbox)
            finally:
                sandbox.close()
            self.assertEqual(executor.name, "direct_model")
            self.assertEqual(executor.chat_client.model, "m")
            self.assertEqual(executor.chat_client.resolve_url(), "http://127.0.0.1:9/v1/chat/completions")


class ChatClientProtocolTests(unittest.TestCase):
    def test_request_shape_tool_call_parsing_and_truncation(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured["path"] = self.path
                captured["auth"] = self.headers.get("Authorization")
                captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                mode = captured["body"].get("model")
                if mode == "truncated":
                    payload = {"choices": [{"message": {"role": "assistant", "content": "partial"}, "finish_reason": "length"}]}
                else:
                    payload = {
                        "choices": [{
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{
                                    "id": "call_abc",
                                    "type": "function",
                                    "function": {"name": "read_file", "arguments": "{\"path\": \"app.py\"}"},
                                }],
                            },
                            "finish_reason": "tool_calls",
                        }],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 7},
                    }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = OpenAICompatibleChatClient(
                endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1",
                api_key="sk-test",
                model="deepseek-v4-pro",
                max_tokens=2048,
                timeout=10,
            )
            tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
            reply = client.complete([{"role": "user", "content": "hi"}], tools)
            self.assertEqual(captured["path"], "/v1/chat/completions")
            self.assertEqual(captured["auth"], "Bearer sk-test")
            self.assertEqual(captured["body"]["model"], "deepseek-v4-pro")
            self.assertEqual(captured["body"]["max_tokens"], 2048)
            self.assertEqual(captured["body"]["tool_choice"], "auto")
            self.assertEqual(captured["body"]["tools"], tools)
            self.assertEqual(reply["tool_calls"][0]["name"], "read_file")
            self.assertEqual(json.loads(reply["tool_calls"][0]["arguments"]), {"path": "app.py"})
            self.assertEqual(reply["prompt_tokens"], 12)

            truncated = OpenAICompatibleChatClient(
                endpoint=f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions",
                api_key="", model="truncated", timeout=10,
            )
            with self.assertRaises(ModelOutputTruncated):
                truncated.complete([{"role": "user", "content": "hi"}])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
