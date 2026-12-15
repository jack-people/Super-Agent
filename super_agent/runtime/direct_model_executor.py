"""Direct-model Execution Adapter (executor_mode="direct_model").

The Worker calls an OpenAI-compatible model API directly with tool calling and
executes every tool inside an OpenSandbox container that holds the isolated Git
worktree. No external coding CLI (Aider, agy) is involved.

Boundaries preserved from OpenSandboxExecutor:
- isolated Git worktree branch `sa/<id>-...`; changes stay uncommitted for review;
- container env only forwards `executor_env_passthrough`; LLM API key stays on the host;
- Mandate enforcement: read-only tasks only receive read tools; any unauthorized
  write is rolled back after the run;
- changes are read back through the same path-traversal guards and snapshotted.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..domain.clock import now
from ..domain.errors import UserError
from .executors import SimulatedExecutor
from .model_worker import (
    ModelOutputTruncated,
    ModelWorkerError,
    OpenAICompatibleChatClient,
    run_tool_loop,
)
from .opensandbox_executor import OpenSandboxExecutor
from .worker_budget import WorkerBudget
from .workspace_snapshot import safe_relative_posix_path

_STOP_REASONS = {
    "task_tokens": "本任务剩余 Token 额度不足以预留下一次请求",
    "task_usd": "本任务剩余费用额度不足以预留下一次请求",
    "daily_usd": "今日 Worker 共享费用额度不足以预留下一次请求",
    "repeated_tools": "连续多轮工具调用及结果完全相同",
    "stalled_tools": "连续多轮所有工具均失败",
}

_MAX_FILE_BYTES = 400_000
_MAX_COMMAND_TIMEOUT = 120.0
_MAX_ARGV_ITEMS = 40
_MAX_ARGV_CHARS = 1_000
_MAX_OUTPUT_CHARS = 6_000

_LIST_FILES_SCRIPT = r"""
import os, sys
root = os.path.realpath(os.getcwd())
rel = sys.argv[1] if len(sys.argv) > 1 else ""
base = os.path.realpath(os.path.join(root, rel)) if rel else root
if not (base == root or base.startswith(root + os.sep)) or not os.path.exists(base):
    print("ERROR: path not found")
    sys.exit(0)
skip = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
out = []
for cur, dirs, files in os.walk(base):
    dirs[:] = sorted(d for d in dirs if d not in skip and not os.path.islink(os.path.join(cur, d)))
    for f in sorted(files):
        p = os.path.join(cur, f)
        if os.path.islink(p):
            continue
        out.append(os.path.relpath(p, root) + " (" + str(os.path.getsize(p)) + " bytes)")
        if len(out) >= 300:
            break
    if len(out) >= 300:
        break
print("\n".join(out) if out else "(no files)")
"""

_READ_FILE_SCRIPT = r"""
import os, sys
root = os.path.realpath(os.getcwd())
rel = sys.argv[1]
offset = max(0, int(sys.argv[2]))
limit = max(1, int(sys.argv[3]))
target = os.path.realpath(os.path.join(root, rel))
if not target.startswith(root + os.sep) or not os.path.isfile(target):
    print("ERROR: file not found")
    sys.exit(0)
with open(target, "r", encoding="utf-8", errors="replace") as fh:
    lines = fh.read().splitlines()
if not lines:
    print("[empty file]")
    sys.exit(0)
if offset >= len(lines):
    print("[offset " + str(offset) + " is beyond end of file (" + str(len(lines)) + " lines)]")
    sys.exit(0)
chunk = lines[offset:offset + limit]
print("[lines " + str(offset + 1) + "-" + str(offset + len(chunk)) + " of " + str(len(lines)) + "]")
for i, line in enumerate(chunk, start=offset + 1):
    print(str(i) + ": " + line)
