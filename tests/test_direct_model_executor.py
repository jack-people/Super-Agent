"""Tests for the direct_model executor: host-side tool loop + sandboxed tools."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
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
from unittest.mock import patch

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.executors import create_executor
from super_agent.runtime.model_worker import (
    ModelOutputTruncated,
    ModelWorkerError,
    OpenAICompatibleChatClient,
    run_tool_loop,
)
from tests.p1_test_paths import git_temporary_directory


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "core.autocrlf", "false"], check=True, capture_output=True)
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
        self.base = Path(self._tmp.name)
        self._roots: dict[str, Path] = {}
        self._lock = threading.Lock()
        self.created_sandboxes: list[dict] = []
        self.deleted_sandboxes: list[str] = []
        self.commands_run: list[dict] = []
        self._counter = 0

    def _root(self, sandbox_id: str) -> Path:
        root = self._roots.get(sandbox_id)
        if root is None:
            raise RuntimeError(f"unknown sandbox: {sandbox_id}")
        return root

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        with self._lock:
            self._counter += 1
            sid = f"sb-{self._counter}"
            root = self.base / sid
            root.mkdir(parents=True, exist_ok=True)
            self._roots[sid] = root
            self.created_sandboxes.append({
                "id": sid, "image": image, "timeout_seconds": timeout_seconds,
                "env": dict(env), "network_policy": network_policy,
            })
        return sid

    def upload_files(self, sandbox_id, files):
        root = self._root(sandbox_id)
        for rel, content in files.items():
            if ".." in Path(rel).parts or Path(rel).is_absolute():
                raise RuntimeError(f"unsafe upload path: {rel}")
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    def run_command(self, sandbox_id, argv, cwd, timeout):
        root = self._root(sandbox_id)
        argv = list(argv)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable
        with self._lock:
            self.commands_run.append({"sandbox_id": sandbox_id, "argv": list(argv), "cwd": cwd, "timeout": timeout})
        try:
            proc = subprocess.run(
                argv, cwd=str(root), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout, shell=False,
            )
            return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        except subprocess.TimeoutExpired:
            raise
        except FileNotFoundError as exc:
            return {"exit_code": 127, "stdout": "", "stderr": str(exc)}

    def download_changes(self, sandbox_id):
        root = self._root(sandbox_id)
        files = {}
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(root).as_posix()
            if any(part.casefold() == ".git" for part in Path(rel).parts):
                continue
            files[rel] = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"files": files, "deleted": []}

    def delete_sandbox(self, sandbox_id):
        with self._lock:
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


class ThreadRoutingChatClient:
    """Routes scripted replies by a marker found in the task prompt (concurrent workers)."""

    model = "fake-worker-model"

    def __init__(self, scripts):
        self.scripts = {key: list(value) for key, value in scripts.items()}
        self.requests: list[dict] = []
        self._lock = threading.Lock()

    def complete(self, messages, tools=None, *, budget=None):
        text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        key = next((k for k in self.scripts if k in text), None)
        if key is None:
            raise AssertionError("no scripted reply matches prompt")
        reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
        with self._lock:
            self.requests.append({
                "key": key,
                "messages": json.loads(json.dumps(messages)),
                "tools": json.loads(json.dumps(tools or [])),
            })
            if not self.scripts[key]:
                raise AssertionError(f"ThreadRoutingChatClient ran out of replies for {key}")
            nxt = self.scripts[key].pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if budget:
            budget.settle(reservation, {
                "prompt_tokens": nxt.get("prompt_tokens", 0),
                "completion_tokens": nxt.get("completion_tokens", 0),
            })
        return nxt


class StepFlowChatClient:
    """Scripted worker that first submits invalid step refs, then corrects them."""

    model = "fake-worker-model"

    def __init__(self):
        self.requests: list[dict] = []
        self.turn = 0
        self.verification_notices: list[str] = []

    def _reply(self, *calls):
        reply = _reply_tool(*calls)
        for index, call in enumerate(reply["tool_calls"], 1):
            call["id"] = f"call_{self.turn}_{index}"
        return reply

    def complete(self, messages, tools=None):
        self.requests.append({
            "messages": json.loads(json.dumps(messages)),
            "tools": json.loads(json.dumps(tools or [])),
        })
        self.turn += 1
        state = {}
        for message in messages:
            content = str(message.get("content") or "")
            if message.get("role") == "system" and content.startswith("WORKING STATE"):
                state = json.loads(content.split("\n", 1)[1])
                break
        revision = int(state.get("revision") or 1)
        step_id = str((state.get("current_step") or {}).get("id") or "S1")
        if self.turn == 1:
            return self._reply(("write_file", {
                "path": "app.py", "content": "def run():\n    return 'v2'\n",
            }))
        if self.turn == 2:
            return self._reply(("run_check", {"profile": "python_compile"}))
        if self.turn == 3:
            return self._reply(("step_complete", {
                "step": step_id, "revision": revision,
                "artifact_refs": ["tool_output-deadbeef"],
                "pending_checks": ["独立验收器运行测试"],
            }))
        if self.turn == 4:
            self.verification_notices = [
                str(message.get("content") or "") for message in messages
                if message.get("role") == "system"
                and str(message.get("content") or "").startswith("VERIFICATION_RESULT")
            ]
            return self._reply(("step_complete", {
                "step": step_id, "revision": revision,
                "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
            }))
        return _reply_text("Updated app.py so run() returns 'v2'.")


def _commit_file(repo_dir: Path, name: str, content: str) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    target = repo_dir / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    subprocess.run([git, "-C", str(repo_dir), "add", name], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", f"add {name}"], check=True, capture_output=True)


def _draft(count=1, method="inspect"):
    return dict(goal="Update app.py", current="v1", scope="app.py", delivery="v2", questions=[],
                requirements=[dict(text="update", criteria=[
                    dict(expected=f"goal {i}", method=method, verify=f"check {i}") for i in range(count)])])


def _judgment(status="passed", fix="", ref="diff", number=1):
    return {"id": f"AC{number:02}", "status": status, "actual": "observed",
            "evidence": [ref] if ref else [], "fix": fix}


def _run_test(source):
    return json.dumps(dict(op="run", python=source + "\nunittest.main(verbosity=2)"))


def _step_check():
    return _verdict(dict(_judgment(ref="file:app.py"), id="check:python_compile"))


def _verdict(*items):
    decision = "revise" if any(row["status"] == "failed" for row in items) else (
        "pass" if all(row["status"] == "passed" for row in items) else "blocked")
    return json.dumps(dict(op="finish", items=list(items), reason="测试结论", decision=decision))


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
            mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        )
        values.update(overrides)
        return Config(**values)

    def _run(self, root: Path, config: Config, chat_client, event=None, mutate_repo=None, draft=None):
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
            if config.executor_review_enabled:
                request = dict(event or self.event(), thread_key="test:approved")
                with patch("super_agent.application.requirements.analyze", return_value=draft or _draft()):
                    proposal = app.engine.receive(request)
                self.assertIsNone(app.engine.claim(worker_id="not-yet"))
                approval = proposal["clarification_prompt"].split("「")[-1].split("」")[0]
                created = app.engine.receive(dict(request, external_id="approve", text=approval))
                self.assertEqual(created["decision"], "accepted", created)
            else:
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

    def test_requirement_payment_pause_and_recovery_still_needs_approval(self):
        from io import BytesIO
        from urllib.error import HTTPError

        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cfg = self._config(repo, evaluator_mode="model_gateway", executor_review_enabled=True,
                               model_cooldown_seconds=60)
            app = Application(root / "state", cfg, channels=[])
            request = self.event(thread_key="manual:analysis")
            marker = "private-error-detail"
            rejected = HTTPError("https://example.invalid/" + marker, 402, marker, {}, BytesIO(marker.encode()))
            reply = {"choices": [{"message": {"content": json.dumps(_draft())}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            try:
                app.traffic.clock = lambda: 0
                with patch("urllib.request.urlopen", side_effect=[rejected, BytesIO(json.dumps(reply).encode())]) as send:
                    first = app.engine.receive(request)
                    self.assertTrue(first["analysis_failed"])
                    self.assertEqual(first["decision"], "clarify")
                    self.assertIn("HTTP 402", first["clarification_prompt"])
                    self.assertIn("账户余额", first["clarification_prompt"])
                    self.assertNotIn(marker, str(first))
                    self.assertTrue(app.engine.receive(request)["analysis_failed"])
                    self.assertTrue(app.store.threads(sidebar=True)[0]["analysis_failed"])

                    app.traffic.clock = lambda: 32
                    retry = dict(request, kind="comment", external_id="retry")
                    receipt = app.inbox.accept(retry)
                    self.assertTrue(app.inbox.run_once())
                    blocked = app.inbox.get(receipt["receipt_id"])
                    self.assertTrue(blocked["analysis_failed"])
                    self.assertIn("未发出", blocked["clarification_prompt"])
                    self.assertIn("28 秒", blocked["clarification_prompt"])
                    self.assertIn("HTTP 402", blocked["clarification_prompt"])
                    self.assertNotIn(marker, str(blocked))
                    from super_agent.application.log_center import read
                    logs = read(app, {"category": ["model"], "problems": ["1"]}, sign=None)
                    self.assertNotIn(marker, str(logs))
                    self.assertNotIn(request["text"], str(logs))
                    pause, denied = logs["items"]
                    self.assertEqual(denied["code"], "HTTP 402")
                    self.assertIn("余额", denied["advice"])
                    self.assertEqual((pause["attempt"], pause["status"]), (0, "blocked"))
                    self.assertIn("28 秒", pause["reason"])
                    self.assertIn("此前收到 HTTP 402", pause["reason"])
                    self.assertNotIn("code", pause)
                    event_id = app.store.thread(first["thread_id"])["events"][-1]["id"]
                    related = read(app, {"event_id": [event_id]}, sign=None)["items"]
                    self.assertEqual([i for i in related if i["category"] == "model"], [pause])
                    self.assertTrue(any(i["category"] == "route" and i["problem"] for i in related))
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(app.store.tasks(), [])

                    app.traffic.clock = lambda: 61
                    draft = app.engine.receive(dict(retry, external_id="recovered"))
                    self.assertEqual(send.call_count, 2)
                    self.assertIn("确认需求 V1-", draft["clarification_prompt"])
                    self.assertNotIn("analysis_failed", draft)
                    self.assertFalse(app.store.threads(sidebar=True)[0]["analysis_failed"])
                    events = app.store.thread(first["thread_id"])["events"]
                    self.assertEqual([bool(e.get("analysis_failed")) for e in events], [True, True, False])
                    self.assertEqual(app.store.tasks(), [])
                    self.assertTrue(app.traffic.model_allowed("planner"))
            finally:
                app.close()

    def test_requirement_errors_do_not_infer_status_from_arbitrary_text(self):
        from urllib.error import HTTPError
        from super_agent.application import requirements
        from super_agent.infrastructure.capture import SendDeferred

        cfg = self._config(Path("."), evaluator_mode="model_gateway", executor_review_enabled=True,
                           planner_model="deepseek-v4-pro", executor_model="deepseek-v4-flash",
                           context_management_enabled=True)
        for exc, expected in [(HTTPError("unused", 401, "hidden", {}, None), "HTTP 401"),
                              (SendDeferred(503, 7), "7 秒"), (TimeoutError("hidden"), "连接模型服务失败"),
                              (ValueError("hidden HTTP 402"), "未生成有效执行书")]:
            with self.subTest(expected=expected), patch("urllib.request.urlopen", side_effect=exc):
                result = requirements.route(cfg, self.event(), None, "e1", "work", allow_project_context=False)
                self.assertEqual(result.requirements["status"], "invalid")
                self.assertIn(expected, result.clarification_prompt)
                self.assertIn("未授权执行", result.clarification_prompt)
                self.assertNotIn("402", result.clarification_prompt)
                self.assertNotIn("hidden", str(result))

    def test_requirement_revision_survives_restart_and_cannot_enter_subscription(self):
        with git_temporary_directory() as tmp, patch("super_agent.application.requirements.analyze") as analyze:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cfg = self._config(repo, evaluator_mode="model_gateway", executor_review_enabled=True)
            analyze.side_effect = [dict(_draft(), questions=["which version?"]), _draft(), _draft(), _draft()]
            app = Application(root / "state", cfg)
            def send(n, text, **kw):
                return app.engine.receive(self.event(external_id=str(n), thread_key="test:report",
                                                     text=text, **kw))
            try:
                first = send(1, "Update app.py")
                self.assertIn("which version?", first["clarification_prompt"])
                self.assertIsNone(send(2, "确认需求 V1-1234567890")["task_id"])
                v2 = send(3, "v2")["clarification_prompt"].split("「")[-1].split("」")[0]
                v3 = send(4, "also update docs")["clarification_prompt"].split("「")[-1].split("」")[0]
                self.assertNotEqual(v2, v3)
                self.assertIsNone(send(5, v2)["task_id"])
                self.assertIsNone(send(6, v3, addressed=False)["task_id"])
                self.assertIsNone(app.engine.claim(worker_id="no-approval"))
            finally:
                app.close()
            app = Application(root / "state", cfg)
            try:
                accepted = send(7, v3)
                self.assertTrue(send(7, v3)["duplicate"])
                task = app.engine.claim(worker_id="approved")
                self.assertEqual(task["id"], accepted["task_id"])
                self.assertEqual(task["requirements"]["plan"]["number"], 3)
                self.assertEqual(send(8, "补充要求，加上新接口")["decision"], "clarify")
                self.assertEqual(analyze.call_count, 4)
            finally:
                app.close()

    def test_worker_window_is_discovered_once_for_multiple_tool_turns(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.runtime.context.model_window._read_models",
            return_value={"data": [{"id": "active", "context_window": 128000}]}
        ) as probe:
            root = Path(tmp)
            config = self._config(root / "repo", context_management_enabled=True)
            chat = OpenAICompatibleChatClient(endpoint="https://worker.example/v1", model="active",
                                              api_key="", max_tokens=16384)
            replies = [_reply_tool(("read_file", {"path": "app.py"})),
                       _reply_tool(("write_file", {"path": "notes.md", "content": "ok"})),
                       _reply_text("done")]
            replies[1]["tool_calls"][0]["id"] = "call_2"
            with patch.object(chat, "complete", side_effect=replies):
                _, _, _, report = self._run(root, config, chat)
            probe.assert_called_once_with("https://worker.example/v1/models", "", 3.0)
            metrics = report["context_metrics"]
            self.assertEqual(len(metrics), 3)
            for item in metrics:
                self.assertFalse(item.get("blocked"), item)
                self.assertEqual(item["context_window_source"], "provider_metadata")
                self.assertEqual(item["context_window_tokens"], 128000)
                self.assertEqual(item["target_tokens"], 111360)
                self.assertEqual(item["pressure_threshold"], 89088)

    def test_codex_execution_follows_approval_and_keeps_sandbox_and_independent_review(self):
        from io import BytesIO
        from unittest.mock import Mock
        from super_agent import model_management
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cfg = self._config(repo, evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, verifier_model="deepseek-verify")
            state = root / "state"
            app = Application(state, cfg)
            old = app.workers.executor.client
            sandbox = app.workers.executor.client = LocalSandboxClient()
            if hasattr(old, "close"):
                old.close()
            cli_calls, api_calls = [], []

            def codex(args, **opts):
                cli_calls.append(opts["stdin"].read().decode())
                calls = [] if len(cli_calls) > 1 else [
                    dict(name="write_file", arguments=json.dumps(dict(path="notes.md", content="v1")))]
                msg = dict(content="" if calls else "submit", tool_calls=calls)
                events = [dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(msg))),
                          dict(type="turn.completed", usage=dict(input_tokens=100, output_tokens=8))]
                opts["stdout"].write(b"".join(json.dumps(evt).encode() + b"\n" for evt in events))
                self.assertEqual(args[args.index("--model") + 1], "test-codex")
                return Mock(returncode=0, poll=lambda: 0)

            def http(request, **opts):
                api_calls.append(json.loads(request.data)["model"])
                text = json.dumps(_draft()) if len(api_calls) == 1 else _verdict(_judgment(ref="file:notes.md"))
                return BytesIO(json.dumps(dict(choices=[dict(message=dict(content=text))],
                                               usage=dict(prompt_tokens=40, completion_tokens=6))).encode())

            try:
                with patch("super_agent.adapters.codex_cli.executable", return_value="codex"), \
                        patch("super_agent.adapters.codex_cli.Popen", side_effect=codex), \
                        patch("urllib.request.urlopen", side_effect=http):
                    roles = model_management.settings(state, cfg)["roles"]
                    roles["executor"] = dict(roles["executor"], codex="test-codex")
                    roles["planner"] = dict(roles["planner"], deepseek="deepseek-plan")
                    model_management.save_settings(state, cfg, roles)
                    request = self.event(thread_key="model-selection")
                    draft = app.engine.receive(dict(request, executor_provider="codex"))
                    self.assertEqual(draft["decision"], "clarify")
                    self.assertIsNone(app.engine.claim(worker_id="early"))
                    self.assertFalse(cli_calls)
                    approval = draft["clarification_prompt"].split("「")[-1].split("」")[0]
                    created = app.engine.receive(dict(request, external_id="approve", text=approval))
                    self.assertEqual(created["decision"], "accepted", created)
                    roles["executor"]["codex"] = "future-default"
                    model_management.save_settings(state, cfg, roles)
                    claimed = app.engine.claim(worker_id="codex-worker")
                    self.assertEqual(claimed["execution_model"], dict(provider="codex", model="test-codex"))
                    app.workers.execute(claimed)
                    task = app.with_token_usage([app.store.task(created["task_id"])["task"]])[0]
                    self.assertEqual(task["status"], "ready_for_review", task["error"])
                    self.assertEqual(task["execution_model"], claimed["execution_model"])
                    self.assertEqual(len(cli_calls), 2)
                    self.assertIn("write_file", cli_calls[1])
                    self.assertEqual(api_calls, ["deepseek-plan", "deepseek-verify"])
                    self.assertEqual(task["token_usage"]["total_tokens"], 308)
                    self.assertEqual({r["role"] for r in task["token_usage"]["breakdown"]},
                                     {"planner", "executor", "verifier"})
                    self.assertFalse((repo / "notes.md").exists())
                    self.assertEqual((Path(json.loads(task["result"])["worktree"]) / "notes.md").read_text(), "v1")
            finally:
                app.close()
                sandbox.close()

    def test_worktree_failure_leaves_no_context_owner_and_retry_can_run(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            return_value=_verdict(_judgment(ref="file:notes.md")),
        ):
            root = Path(tmp)
            _init_git_repo(root / "repo")
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, context_takeover_enabled=False, max_attempts=2)
            app = Application(root / "state", cfg)
            sandbox = LocalSandboxClient()
            executor = app.workers.executor
            try:
                if getattr(executor, "client", None):
                    executor.client.close()
                executor.client = sandbox
                executor.chat_client = FakeChatClient([
                    _reply_tool(("write_file", {"path": "notes.md", "content": "v2"})), _reply_text("submit"),
                ])
                event = self.event(thread_key="test:retry")
                with patch("super_agent.application.requirements.analyze", return_value=_draft()):
                    draft = app.engine.receive(event)
                reply = draft["clarification_prompt"].split("「")[-1].split("」")[0]
                task_id = app.engine.receive(dict(event, external_id="approve", text=reply))["task_id"]
                with patch.object(executor, "_prepare_worktree", side_effect=UserError("worktree unavailable")):
                    with self.assertRaisesRegex(UserError, "worktree unavailable"):
                        app.workers.execute(app.engine.claim(worker_id="first"))
                app.engine.finish_managed(task_id, "failed", error="worktree unavailable")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "failed")
                self.assertIsNone(executor.context_store.get_state(task_id))
                self.assertFalse(executor.chat_client.requests)
                app.engine.retry(task_id)
                retried = app.engine.claim(worker_id="second")
                self.assertEqual(retried["attempt"], 2)
                app.workers.execute(retried)
                task = app.store.task(task_id)["task"]
                self.assertEqual(task["status"], "ready_for_review", task.get("error"))
            finally:
                app.close()
                sandbox.close()

    def test_approved_workflow_in_every_context_and_revision(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_verdict(_judgment("failed", "fix wording", "file:notes.md")), _verdict(_judgment(ref="file:notes.md"))]
        ) as gateway:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, verifier_max_revisions=2)
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "notes.md", "content": "v1"})), _reply_text("submit"),
                _reply_tool(("write_file", {"path": "notes.md", "content": "v2"})), _reply_text("fixed"),
            ])
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review",
                             (details["task"].get("error"), (report or {}).get("completion_error")))
            states = [json.loads(r["messages"][1]["content"].split("\n", 1)[1]) for r in chat.requests]
            plan = report["acceptance_plan"]
            for state in states:
                self.assertEqual(state["workflow"]["version"], plan["version"])
                self.assertTrue(state["workflow"]["approved"])
                self.assertIn("AC01", state["acceptance"][0])
            self.assertEqual(states[0]["workflow"]["phase"], "executing")
            self.assertEqual(states[2]["workflow"]["phase"], "revising")
            self.assertIn("fix wording", states[2]["workflow"]["issues"][0])
            self.assertFalse(states[2]["finished"])
            self.assertTrue(chat.requests[2]["tools"])
            self.assertEqual(states[2]["current_step"]["id"], "repair-1")
            self.assertEqual(json.loads(gateway.call_args.args[1])["context"]["workflow"]["phase"], "verifying")
            final = report["context"]["state"]["workflow"]
            self.assertEqual(final["criteria"], {"AC01": "passed"})
            self.assertEqual(final["phase"], "ready_for_review")
            self.assertEqual(final["round"], 2)
            self.assertFalse(final["issues"])

    def test_requested_test_log_sealed_before_independent_review(self):
        draft = dict(_draft(method="test"), delivery="交付网页、Node.js 测试和实际运行结果")
        chat = FakeChatClient([
            _reply_tool(("write_file", {"path": "test-entries.json", "content": '{"ui":"test-ui.js"}'}),
                        ("write_file", {"path": "test-ui.js", "content": "console.log('ok')"}),
                        ("write_file", {"path": "index.html", "content": "<p>test</p>"})),
            _reply_text("submit"),
        ])
        code = ("import unittest, json, pathlib\nclass TestUI(unittest.TestCase):\n"
                "    def test_record(self):\n"
                "        r=json.loads(pathlib.Path('test-results.json').read_text())['results'][0]\n"
                "        self.assertEqual((r['entry'],r['exit_code'],r['output'].strip()),('test-ui.js',0,'ok'))")
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_run_test(code), _verdict(_judgment(ref="E1"))],
        ) as verifier, patch(
            "super_agent.runtime.test_records._run", return_value=dict(exit_code=0, output="ok", status="passed"),
        ) as run, patch("super_agent.runtime.verifier.run_preview", return_value={"status": "passed"}) as preview:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, opensandbox_image="super-agent-web-checks:1",
                               mandate_permissions=("workspace.read", "workspace.write", "checks.run"),
                               verifier_permissions=("workspace.read", "checks.run"), verifier_max_revisions=0)
            _, _, details, report = self._run(root, cfg, chat, draft=draft)
            self.assertEqual(details["task"]["status"], "ready_for_review", details["task"].get("error"))
            self.assertEqual(run.call_args.args[-1], ["node", "./test-ui.js"])
            self.assertEqual(preview.call_args.args[1], "index.html")
            self.assertIn("test-entries.json", chat.requests[0]["messages"][0]["content"])
            self.assertIn("test-results.json", report["verification"]["steps"][-1]["scope_hashes"])
            self.assertEqual(report["final_gate"]["snapshot_sha256"], report["review_history"][0]["snapshot_sha256"])
            self.assertEqual(verifier.call_count, 2)

    def test_last_repair_turn_submits_changed_snapshot_for_fresh_review(self):
        class RepairChat(StepFlowChatClient):
            def complete(self, messages, tools=None):
                self.requests.append((json.loads(messages[1]["content"].split("\n", 1)[1]), bool(tools)))
                self.turn += 1
                if self.turn in (1, 3):
                    return self._reply(("write_file", {"path": "index.html", "content":
                                                       "initial" if self.turn == 1 else "repaired"}))
                if self.turn == 4 and tools:
                    return self._reply(("read_file", {"path": "index.html"}))
                return _reply_text("submit")

        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_verdict(_judgment("failed", "update", "file:index.html")),
                         _verdict(_judgment(ref="file:index.html"))],
        ) as verifier:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, executor_max_steps=2, verifier_max_revisions=1)
            chat = RepairChat()
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review", details["task"].get("error"))
            self.assertEqual([tools for _, tools in chat.requests], [True, True, True, False])
            self.assertEqual([state["max_calls_left_including_this"] for state, _ in chat.requests], [2, 1, 2, 1])
            self.assertEqual(verifier.call_count, 2)
            first, last = report["review_history"]
            self.assertNotEqual(first["snapshot_sha256"], last["snapshot_sha256"])
            self.assertEqual(last["snapshot_sha256"], report["verification"]["steps"][-1]["snapshot_sha256"])
            self.assertTrue(report["final_gate"]["ok"])

    def test_managed_turn_limit_retains_gate_and_explains_missing_submission(self):
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, executor_max_steps=2)
            chat = FakeChatClient([_reply_tool(("read_file", {"path": "app.py"})),
                                   _reply_tool(("list_files", {}))])
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["final_gate"]["reason_code"], "NOT_FINISHED")
            self.assertIn("最大步数上限（2 步）", report["completion_error"])
            self.assertEqual(json.loads(details["task"]["result"])["block_reason"], "max_steps_exceeded")
            self.assertEqual(len(chat.requests), 2)
            self.assertFalse(report["review_history"])

    def test_repair_summary_rejects_tools_and_does_not_reuse_previous_pass(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            return_value=_verdict(_judgment("failed", "update", "file:index.html")),
        ) as verifier:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, executor_max_steps=2, verifier_max_revisions=1)
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "index.html", "content": "first"})), _reply_text("submit"),
                _reply_tool(("write_file", {"path": "index.html", "content": "fix"})),
                _reply_tool(("write_file", {"path": "unexpected.txt", "content": "discard"})),
            ])
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(len(chat.requests), 4)
            self.assertEqual(chat.requests[-1]["tools"], [])
            self.assertEqual(report["tool_calls"], 2)
            self.assertEqual(verifier.call_count, 1)
            self.assertEqual(report["verification"]["steps"][0]["status"], "passed")
            self.assertEqual(report["verification"]["status"], "not_verified")
            self.assertEqual(report["verification"]["final_gate"]["reason_code"], "NOT_FINISHED")
            self.assertEqual(report["stop_reason"], "max_steps_exceeded")

    def test_repair_checks_changed_files_even_if_worker_omits_previous_artifact(self):
        class RepairChat(StepFlowChatClient):
            def complete(self, messages, tools=None):
                state = json.loads(next(m["content"] for m in messages
                                        if m["content"].startswith("WORKING STATE")).split("\n", 1)[1])
                self.turn += 1
                if self.turn in (1, 4):
                    version = "initial" if self.turn == 1 else "repaired"
                    return self._reply(("write_file", {"path": "index.html", "content": version}),
                                       ("write_file", {"path": "notes.md", "content": version}))
                if self.turn in (2, 5):
                    refs = ["index.html", "notes.md"] if self.turn == 2 else ["notes.md"]
                    return self._reply(("step_complete", {
                        "step": state["current_step"]["id"], "revision": state["revision"],
                        "artifact_refs": refs, "pending_checks": []}))
                return _reply_text("submit")

        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_verdict(_judgment("failed", "update both", "file:index.html")),
                         _verdict(_judgment(ref="file:index.html"))],
        ):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, verifier_max_revisions=1)
            _, _, details, report = self._run(root, cfg, RepairChat())
            self.assertEqual(details["task"]["status"], "ready_for_review", details["task"].get("error"))
            self.assertEqual([r["status"] for r in report["review_history"]], ["rejected", "approved"])
            steps = report["verification"]["steps"]
            self.assertEqual(steps[-1]["artifact_refs"], ["notes.md"])
            self.assertEqual(steps[-1]["scope_hashes"]["index.html"], hashlib.sha256(b"repaired").hexdigest())

    def test_verifier_chooses_startup_and_requests_worker_revision(self):
        test = "import unittest, app\nclass Verify(unittest.TestCase):\n    def test_run(self): self.assertEqual(app.run(), 'v2')"
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[json.dumps(dict(op="run", argv=["python", "app.py"])),
                         _verdict(_judgment("failed", "fix startup", "E1")),
                         _run_test(test), _verdict(_judgment(ref="E1"))]
        ) as gateway:
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, verifier_permissions=["workspace.read", "checks.run"],
                               verifier_max_revisions=2,
                               mandate_permissions=["workspace.read", "workspace.write", "checks.run", "commands.run"])
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "app.py", "content": "raise RuntimeError('broken')"})),
                _reply_text("First"),
                _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'v2'"})),
                _reply_text("Fixed"),
            ])
            _, _, details, report = self._run(root, cfg, chat, draft=_draft(method="test"))
            first, final = report["review_history"]
            self.assertIn("broken", first["verifier"]["records"]["E1"]["result"]["stderr"])
            self.assertEqual(first["stage"], "verifier")
            self.assertEqual(first["decision"], "revise")
            self.assertEqual(final["verifier"]["records"]["E1"]["result"]["exit_code"], 0)
            self.assertEqual(json.loads(gateway.call_args.args[1])["approved"], report["acceptance_plan"])
            self.assertNotIn("run_command", [t["function"]["name"] for t in chat.requests[0]["tools"]])
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertFalse((Path(report["worktree"]) / "_sa_independent_case.py").exists())

    def test_requested_test_files_are_delivered_but_cannot_replace_independent_checks(self):
        independent = ("import unittest, app\nclass Verify(unittest.TestCase):\n"
                       "    def test_run(self): self.assertEqual(app.run(), 'v2')")
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_run_test(independent), _verdict(_judgment("failed", "incorrect output", "E1"))],
        ):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True, verifier_permissions=["workspace.read", "checks.run"],
                               verifier_max_revisions=0,
                               mandate_permissions=["workspace.read", "workspace.write", "checks.run", "commands.run"])
            draft = dict(_draft(method="test"), delivery="Update app.py and deliver check_app.py with run instructions.")
            script = "import app\nassert app.run() == 'v1'\n"
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "check_app.py", "content": script})),
                _reply_text("Run python check_app.py"),
            ])
            _, _, details, report = self._run(root, cfg, chat, draft=draft)
            messages = chat.requests[0]["messages"]
            system = "\n".join(m["content"] for m in messages if m["role"] == "system")
            prompt = "\n".join(m["content"] for m in messages if m["role"] == "user")
            self.assertIn("explicitly requested test files", system)
            self.assertIn("check_app.py", prompt)
            self.assertNotIn("Functional tests belong exclusively", prompt)
            self.assertNotIn("run_command", [t["function"]["name"] for t in chat.requests[0]["tools"]])
            self.assertEqual((Path(report["worktree"]) / "check_app.py").read_text(), script)
            self.assertEqual(report["evaluator_review"]["items"][0]["status"], "failed")
            self.assertEqual(report["evaluator_review"]["verifier"]["records"]["E1"]["result"]["exit_code"], 1)
            self.assertFalse(report["evaluator_review"]["approved"])
            self.assertNotEqual(details["task"]["status"], "ready_for_review")

    def test_tool_loop_reads_edits_verifies_and_reports(self):
        with git_temporary_directory(prefix="sa-dm-") as tmp:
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
            self.assertEqual(
                tool_names,
                ["list_files", "read_file", "search_text", "write_file", "edit_file", "get_diff", "run_command", "apply_patch", "read_artifact", "find_symbol", "list_symbols", "repo_map"],
            )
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
        with git_temporary_directory(prefix="sa-dm-ro-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("list_files", {}), ("read_file", {"path": "app.py"})),
                _reply_tool(
                    ("write_file", {"path": "app.py", "content": "hacked"}),
                    ("run_command", {"argv": ["python3", "-c", "print('FORGED-COMMAND')"]}),
                ),
                _reply_text("Diagnosis: app.py line 2 returns v1. Recommend changing it to v2."),
            ])
            cfg = self._config(root / "repo", mandate_permissions=("workspace.read",))
            app, sandbox, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertEqual(report["changed_files"], [])
            self.assertIn("Diagnosis", report["final_summary"])
            tool_names = [t["function"]["name"] for t in chat.requests[0]["tools"]]
            self.assertEqual(tool_names, ["list_files", "read_file", "search_text", "get_diff", "read_artifact", "find_symbol", "list_symbols", "repo_map"])
            self.assertIn("READ-ONLY", chat.requests[0]["messages"][0]["content"])
            last_tools = [m for m in chat.requests[-1]["messages"] if m["role"] == "tool"]
            self.assertEqual(len(last_tools), 4)
            self.assertIn("PERMISSION_DENIED", last_tools[-1]["content"])
            self.assertIn("PERMISSION_DENIED", last_tools[-2]["content"])
            self.assertFalse(any("FORGED-COMMAND" in " ".join(c["argv"]) for c in sandbox.commands_run))
            self.assertIn("return 'v1'", (root / "repo" / "app.py").read_text(encoding="utf-8"))

    def test_write_task_with_zero_changes_is_blocked(self):
        with git_temporary_directory(prefix="sa-dm-zero-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([_reply_text("No code change is needed.")])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["completion_error"], "模型已运行，但本轮没有产生可验收的文件变更。")
            result = json.loads(details["task"]["result"])
            self.assertEqual(result.get("block_reason"), "no_file_changes")

    def test_unlimited_worker_records_usage_and_honors_dashboard_override(self):
        from io import BytesIO
        from super_agent.runtime.worker_budget import save_task_token_limit, task_token_usage
        for configured, override in ((0, None), (1, 0), (0, 1)):
            with self.subTest(configured=configured, override=override), git_temporary_directory() as tmp:
                root = Path(tmp)
                state = root / "state"
                state.mkdir()
                if override is not None:
                    save_task_token_limit(state, override)
                cfg = self._config(root / "repo", executor_task_tokens=configured)
                chat = OpenAICompatibleChatClient(endpoint="https://example.invalid", model="test", api_key="")
                answer = {"choices": [{"message": {"content": "done"}}],
                          "usage": {"prompt_tokens": 200005, "completion_tokens": 12}}
                with patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(answer).encode())) as send:
                    _, _, details, report = self._run(root, cfg, chat)
                tid = details["task"]["id"]
                usage = task_token_usage(state / "worker-budget.sqlite", [tid])
                if override == 1:
                    send.assert_not_called()
                    self.assertEqual(report["stop_reason"], "task_tokens")
                    self.assertNotIn(tid, usage)
                else:
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(usage[tid]["total_tokens"], 200017)
                    self.assertEqual(usage[tid]["completion_tokens"], 12)
                    self.assertEqual(report["budget"]["task_tokens"], 200017)

    def test_budget_stop_preserves_partial_changes(self):
        from unittest.mock import patch
        from io import BytesIO
        with git_temporary_directory(prefix="sa-budget-") as tmp:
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
            failure = report["budget"]["reservation_failure"]
            self.assertEqual(failure["remaining"], 980)
            self.assertEqual(failure["required"], failure["request_bytes"] + 256 + 4096)
            self.assertIn("剩余 980", report["completion_error"])

    def test_live_repeated_reads_are_still_blocked_before_report_publication(self):
        with git_temporary_directory(prefix="sa-dm-repeat-") as tmp:
            root = Path(tmp)
            replies = []
            for turn in range(3):
                reply = _reply_tool(("read_file", {"path": "app.py", "offset": 0, "limit": 10}))
                reply["tool_calls"][0]["id"] = f"read-{turn}"
                replies.append(reply)
            cfg = self._config(root / "repo", context_management_enabled=True, executor_repeat_limit=3)
            _, _, details, report = self._run(root, cfg, FakeChatClient(replies))
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["steps"], 3)
            self.assertEqual(json.loads(details["task"]["result"])["block_reason"], "repeated_tools")

    def test_max_steps_exhausted_is_blocked(self):
        with git_temporary_directory(prefix="sa-dm-steps-") as tmp:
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
        with git_temporary_directory(prefix="sa-dm-fail-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([ModelWorkerError("worker model HTTP 401: invalid api key")])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "failed")
            self.assertEqual(report["return_code"], 1)
            self.assertIn("HTTP 401", report["stderr"])
            self.assertIn("HTTP 401", report["notice"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def _cut_off_reply(self, prompt_tokens=7000, completion_tokens=4096):
        return ModelOutputTruncated("worker model output was truncated at max_tokens", {
            "content": "Here is the complete chess game:\n```html", "tool_calls": [],
            "finish_reason": "length", "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        })

    def test_cut_off_reply_keeps_earlier_turns_and_the_task_continues(self):
        with git_temporary_directory(prefix="sa-dm-cut-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("read_file", {"path": "app.py"})),
                self._cut_off_reply(),
                _reply_tool(("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"})),
                _reply_text("Updated app.py."),
            ])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            # Turns and tokens completed before the cut-off reply stay in the report.
            self.assertEqual(report["steps"], 4)
            self.assertEqual(report["tool_calls"], 2)
            self.assertEqual(report["prompt_tokens"], 7300)
            self.assertEqual(report["completion_tokens"], 4156)
            self.assertEqual(report["stop_reason"], None)
            self.assertEqual((Path(report["worktree"]) / "app.py").read_text(), "def run():\n    return 'v2'\n")
            follow_up = chat.requests[2]["messages"][-1]
            self.assertEqual(follow_up["role"], "user")
            self.assertIn("cut off at the model output limit", follow_up["content"])
            # The incomplete reply is never passed back to the provider.
            sent = json.dumps(chat.requests[2]["messages"], ensure_ascii=False)
            self.assertNotIn("chess game", sent)
            self.assertIn("cut off at the model output limit before any tool call", report["stdout"])

    def test_repeated_cut_off_replies_block_with_real_metrics(self):
        with git_temporary_directory(prefix="sa-dm-cut2-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("read_file", {"path": "app.py"})),
                self._cut_off_reply(prompt_tokens=5000, completion_tokens=4096),
                self._cut_off_reply(prompt_tokens=6000, completion_tokens=4096),
            ])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual(report["return_code"], 0)
            self.assertEqual(report["stop_reason"], "output_truncated")
            self.assertEqual(report["steps"], 3)
            self.assertEqual(report["tool_calls"], 1)
            self.assertEqual(report["prompt_tokens"], 11100)
            self.assertEqual(report["completion_tokens"], 8212)
            result = json.loads(details["task"]["result"])
            self.assertEqual(result.get("block_reason"), "output_truncated")
            self.assertEqual(len(chat.requests), 3)

    def test_endpoint_failure_after_tool_calls_keeps_real_metrics(self):
        with git_temporary_directory(prefix="sa-dm-fail2-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("list_files", {})),
                _reply_tool(("read_file", {"path": "app.py"})),
                ModelWorkerError("worker model HTTP 500: upstream error"),
            ])
            app, sandbox, details, report = self._run(root, self._config(root / "repo"), chat)
            self.assertEqual(details["task"]["status"], "failed")
            self.assertEqual(report["return_code"], 1)
            # Two replies completed; the third request failed and is not a completed turn.
            self.assertEqual(report["steps"], 2)
            self.assertEqual(report["tool_calls"], 2)
            self.assertEqual(report["prompt_tokens"], 200)
            self.assertEqual(report["completion_tokens"], 40)
            self.assertIn("HTTP 500", report["stderr"])
            result = json.loads(details["task"]["result"])
            self.assertIn("已完成 2 轮，调用工具 2 次", result["summary"])
            self.assertEqual(result["steps"], 2)
            self.assertEqual(report["changed_files"], [])

    def test_cut_off_tool_arguments_report_the_output_limit(self):
        seen = []
        chat = FakeChatClient([
            {"content": "", "tool_calls": [{"id": "c1", "name": "write_file",
                                            "arguments": '{"path": "game.js", "content": "<html'}],
             "finish_reason": "length", "prompt_tokens": 10, "completion_tokens": 30},
            _reply_text("Split into smaller writes."),
        ])
        result = run_tool_loop(client=chat, system_prompt="s", user_prompt="u", tools=[],
                               execute_tool=lambda *args: seen.append(args) or "{}", max_steps=5,
                               deadline=float("inf"))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(seen, [])
        delivered = json.loads(result["messages"][-2]["content"])
        self.assertEqual(result["messages"][-2]["role"], "tool")
        self.assertEqual(delivered["code"], "OUTPUT_TRUNCATED")
        self.assertIn("output limit", delivered["error"])

    def test_write_file_rejects_escaping_and_git_paths(self):
        with git_temporary_directory(prefix="sa-dm-path-") as tmp:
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

    def test_e2e_search_read_edit_conflict_diff_flow(self):
        with git_temporary_directory(prefix="sa-dm-edit-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            content = (
                "def first():\n"
                "    value = 1\n"
                "    return value\n"
                "\n"
                "def second():\n"
                "    value = 1\n"
                "    return value\n"
            )
            _commit_file(repo, "settings.py", content)
            original_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chat = FakeChatClient([
                _reply_tool(("search_text", {"query": "value = 1"}), ("read_file", {"path": "settings.py", "limit": 100})),
                _reply_tool((
                    "edit_file",
                    {"path": "settings.py", "old_text": "value = 1", "new_text": "value = 2", "expected_sha256": original_sha},
                )),
                _reply_tool((
                    "edit_file",
                    {
                        "path": "settings.py",
                        "old_text": "def first():\n    value = 1",
                        "new_text": "def first():\n    value = 2",
                        "expected_sha256": original_sha,
                    },
                )),
                _reply_tool(("get_diff", {"path": "settings.py"})),
                _reply_tool((
                    "edit_file",
                    {"path": "settings.py", "old_text": "value = 2", "new_text": "value = 9", "expected_sha256": original_sha},
                )),
                _reply_text("Updated the first function only and verified the diff."),
            ])
            cfg = self._config(root / "repo")
            app, sandbox, details, report = self._run(root, cfg, chat)

            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertIsNotNone(report)
            self.assertEqual(report["changed_files"], ["M settings.py"])
            worktree = Path(report["worktree"])
            expected = content.replace("def first():\n    value = 1", "def first():\n    value = 2")
            self.assertEqual((worktree / "settings.py").read_text(encoding="utf-8"), expected)
            self.assertEqual((repo / "settings.py").read_text(encoding="utf-8"), content)

            def tool_payloads(request_index: int) -> list[dict]:
                msgs = [m for m in chat.requests[request_index]["messages"] if m["role"] == "tool"]
                return [json.loads(m["content"]) for m in msgs]

            first_round = tool_payloads(1)
            self.assertTrue(first_round[0]["ok"])
            self.assertEqual([(m["path"], m["line"]) for m in first_round[0]["matches"]], [("settings.py", 2), ("settings.py", 6)])
            self.assertEqual(first_round[1]["sha256"], original_sha)
            self.assertEqual(first_round[1]["total_lines"], 7)

            ambiguous = tool_payloads(2)[-1]
            self.assertFalse(ambiguous["ok"])
            self.assertEqual(ambiguous["code"], "MULTIPLE_MATCHES")

            applied = tool_payloads(3)[-1]
            self.assertTrue(applied["ok"], applied)
            self.assertEqual((applied["line_start"], applied["line_end"]), (1, 2))
            self.assertNotEqual(applied["sha256"], original_sha)

            diff = tool_payloads(4)[-1]
            self.assertTrue(diff["ok"])
            self.assertEqual(diff["change"], "modified")
            self.assertEqual((diff["added_lines"], diff["removed_lines"]), (1, 1))
            self.assertIn("+    value = 2", diff["unified_diff"])
            self.assertEqual(diff["unified_diff"].count("+    value = 2"), 1)
            self.assertNotIn("+    value = 1", diff["unified_diff"])

            stale = tool_payloads(5)[-1]
            self.assertFalse(stale["ok"])
            self.assertEqual(stale["code"], "VERSION_CONFLICT")
            self.assertEqual(stale["current_sha256"], applied["sha256"])
            # The worktree still reflects only the successful edit, not the stale attempt.
            self.assertEqual((worktree / "settings.py").read_text(encoding="utf-8"), expected)

    def test_patch_and_controlled_check_report(self):
        with git_temporary_directory(prefix="sa-check-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("apply_patch", {"changes": [
                    {"op":"create", "path":"new.py", "content":"value = 1"}
                ]})),
                _reply_tool(("run_check", {"profile": "python_compile"})),
                _reply_text("Compiled Python sources."),
            ])
            cfg = self._config(root / "repo", mandate_permissions=("workspace.read", "workspace.write", "checks.run"))
            _, sandbox, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertTrue(report["verification"].get("passed"), report["verification"])
            self.assertFalse((sandbox._root("sb-1") / ".git").exists())
            self.assertEqual(report["verification"]["profile"], "python_compile")
            self.assertEqual(len(report["verification"]["snapshot_sha256"]), 64)
            self.assertEqual(sandbox.created_sandboxes[1]["env"], {})
            self.assertEqual(sandbox.created_sandboxes[1]["network_policy"], "deny_all")
            self.assertEqual(len(sandbox.deleted_sandboxes), 2)
            self.assertFalse((Path(report["worktree"]) / "__pycache__").exists())

    def test_old_config_loses_run_command_until_explicitly_granted(self):
        with git_temporary_directory(prefix="sa-dm-oldcfg-") as tmp:
            root = Path(tmp)
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"})),
                _reply_text("Updated app.py."),
            ])
            cfg = self._config(root / "repo", mandate_permissions=("workspace.read", "workspace.write", "checks.run"))
            app, sandbox, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            names = [t["function"]["name"] for t in chat.requests[0]["tools"]]
            self.assertNotIn("run_command", names)
            self.assertIn("write_file", names)
            self.assertIn("edit_file", names)
            self.assertNotIn("run_command", chat.requests[0]["messages"][0]["content"])
            self.assertIn("write_file", chat.requests[0]["messages"][0]["content"])
            self.assertIn("return 'v2'", (Path(report["worktree"]) / "app.py").read_text(encoding="utf-8"))

    def test_three_concurrent_workers_are_isolated(self):
        with git_temporary_directory(prefix="sa-dm-conc-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            content = (
                "ALPHA = 'alpha-token'\n"
                "BETA = 'beta-token'\n"
                "GAMMA = 'gamma-token'\n"
            )
            _commit_file(repo, "app.py", content)
            original_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            names = ["ALPHA", "BETA", "GAMMA"]
            scripts = {}
            for name in names:
                lower = name.lower()
                scripts[name] = [
                    _reply_tool(
                        ("search_text", {"query": f"{lower}-token"}),
                        ("read_file", {"path": "app.py", "limit": 50}),
                    ),
                    _reply_tool((
                        "edit_file",
                        {
                            "path": "app.py",
                            "old_text": f"{name} = '{lower}-token'",
                            "new_text": f"{name} = '{lower}-done'",
                            "expected_sha256": original_sha,
                        },
                    )),
                    _reply_text(f"Updated {name}."),
                ]
            chat = ThreadRoutingChatClient(scripts)
            cfg = self._config(root / "repo", workers=3, executor_task_tokens=100000)
            sandbox = LocalSandboxClient()
            app = Application(root / "state", cfg)
            old_client = getattr(app.workers.executor, "client", None)
            app.workers.executor.client = sandbox
            app.workers.executor.chat_client = chat
            if hasattr(old_client, "close"):
                old_client.close()
            try:
                task_ids = {}
                for name in names:
                    created = app.engine.receive(self.event(
                        external_id=f"conc-{name}", text=f"Update {name} in app.py to the new value"
                    ))
                    task_ids[created["task_id"]] = name
                claimed = [app.engine.claim(worker_id=f"w-{i}") for i in range(3)]
                self.assertEqual(len({t["id"] for t in claimed}), 3)
                with ThreadPoolExecutor(max_workers=3) as pool:
                    list(pool.map(app.workers.execute, claimed))
                self.assertEqual(len(sandbox.created_sandboxes), 3)
                self.assertEqual(sorted(sandbox.deleted_sandboxes), ["sb-1", "sb-2", "sb-3"])
                for task_id, name in task_ids.items():
                    details = app.store.task(task_id)
                    self.assertEqual(details["task"]["status"], "ready_for_review")
                    result = json.loads(details["task"]["result"])
                    report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
                    self.assertEqual(report["changed_files"], ["M app.py"])
                    self.assertEqual(report["budget"]["task_tokens"], 360)
                    lower = name.lower()
                    expected = content.replace(f"{name} = '{lower}-token'", f"{name} = '{lower}-done'")
                    self.assertEqual((Path(report["worktree"]) / "app.py").read_text(encoding="utf-8"), expected)
                # Each task's model conversation only ever saw its own search result and hash.
                for name in names:
                    requests = [r for r in chat.requests if r["key"] == name]
                    self.assertEqual(len(requests), 3)
                    tool_msgs = [m for m in requests[1]["messages"] if m["role"] == "tool"]
                    search = json.loads(tool_msgs[0]["content"])
                    self.assertEqual([m["line"] for m in search["matches"]], [names.index(name) + 1])
                    self.assertIn(f"{name.lower()}-token", search["matches"][0]["content"])
                    for other in names:
                        if other != name:
                            self.assertNotIn(f"{other.lower()}-token", tool_msgs[0]["content"])
                    self.assertEqual(json.loads(tool_msgs[1]["content"])["sha256"], original_sha)
                # Host repo itself remains unchanged.
                self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), content)
            finally:
                app.close()
                sandbox.close()

    def test_concurrent_worktree_creation_is_serialized_per_repository(self):
        from super_agent.runtime.executors import _worktree_git_lock

        with git_temporary_directory(prefix="sa-dm-wtlock-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            executor = create_executor(self._config(repo))
            started = threading.Event()
            finished = threading.Event()
            outcome = {}

            def create_worktree():
                started.set()
                try:
                    outcome["value"] = executor._prepare_worktree(
                        {"id": "task-lock-1", "attempt": 1}, root / "ws1"
                    )
                except Exception as exc:  # pragma: no cover - failure diagnostic
                    outcome["error"] = exc
                finally:
                    finished.set()

            with _worktree_git_lock(repo):
                worker = threading.Thread(target=create_worktree)
                worker.start()
                self.assertTrue(started.wait(5))
                # While the repository worktree lock is held, another task must
                # not race git's .git/worktrees/<basename> metadata creation.
                self.assertFalse(finished.wait(0.5))
                self.assertFalse((root / "ws1" / "repo").exists())
            worker.join(15)
            self.assertFalse(worker.is_alive())
            self.assertNotIn("error", outcome)
            worktree, branch = outcome["value"]
            self.assertTrue((worktree / "app.py").is_file())
            self.assertTrue(branch.startswith("sa/task-lock-1-1-"))

    def test_managed_step_completion_explains_refs_and_commits_after_correction(self):
        test_code = (
            "import unittest\nfrom app import run\n\n"
            "class Verify(unittest.TestCase):\n"
            "    def test_run(self): self.assertEqual(run(), 'v2')\n"
        )
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_step_check(), _run_test(test_code), _verdict(_judgment(ref="E1"))],
        ):
            root = Path(tmp)
            cfg = self._config(
                root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                context_management_enabled=True, verifier_permissions=("workspace.read", "checks.run"),
                verifier_max_revisions=1,
                mandate_permissions=("workspace.read", "workspace.write", "checks.run", "commands.run"),
            )
            chat = StepFlowChatClient()
            _, _, details, report = self._run(root, cfg, chat, draft=_draft(method="test"))
            self.assertEqual(details["task"]["status"], "ready_for_review",
                             (details["task"].get("error"), (report or {}).get("completion_error")))
            prompt = chat.requests[0]["messages"][0]["content"]
            self.assertIn("step_complete", prompt)
            self.assertIn("artifact_refs", prompt)
            self.assertIn("tool_output", prompt)
            self.assertIn("pending_checks", prompt)
            self.assertTrue(chat.verification_notices)
            self.assertTrue(chat.requests[-2]["tools"])
            self.assertEqual(chat.requests[-1]["tools"], [])
            self.assertIn("final text summary", str(chat.requests[-1]["messages"]))
            self.assertIn("missing artifact refs", chat.verification_notices[-1])
            self.assertNotIn("no program check evidence", chat.verification_notices[-1])
            state = report["context"]["state"]
            self.assertTrue(state["finished"])
            self.assertEqual(state["completed_refs"], ["S1"])
            self.assertEqual(report["verification"]["steps"][0]["artifact_refs"], ["app.py"])
            self.assertTrue(report["final_gate"]["ok"])
            self.assertEqual(report["verification"]["status"], "passed")
            self.assertTrue(report["review_history"][0]["approved"])

    def test_unsolicited_final_tool_calls_are_not_executed_or_added_to_history(self):
        class ExtraRead(StepFlowChatClient):
            def complete(self, messages, tools=None):
                reply = super().complete(messages, tools)
                if self.turn == 5:
                    return self._reply(("read_file", {"path": "app.py"}))
                return reply

        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_step_check(), _verdict(_judgment(ref="file:app.py"))],
        ):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               context_management_enabled=True,
                               mandate_permissions=("workspace.read", "workspace.write", "checks.run"))
            chat = ExtraRead()
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review", details["task"]["error"])
            self.assertEqual([request["tools"] for request in chat.requests[-2:]], [[], []])
            self.assertEqual(report["steps"], 6)
            self.assertEqual(report["tool_calls"], 4)
            self.assertTrue(report["final_gate"]["ok"])
            self.assertNotIn("call_5_1", str(chat.requests[-1]["messages"]))

    def test_worker_endpoint_isolates_evaluator_key_and_timeout(self):
        with git_temporary_directory() as tmp:
            _init_git_repo(Path(tmp))
            sandbox = LocalSandboxClient()
            self.addCleanup(sandbox.close)
            cfg = self._config(Path(tmp), executor_endpoint="http://127.0.0.1:1234/v1",
                               evaluator_api_key_env="PATH", executor_llm_timeout=None)
            client = create_executor(cfg, client=sandbox).chat_client
            self.assertEqual(client.resolve_url(), "http://127.0.0.1:1234/v1/chat/completions")
            self.assertEqual(client.api_key, "")
            self.assertIsNone(client.timeout)
            legacy = create_executor(self._config(Path(tmp), evaluator_api_key_env="PATH"), client=sandbox).chat_client
            self.assertTrue(legacy.api_key)
            self.assertEqual(legacy.timeout, 120)
            with self.assertRaises(UserError):
                self._config(Path(tmp), executor_review_enabled=True)

    def test_evaluator_reviews_only_successful_worker_delivery(self):
        for response, expected in (
            (_verdict(_judgment()), "ready_for_review"),
            (_verdict(_judgment("failed", "missing tests")), "blocked"),
            ('{"approved":"false","reason":"invalid"}', "blocked"),
            (TimeoutError(), "blocked"),
        ):
            with self.subTest(response=response), git_temporary_directory() as tmp, patch(
                "super_agent.adapters.models.HttpJsonModelGateway.complete_text", side_effect=[response]
            ) as reviewer, patch(
                "super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError
            ):
                root = Path(tmp)
                cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True)
                chat = FakeChatClient([
                    _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'v2'\n"})),
                    _reply_text("Updated app.py"),
                ])
                _, _, details, report = self._run(root, cfg, chat)
                self.assertEqual(details["task"]["status"], expected)
                from super_agent.config import post_approval_model
                self.assertEqual(report["evaluator_review"]["model"], post_approval_model(cfg))
                self.assertIn("app.py", reviewer.call_args.args[1])
                if expected == "blocked":
                    self.assertTrue(report["completion_error"])

    def test_lost_context_lease_does_not_finish_old_assignment(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.runtime.direct_model_executor.DirectModelExecutor.renew_context_lease",
            return_value=False,
        ):
            root = Path(tmp)
            cfg = self._config(root / "repo", context_management_enabled=True)
            chat = FakeChatClient([_reply_text("late reply")])
            _, _, details, _ = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "running")
            self.assertFalse(details["task"].get("result"))

    def test_unbounded_worker_deadline_and_explicit_cleanup(self):
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            cfg = self._config(root / "repo", task_timeout=None, opensandbox_timeout_seconds=None,
                               executor_llm_timeout=None, evaluator_timeout=3600,
                               mandate_permissions=("workspace.read",))
            chat = FakeChatClient([_reply_tool(("read_file", {"path": "app.py"})), _reply_text("v1")])
            with patch("super_agent.runtime.direct_model_executor.run_tool_loop", wraps=run_tool_loop) as loop:
                _, sandbox, details, _ = self._run(root, cfg, chat)
            self.assertEqual(loop.call_args.kwargs["deadline"], float("inf"))
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertIsNone(sandbox.created_sandboxes[0]["timeout_seconds"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            for key, value in (("task_timeout", 0), ("opensandbox_timeout_seconds", False),
                               ("evaluator_timeout", 3601), ("evaluator_timeout", None)):
                with self.assertRaises(UserError):
                    self._config(root / "repo", **{key: value})

    def test_cancelled_unbounded_task_destroys_sandbox(self):
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            sandbox = LocalSandboxClient()
            self.addCleanup(sandbox.close)
            cfg = self._config(repo, task_timeout=None, opensandbox_timeout_seconds=None)
            executor = create_executor(cfg, client=sandbox)
            result = executor.execute(
                {"id": "cancel-unbounded", "attempt": 1, "title": "Inspect", "text": "Inspect"},
                root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: True,
                stopping=threading.Event(),
            )
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])

    def test_upload_failure_releases_created_sandbox(self):
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            sandbox = LocalSandboxClient()
            self.addCleanup(sandbox.close)
            cfg = self._config(repo, task_timeout=None, opensandbox_timeout_seconds=None)
            executor = create_executor(cfg, client=sandbox)

            def failing_upload(sandbox_id, files):
                raise RuntimeError("upload boom")

            sandbox.upload_files = failing_upload
            with self.assertRaises(RuntimeError) as caught:
                executor.execute(
                    {"id": "upload-fail", "attempt": 1, "title": "Fix", "text": "Update app.py"},
                    root / "attempt", heartbeat=lambda **_: None, cancelled=lambda: False,
                    stopping=threading.Event(),
                )
            self.assertIn("upload boom", str(caught.exception))
            self.assertEqual([item["id"] for item in sandbox.created_sandboxes], ["sb-1"])
            self.assertEqual(sandbox.deleted_sandboxes, ["sb-1"])
            from super_agent.runtime.sandbox_session import pending_cleanups
            self.assertEqual(pending_cleanups(), [])

    def test_hour_evaluator_timeout_reaches_router_and_review(self):
        from super_agent.adapters.models import HttpJsonModelGateway
        cfg = Config(evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_timeout=3600)
        gateway = HttpJsonModelGateway(cfg)
        with patch.object(gateway, "_send_http_request", return_value={
            "choices": [{"message": {"content": "ok"}}]
        }) as send:
            gateway.complete_text("system", "input")
            gateway.evaluate_trigger({"system_prompt": "system", "user_prompt": "input"}, None)
            self.assertEqual([call.args[3] for call in send.call_args_list], [3600, 3600])

    def test_split_roles_and_mandate_ceiling(self):
        from super_agent.application.tool_session import ToolSession
        from super_agent.domain.mandates import effective_permission_ceiling
        with git_temporary_directory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            cfg = self._config(root, router_permissions=["workspace.read"],
                               worker_permissions=["workspace.read", "workspace.write", "workspace.delete"],
                               verifier_permissions=["workspace.read", "checks.run"])
            session = ToolSession(None, cfg, self.event(), {}, artifacts=object())
            self.assertEqual(set(session.tools), {"tasks", "status", "files", "read"})
            self.assertEqual(effective_permission_ceiling(cfg), ("workspace.read", "workspace.write"))
            for key in ("router_permissions", "verifier_permissions"):
                with self.assertRaises(UserError):
                    self._config(root, **{key: ["workspace.read", "commands.run"]})
            with self.assertRaises(UserError):
                self._config(root, verifier_max_revisions=6)

    def test_independent_failure_repaired_in_same_worktree(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[
                         json.dumps(dict(op="run", argv=["python", "-m", "py_compile", "added.py"])),
                         _verdict(_judgment("failed", "python_compile reported bad syntax!", "E1")),
                         json.dumps(dict(op="read", path="added.py")),
                         json.dumps(dict(op="run", argv=["python", "-m", "py_compile", "added.py"])),
                         _verdict(_judgment(ref="E2"))]
        ) as reviewer, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError
        ):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway", executor_review_enabled=True,
                               verifier_model="review-only", verifier_max_revisions=2,
                               verifier_permissions=["workspace.read", "checks.run"],
                               mandate_permissions=["workspace.read", "workspace.write", "checks.run"])
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "added.py", "content": "bad syntax!"})),
                _reply_text("Done"),
                _reply_tool(("read_file", {"path": "added.py"})),
                _reply_tool(("write_file", {"path": "added.py", "content": "x = 2\n"})),
                _reply_text("Fixed"),
            ])
            _, sandbox, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertEqual([r["status"] for r in report["review_history"]], ["rejected", "approved"])
            self.assertEqual(report["evaluator_review"]["model"], "review-only")
            self.assertIn("python_compile", chat.requests[2]["messages"][1]["content"])
            self.assertIn("bad syntax!", str(chat.requests[3]["messages"]))
            self.assertIn("x = 2", reviewer.call_args.args[1])
            self.assertEqual(report["prompt_tokens"], 500)
            self.assertEqual(len(sandbox.created_sandboxes), 4)
            self.assertEqual(len(sandbox.deleted_sandboxes), 4)
            for sb in sandbox.created_sandboxes[1::2]:
                self.assertEqual((sb["network_policy"], sb["env"]), ("deny_all", {}))

    def test_review_rejection_retries_once_but_invalid_verdict_blocks_immediately(self):
        for verdict, count in [(_verdict(_judgment("failed", "return v2")), 2), ("{}", 1),
                               ('{"read":"../secret"}', 1), (TimeoutError(), 1)]:
            with self.subTest(verdict=verdict), git_temporary_directory() as tmp, patch(
                "super_agent.adapters.models.HttpJsonModelGateway.complete_text", side_effect=[verdict] * count
            ) as reviewer, patch(
                "super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError
            ):
                root = Path(tmp)
                cfg = self._config(root / "repo", evaluator_mode="model_gateway",
                                   executor_review_enabled=True, verifier_max_revisions=1)
                chat = FakeChatClient([
                    _reply_tool(("write_file", {"path": "app.py", "content": "x = 3"})),
                    _reply_text("Done"), _reply_text("Still done"),
                ])
                _, _, details, report = self._run(root, cfg, chat)
                self.assertEqual(details["task"]["status"], "blocked")
                self.assertEqual(reviewer.call_count, count + int(isinstance(verdict, str) and "items" not in verdict))
                self.assertEqual(len(report["review_history"]), count)
                if count == 2:
                    self.assertIn("return v2", chat.requests[-1]["messages"][1]["content"])

    def test_verifier_can_accept_existing_solution_without_a_repair_budget(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[json.dumps(dict(op="read", path="app.py")), _verdict(_judgment(ref="E1"))],
        ) as gateway, patch("super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway",
                               executor_review_enabled=True, verifier_max_revisions=0)
            chat = FakeChatClient([_reply_text("Existing implementation meets the request")])
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "ready_for_review", details["task"].get("error"))
            self.assertEqual(report["changed_files"], [])
            self.assertTrue(json.loads(gateway.call_args.args[1])["context"]["missing_changes"])
            self.assertEqual(report["evaluator_review"]["decision"], "pass")

    def test_verifier_can_require_revision_on_missing_changes(self):
        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[_verdict(_judgment("failed", "missing", "file_manifest"))] * 2,
        ), patch("super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger", side_effect=TimeoutError):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway",
                               executor_review_enabled=True, verifier_max_revisions=1)
            chat = FakeChatClient([_reply_text("Done"), _reply_text("Done")])
            _, _, details, report = self._run(root, cfg, chat)
            self.assertEqual(details["task"]["status"], "blocked")
            self.assertEqual([r["status"] for r in report["review_history"]], ["rejected", "rejected"])

    def test_all_batches_reach_worker_in_one_revision_report(self):
        def batch(numbers, status):
            return _verdict(*[_judgment(status, f"issue-{n}", number=n) for n in numbers])

        with git_temporary_directory() as tmp, patch(
            "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
            side_effect=[batch([1, 2, 3], "failed"), batch([4], "failed"),
                         batch([1, 2, 3], "passed"), batch([4], "passed")],
        ) as gateway, patch("super_agent.adapters.models.HttpJsonModelGateway.evaluate_trigger",
                            side_effect=TimeoutError):
            root = Path(tmp)
            cfg = self._config(root / "repo", evaluator_mode="model_gateway",
                               executor_review_enabled=True, verifier_max_revisions=2)
            chat = FakeChatClient([
                _reply_tool(("write_file", {"path": "app.py", "content": "x = 1"})), _reply_text("First"),
                _reply_tool(("write_file", {"path": "app.py", "content": "x = 2"})), _reply_text("Fixed"),
            ])
            _, _, details, report = self._run(root, cfg, chat, draft=_draft(4))
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertEqual(gateway.call_count, 4)
            self.assertEqual(len(report["review_history"]), 2)
            before, after = report["review_history"]
            self.assertEqual(before["plan"]["version"], after["plan"]["version"])
            self.assertNotEqual(before["snapshot_sha256"], after["snapshot_sha256"])
            prompt = chat.requests[2]["messages"][1]["content"]
            self.assertEqual(prompt.count("[Independent review - revision required]"), 1)
            self.assertIn(before["reason"], prompt)
            for n in range(1, 5):
                self.assertIn(f"issue-{n}", prompt)
            for n in (1, 2):
                path = Path(report["worktree"]).parent / f"review-0-{n}.json"
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), report["review_history"][n-1])

    def test_config_validation_and_factory(self):
        with git_temporary_directory(prefix="sa-dm-cfg-") as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            base = dict(
                executor_mode="direct_model", workspace_root=str(repo),
                evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="m", opensandbox_domain="http://127.0.0.1:8080",
            )
            # Stage B allows an empty global workspace_root in isolated mode;
            # the missing-root check still applies to the legacy compatibility mode.
            with self.assertRaises(UserError):
                Config(**{**base, "workspace_mode": "legacy", "workspace_root": ""})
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