"""


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + "\n...[truncated]...\n" + text[-limit // 2 :]


def _tool_specs(writable: bool) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files in the workspace (relative paths and sizes). Use before reading to discover layout.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Optional subdirectory relative to the workspace root."},
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a UTF-8 text file from the workspace. Output is line-numbered.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path relative to the workspace root."},
                        "offset": {"type": "integer", "description": "0-based first line to read (default 0)."},
                        "limit": {"type": "integer", "description": "Number of lines to read (default 200, max 400)."},
                    },
                    "required": ["path"],
                },
            },
        },
    ]
    if writable:
        specs.extend([
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Create or overwrite a UTF-8 text file in the workspace with the COMPLETE new content. Parent directories are created automatically.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "File path relative to the workspace root."},
                            "content": {"type": "string", "description": "Complete file content."},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": "Run a command directly (argv list, no shell) in the workspace root. Use to run tests, builds, or inspections and read their output.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "argv": {"type": "array", "items": {"type": "string"}, "description": "Command and arguments, e.g. [\"python3\", \"-m\", \"unittest\"]."},
                            "timeout_seconds": {"type": "integer", "description": "Optional timeout in seconds (default 60, max 120)."},
                        },
                        "required": ["argv"],
                    },
                },
            },
        ])
    return specs


_SYSTEM_PROMPT_WRITABLE = (
    "You are the execution worker of an autonomous coding system. You work inside an isolated Linux container; "
    "the repository checkout is at /workspace and every tool path is relative to /workspace.\n\n"
    "Use the tools to inspect the repository, make the smallest correct change, and verify it before finishing. "
    "Do not guess file contents: read files before editing them. Keep the existing style.\n"
    "- list_files(path): list workspace files.\n"
    "- read_file(path, offset, limit): read a file with line numbers.\n"
    "- write_file(path, content): create or overwrite a whole file with its COMPLETE content.\n"
    "- run_command(argv, timeout_seconds): run a command directly (no shell) in /workspace, e.g. [\"python3\", \"-m\", \"unittest\", \"discover\", \"-s\", \"tests\"].\n\n"
    "Rules:\n"
    "- Stay inside /workspace; never touch paths outside it.\n"
    "- Never commit, push, merge, deploy, or change permissions; leave changes uncommitted for human review.\n"
    "- Do not access credentials or secrets. If external publication is unavailable or unspecified, complete the "
    "local implementation, include run/verification instructions, and leave deployment pending.\n"
    "- Verify your change by running the relevant tests or commands. If a check fails, fix the cause and re-run, "
    "within a bounded number of attempts.\n"
    "- When finished, stop calling tools and reply with a concise final summary: changed files, exact verification "
    "commands and their results, and any remaining issues or pending steps."
)

_SYSTEM_PROMPT_READONLY = (
    "You are the execution worker of an autonomous coding system. You work inside an isolated Linux container; "
    "the repository checkout is at /workspace and every tool path is relative to /workspace.\n\n"
    "MANDATE RESTRICTION: workspace.write is NOT granted (READ-ONLY). You may only use list_files and read_file. "
    "Do NOT modify, create, or delete any files and do NOT run commands.\n"
    "Inspect the codebase and reply with a clear diagnosis and evidence report: cite file paths and line numbers, "
    "state what you verified, and list concrete recommended changes."
)


class DirectModelExecutor(OpenSandboxExecutor):
    """Calls the worker model API directly and runs its tools inside OpenSandbox."""

    name = "direct_model"

    def __init__(self, config, client=None, chat_client=None):
        super().__init__(config, client=client)
        model = (getattr(config, "executor_model", "") or "").strip() or (getattr(config, "evaluator_model", "") or "").strip()
        if chat_client is None:
            endpoint = (getattr(config, "evaluator_endpoint", "") or "").strip()
            if not endpoint or not model:
                raise UserError("direct_model requires evaluator_endpoint and executor_model (or evaluator_model)")
            api_key = os.environ.get(getattr(config, "evaluator_api_key_env", "SUPER_AGENT_LLM_API_KEY"), "").strip()
            chat_client = OpenAICompatibleChatClient(
                endpoint=endpoint,
                thinking=config.executor_thinking,
                api_key=api_key,
                model=model,
                max_tokens=int(getattr(config, "executor_max_tokens", 4096)),
                timeout=float(getattr(config, "executor_llm_timeout", 120.0)),
            )
        self.chat_client = chat_client

    def set_budget_path(self, path: Path):
        self.budget_path = path

    def _resolve_executable(self, config):
        # Nothing is executed from executor_command in this mode; the host-side loop
        # only needs the sandbox client. Keep a stable placeholder for the base class.
        return "python3"

    def _safe_rel(self, raw: Any, *, allow_root: bool = False) -> str:
        if not isinstance(raw, str):
            raise ValueError("path must be a string")
        candidate = raw.strip().replace("\\", "/")
        if allow_root and candidate in ("", ".", "./"):
            return ""
        safe = safe_relative_posix_path(candidate)
        if safe is None:
            raise ValueError("path must stay inside the workspace")
        if any(part.casefold() == ".git" for part in safe.parts):
            raise ValueError("the .git directory is not accessible")
        return safe.as_posix()

    def _run_helper(self, sandbox_id: str, script: str, args: list[str], timeout: float = 30.0) -> dict[str, Any]:
        python = getattr(self, "_sandbox_python", None) or "python3"
        result = self.client.run_command(sandbox_id, [python, "-c", script, *args], "/workspace", timeout)
        exit_code = int(result.get("exit_code", 0) or 0)
        if exit_code == 127 or (exit_code != 0 and "not found" in str(result.get("stderr") or "").lower() and python == "python3"):
            retry = self.client.run_command(sandbox_id, ["python", "-c", script, *args], "/workspace", timeout)
            if int(retry.get("exit_code", 0) or 0) == 0:
                self._sandbox_python = "python"
                return retry
        return result

    def _tool_executor(self, sandbox_id: str, *, writable: bool, deadline: float):
        def execute_tool(name: str, args: dict[str, Any]) -> str:
            if name in ("write_file", "run_command") and not writable:
                raise PermissionError("tool is not available under the read-only mandate")
            if name == "list_files":
                rel = self._safe_rel(args.get("path", ""), allow_root=True)
                res = self._run_helper(sandbox_id, _LIST_FILES_SCRIPT, [rel] if rel else [])
                out = str(res.get("stdout") or "").strip()
                if int(res.get("exit_code", 0) or 0) != 0 and not out:
                    return json.dumps({"error": _truncate(str(res.get("stderr") or "list failed"))}, ensure_ascii=False)
                return out or "(no files)"
            if name == "read_file":
                rel = self._safe_rel(args.get("path"))
                offset = args.get("offset", 0)
                limit = args.get("limit", 200)
                if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                    raise ValueError("offset must be a non-negative integer")
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                    raise ValueError("limit must be a positive integer")
                limit = min(limit, 400)
                res = self._run_helper(sandbox_id, _READ_FILE_SCRIPT, [rel, str(offset), str(limit)])
                out = str(res.get("stdout") or "").rstrip()
                if int(res.get("exit_code", 0) or 0) != 0 and not out:
                    return json.dumps({"error": _truncate(str(res.get("stderr") or "read failed"))}, ensure_ascii=False)
                return out or "(empty)"
            if name == "write_file":
                rel = self._safe_rel(args.get("path"))
                content = args.get("content")
                if not isinstance(content, str):
                    raise ValueError("content must be a string")
                data = content.encode("utf-8")
                if len(data) > _MAX_FILE_BYTES:
                    raise ValueError(f"file content exceeds {_MAX_FILE_BYTES} bytes")
                self.client.upload_files(sandbox_id, {rel: data})
                return json.dumps({"written": rel, "bytes": len(data)}, ensure_ascii=False)
            if name == "run_command":
                argv = args.get("argv")
                if not isinstance(argv, list) or not argv or len(argv) > _MAX_ARGV_ITEMS:
                    raise ValueError("argv must be a non-empty list of strings")
                if any(not isinstance(item, str) or not item or len(item) > _MAX_ARGV_CHARS or "\x00" in item for item in argv):
                    raise ValueError("argv items must be non-empty strings without NUL bytes")
                requested = args.get("timeout_seconds", 60)
                if isinstance(requested, bool) or not isinstance(requested, (int, float)) or requested <= 0:
                    raise ValueError("timeout_seconds must be a positive number")
                remaining = max(1.0, deadline - time.monotonic())
                timeout = min(float(requested), _MAX_COMMAND_TIMEOUT, remaining)
                res = self.client.run_command(sandbox_id, list(argv), "/workspace", timeout)
                return json.dumps({
                    "exit_code": int(res.get("exit_code", 0) or 0),
                    "stdout": _truncate(str(res.get("stdout") or "")),
                    "stderr": _truncate(str(res.get("stderr") or "")),
                }, ensure_ascii=False)
            raise ValueError(f"unknown tool: {name}")

        return execute_tool

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        perms = self._effective_permissions(task)
        budget = None
        if self.config.executor_task_tokens or self.config.executor_task_usd or self.config.executor_daily_usd:
            # Workers allocate <state>/workspaces/<task>/<attempt> across retries and continuations.
            ledger = getattr(self, "budget_path", workspace.parent / "worker-budget.sqlite")
            budget = WorkerBudget(ledger, task["id"], self.config)
        writable = "workspace.write" in perms
        repo_worktree, branch = self._prepare_worktree(task, workspace)
        user_prompt = self._build_prompt(task, workspace=workspace)
        system_prompt = _SYSTEM_PROMPT_WRITABLE if writable else _SYSTEM_PROMPT_READONLY
        env = self._build_env()
        upload_bundle = self._collect_upload_files(repo_worktree)
        image = getattr(self.config, "opensandbox_image", "python:3.12-slim")
        net_policy = getattr(self.config, "opensandbox_network_policy", "deny_all")
        sb_timeout = int(getattr(self.config, "opensandbox_timeout_seconds", 300))
        max_steps = int(getattr(self.config, "executor_max_steps", 24))
        model_name = getattr(self.chat_client, "model", "") or getattr(self.config, "executor_model", "") or getattr(self.config, "evaluator_model", "")

        sandbox_id = self.client.create_sandbox(
            image=image,
            timeout_seconds=sb_timeout,
            env=env,
            network_policy=net_policy,
        )
        rejected_paths: list[str] = []
        log_lines: list[str] = []
        stdout = ""
        stderr = ""
        loop_result: dict[str, Any] | None = None
        loop_error: str | None = None
        timed_out = False
        deadline = time.monotonic() + float(self.config.task_timeout)

        def log(line: str) -> None:
            log_lines.append(line)
            if len(log_lines) > 400:
                del log_lines[:100]

        try:
            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            self.client.upload_files(sandbox_id, upload_bundle)
            try:
                heartbeat(output_bytes=64, force_progress=True)
            except TypeError:
                heartbeat()
            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            if not task.get("continuation_wave") and getattr(cancelled, "pausing", lambda: False)():
                return {"status": "queued", "result": task.get("result"), "workspace": str(workspace)}
            execute_tool = self._tool_executor(sandbox_id, writable=writable, deadline=deadline)
            with self._command_heartbeat(heartbeat):
                try:
                    loop_result = run_tool_loop(
                        client=self.chat_client,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        tools=_tool_specs(writable),
                        execute_tool=execute_tool,
                        max_steps=max_steps,
                        budget=budget,
                        repeat_limit=self.config.executor_repeat_limit,
                        stall_limit=self.config.executor_stall_limit,
                        deadline=deadline,
                        heartbeat=heartbeat,
                        cancelled=cancelled,
                        log=log,
                    )
                except (ModelWorkerError, ModelOutputTruncated) as exc:
                    loop_error = str(exc)
                if loop_result is not None and loop_result.get("status") == "timed_out":
                    timed_out = True
            if loop_result is not None and loop_result.get("status") == "cancelled":
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            stdout = "\n".join(log_lines)[-self.OUTPUT_LIMIT:]
            if loop_error:
                stderr = loop_error[-self.OUTPUT_LIMIT:]
            changes = self.client.download_changes(sandbox_id)
            rejected_paths = self._apply_sandbox_changes(repo_worktree, changes)
        finally:
            try:
                self.client.delete_sandbox(sandbox_id)
            except Exception:
                pass

        (workspace / "executor.stdout.log").write_text(stdout, encoding="utf-8", errors="replace")
        (workspace / "executor.stderr.log").write_text(stderr, encoding="utf-8", errors="replace")

        if timed_out:
            raise TimeoutError("direct_model exceeded task_timeout")

        git_changes = self._collect_git_changes(repo_worktree)
        steps = int(loop_result.get("steps", 0)) if loop_result else 0
        tool_calls = int(loop_result.get("tool_calls", 0)) if loop_result else 0
        final_text = str(loop_result.get("final_text", "")) if loop_result else ""
        stop_reason = loop_result.get("error") if loop_result and loop_result["status"] == "blocked" else None
        usage = budget.snapshot() if budget else {}
        if loop_error:
            returncode = 1
            completion_error = None
        else:
            returncode = 0
            completion_error = None
            if stop_reason:
                completion_error = (
                    f"{_STOP_REASONS[stop_reason]}。已停止并回收本轮成果，"
                    f"完成 {steps} 轮，调用工具 {tool_calls} 次，变更 {len(git_changes['changed_files'])} 个文件，尚未验收。"
                )
            elif loop_result is not None and loop_result.get("status") == "max_steps":
                completion_error = f"达到最大步数上限（{max_steps} 步）仍未给出最终总结。"
            elif writable and not git_changes["changed_files"]:
                completion_error = "模型已运行，但本轮没有产生可验收的文件变更。"

        violation = self._enforce_mandate_after_run(
            task, workspace, repo_worktree, branch, returncode, stdout, stderr or (loop_error or ""), git_changes
        )
        if violation is not None:
            return violation

        report = {
            "mode": self.name,
            "task_id": task["id"],
            "attempt": task["attempt"],
            "return_code": returncode,
            "completion_error": completion_error,
            "model": model_name,
            "steps": steps,
            "tool_calls": tool_calls,
            "prompt_tokens": int(loop_result.get("prompt_tokens", 0)) if loop_result else 0,
            "completion_tokens": int(loop_result.get("completion_tokens", 0)) if loop_result else 0,
            "budget": usage,
            "stop_reason": stop_reason,
            "final_summary": completion_error if stop_reason else final_text[:4000],
            "sandbox_id": sandbox_id,
            "sandbox_image": image,
            "network_policy": net_policy,
            "rejected_paths": rejected_paths,
            "stdout": stdout,
            "stderr": stderr or (loop_error or ""),
            "changed_files": git_changes["changed_files"],
            "diff_stat": git_changes["diff_stat"],
            "diff_preview": git_changes["diff_preview"],
            "worktree": str(repo_worktree),
            "branch": branch,
            "notice": completion_error or loop_error or "直连模型执行结果已同步回独立 Git Worktree，请结合日志与差异核验。",
            "generated_at": now(),
        }
        if task.get("continuation_wave"):
            report["continuation_wave"] = int(task["continuation_wave"])
        if task.get("parent_conversation_id"):
            report["parent_conversation_id"] = task["parent_conversation_id"]

        if loop_error:
            summary = f"直连模型执行失败：{loop_error[:300]}"
        elif completion_error:
            summary = completion_error
        elif git_changes["changed_files"]:
            summary = (
                f"直连模型执行完成（{steps} 步，变更 {len(git_changes['changed_files'])} 项），"
                "已在独立 Git Worktree 等待人工审查。"
            )
        else:
            summary = f"直连模型执行结束（{steps} 步），未产生文件变更；请核对执行报告中的分析与检查结果。"
        extra_meta = {
            "worktree": str(repo_worktree),
            "branch": branch,
            "changed_files": git_changes["changed_files"],
            "sandbox_id": sandbox_id,
            "steps": steps,
            "tool_calls": tool_calls,
            "budget": usage,
            "block_reason": stop_reason or (
                "no_file_changes" if completion_error == "模型已运行，但本轮没有产生可验收的文件变更。"
                else ("max_steps_exceeded" if completion_error else None)
            ),
        }
        if returncode == 0:
            self._maybe_capture_snapshot(task, repo_worktree, git_changes, report, extra_meta)
        result = SimulatedExecutor._write_report(
            workspace,
            task,
            report,
            summary,
            extra_meta=extra_meta,
        )
        result["status"] = "blocked" if completion_error else ("ready_for_review" if returncode == 0 else "failed")
        result["error"] = completion_error or loop_error or (None if returncode == 0 else "direct_model failed")
        return result
