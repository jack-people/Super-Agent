"""Direct-model Execution Adapter (executor_mode="direct_model").

The Worker calls an OpenAI-compatible model API directly with tool calling and
executes every tool inside an OpenSandbox container that holds the isolated Git
worktree. No external coding CLI (Aider, agy) is involved.

Boundaries preserved from OpenSandboxExecutor:
- isolated Git worktree branch `sa/<id>-...`; changes stay uncommitted for review;
- container env only forwards `executor_env_passthrough`; LLM API key stays on the host;
- Mandate enforcement: tools are filtered by the task permissions, every call is
  re-authorized by the dispatcher, and any unauthorized write is rolled back after the run;
- changes are read back through the same path-traversal guards and snapshotted.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.mandates import verify_mandate
from ..tools.builtin.artifacts import close_artifacts
from ..tools.cli.testing import snapshot, decode_files
from ..tools.mcp.adapter import register_mcp
from ..tools import create_tool_registry, make_context, serialize_for_model
from .executors import SimulatedExecutor
from .model_worker import (
    ModelOutputTruncated,
    ModelWorkerError,
    OpenAICompatibleChatClient,
    is_side_effect_tool,
    run_tool_loop,
)
from .opensandbox_executor import OpenSandboxExecutor
from .worker_budget import WorkerBudget
from .context.config import settings_from_config
from .context.manager import JITContextManager
from .context.storage import ContextStore
from .context.tools import register_context_tools

_STOP_REASONS = {
    "task_tokens": "本任务剩余 Token 额度不足以预留下一次请求",
    "task_usd": "本任务剩余费用额度不足以预留下一次请求",
    "daily_usd": "今日 Worker 共享费用额度不足以预留下一次请求",
    "repeated_tools": "连续多轮工具调用及结果完全相同",
    "stalled_tools": "连续多轮所有工具均失败",
}

_PROMPT_HEADER = (
    "You are the execution worker of an autonomous coding system. You work inside an isolated Linux container; "
    "the repository checkout is at /workspace and every tool path is relative to /workspace."
)

_PROMPT_WRITABLE_RULES = (
    "Rules:\n"
    "- Use the tools to inspect the repository, make the smallest correct change, and verify it before finishing.\n"
    "- Do not guess file contents: read files before editing them. Keep the existing style.\n"
    "- Stay inside /workspace; never touch paths outside it.\n"
    "- Never commit, push, merge, deploy, or change permissions; leave changes uncommitted for human review.\n"
    "- Do not access credentials or secrets. If external publication is unavailable or unspecified, complete the "
    "local implementation, include run/verification instructions, and leave deployment pending.\n"
    "- Verify your change by running the relevant tests or commands. If a check fails, fix the cause and re-run, "
    "within a bounded number of attempts.\n"
    "- When finished, stop calling tools and reply with a concise final summary: changed files, exact verification "
    "commands and their results, and any remaining issues or pending steps."
)

_PROMPT_READONLY_RULES = (
    "MANDATE RESTRICTION: workspace.write is NOT granted (READ-ONLY). You may only use the read-only tools listed "
    "above. Do NOT change files or run arbitrary commands. Use run_check on a disposable copy only when listed.\n"
    "Inspect the codebase and reply with a clear diagnosis and evidence report: cite file paths and line numbers, "
    "state what you verified, and list concrete recommended changes."
)


def _build_system_prompt(tools: list[dict[str, Any]], *, writable: bool) -> str:
    """Generate the system prompt from the tools actually available to this task."""
    lines = [_PROMPT_HEADER, "", "Available tools:"]
    for spec in tools:
        function = spec.get("function") if isinstance(spec, dict) else None
        if not isinstance(function, dict):
            continue
        lines.append(f"- {function.get('name')}")
    lines.append("")
    lines.append(_PROMPT_WRITABLE_RULES if writable else _PROMPT_READONLY_RULES)
    return "\n".join(lines)


class DirectModelExecutor(OpenSandboxExecutor):
    """Calls the worker model API directly and runs its tools inside OpenSandbox."""

    name = "direct_model"

    def __init__(self, config, client=None, chat_client=None, context_store: ContextStore | None = None):
        super().__init__(config, client=client)
        self.context_store = context_store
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

    def _permission_verifier(self, task, permissions):
        """Re-validate the task Mandate on every tool call (scope, expiry, grants)."""
        task_permissions = tuple(permissions)
        repository = task.get("repository") or self.config.repository

        def verify():
            mandate = task.get("mandate")
            if isinstance(mandate, dict):
                check = verify_mandate(
                    mandate,
                    repository=repository,
                    executor_mode=self.config.executor_mode,
                )
                if not check.valid:
                    return False, check.reason, frozenset()
                return True, "", frozenset(check.permissions)
            return True, "", frozenset(task_permissions)

        return verify

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        perms = self._effective_permissions(task)
        budget = None
        if self.config.executor_task_tokens or self.config.executor_task_usd or self.config.executor_daily_usd:
            # Workers allocate <state>/workspaces/<task>/<attempt> across retries and continuations.
            ledger = getattr(self, "budget_path", workspace.parent / "worker-budget.sqlite")
            budget = WorkerBudget(ledger, task["id"], self.config)
        writable = "workspace.write" in perms
        jit_enabled = bool(getattr(self.config, "context_management_enabled", False))
        jit_manager = None
        if jit_enabled:
            state_dir = workspace.parent.parent
            store = self.context_store
            if store is None:
                raise RuntimeError("context_management_enabled requires an injected context store")
            legacy_file = state_dir / "jit-context.sqlite"
            if legacy_file.exists():
                store.import_legacy_sqlite(legacy_file)
            owner = str(task.get("assignment_id") or f"{task['id']}:{task.get('attempt', 0)}")
            jit_manager = JITContextManager(
                store, settings_from_config(self.config),
                task_id=task["id"], owner=owner,
                project=task.get("repository") or self.config.repository,
            )
            resumed = jit_manager.resume()
            if resumed.get("status") not in ("resumed", "needs_verification"):
                wave = int(task.get("continuation_wave") or 0)
                jit_manager.start_task(
                    task_id=task["id"], goal=str(task.get("title") or task.get("text") or ""),
                    constraints=[f"mandate={','.join(sorted(perms))}", "no commit/push/deploy"],
                    acceptance=[str(x) for x in (task.get("acceptance") or [])],
                    user_prompt=str(task.get("text") or ""),
                    instruction_event_id=f"task:{task['id']}:attempt:{task.get('attempt', 0)}:wave:{wave}",
                    first_step={"id": "S1", "objective": str(task.get("title") or task.get("text") or ""),
                                "requires": [], "checks": []},
                    budget_ref=str(ledger) if budget else "",
                )
        repo_worktree, branch = self._prepare_worktree(task, workspace)
        user_prompt = self._build_prompt(task, workspace=workspace)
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
        jit_completion: dict[str, Any] | None = None
        context = None
        verification = None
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

            # Fresh task-scoped registry and context: no tool state is shared across tasks.
            registry = create_tool_registry()
            context = make_context(
                task_id=task["id"],
                assignment_id=str(task.get("assignment_id") or ""),
                sandbox_id=sandbox_id,
                sandbox_client=self.client,
                permissions=perms,
                deadline=deadline,
                cancelled=cancelled,
                heartbeat=heartbeat,
                baseline_files=upload_bundle,
                extras={"check_image": image},
                mandate=task.get("mandate") if isinstance(task.get("mandate"), dict) else None,
                repository=task.get("repository") or self.config.repository,
                executor_mode=self.config.executor_mode,
                permission_verifier=self._permission_verifier(task, perms),
            )
            register_mcp(registry, self.config, context)
            if jit_manager is not None:
                register_context_tools(registry, manager=jit_manager, context=context)
            tools = registry.get_tool_schemas(context)
            system_prompt = _build_system_prompt(tools, writable=writable)

            def execute_tool(name: str, args: dict[str, Any]) -> str:
                if context.extras.get("unsafe_patch") or context.extras.get("patch_timeout"):
                    raise RuntimeError("Unsafe patch state; no further tools allowed")
                if jit_manager is not None and is_side_effect_tool(name):
                    context.extras.pop("verification", None)
                return serialize_for_model(registry.execute(name, args, context))

            def snapshot_in_sandbox() -> str:
                return snapshot(decode_files(self.client.download_changes(sandbox_id)))

            def verify_step(request: dict[str, Any]) -> dict[str, Any]:
                files = decode_files(self.client.download_changes(sandbox_id))
                current_snapshot = snapshot(files)
                evidence = dict(context.extras.get("verification") or {})
                missing = [str(ref) for ref in (request.get("artifact_refs") or [])
                           if str(ref) not in files and not any(path.endswith("/" + str(ref)) for path in files)]
                if missing:
                    evidence = {"status": "not_verified", "reason": "missing artifact refs: " + ",".join(missing)}
                elif not evidence:
                    if jit_manager.state.readonly and not (request.get("pending_checks") or []):
                        evidence = {"status": "not_applicable",
                                    "reason": "read-only analysis with bounded source evidence",
                                    "profile": "program_decision"}
                    else:
                        evidence = {"status": "not_verified", "reason": "no program check evidence"}
                evidence["snapshot_sha256"] = current_snapshot
                context.extras.pop("verification", None)
                return evidence

            def gate_in_sandbox() -> dict[str, Any]:
                current_snapshot = snapshot_in_sandbox()
                gate = jit_manager.final_gate(snapshot_sha256=current_snapshot)
                context.extras["final_gate"] = gate
                return gate

            def deliver_inbox() -> list[dict[str, Any]]:
                if poll_inbox is None or jit_manager is None:
                    return []
                fresh = list(poll_inbox() or [])
                for item in fresh:
                    text = str(item.get("text") or item.get("message") or item.get("content") or "")
                    if not text:
                        continue
                    jit_manager.append_instruction(
                        event_id=f"inbox:{task['id']}:{item.get('seq') or item.get('id')}",
                        text=text, author=str(item.get("actor") or "user"),
                        supersedes=str(item.get("supersedes") or ""),
                    )
                return fresh

            with self._command_heartbeat(heartbeat):
                try:
                    loop_result = run_tool_loop(
                        client=self.chat_client,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        tools=tools,
                        execute_tool=execute_tool,
                        max_steps=max_steps,
                        budget=budget,
                        repeat_limit=self.config.executor_repeat_limit,
                        stall_limit=self.config.executor_stall_limit,
                        deadline=deadline,
                        heartbeat=heartbeat,
                        cancelled=cancelled,
                        log=log,
                        context_manager=jit_manager,
                        verify_step=verify_step if jit_manager is not None else None,
                        final_gate=gate_in_sandbox if jit_manager is not None else None,
                        poll_inbox=deliver_inbox,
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
            if context.extras.get("unsafe_patch") or context.extras.get("patch_timeout"):
                raise RuntimeError("Patch state uncertain; refusing to import this sandbox")
            changes = self.client.download_changes(sandbox_id)
            files = decode_files(changes)
            removed = context.extras.get("deleted_paths", set()).difference(files)
            if removed:
                from ..tools.permissions import revalidate_permissions
                if "workspace.delete" not in revalidate_permissions(context)[0]:
                    raise PermissionError("Deletion grant expired")
                changes["deleted"] = sorted(removed.intersection(upload_bundle))
            verification = context.extras.get("verification")
            if verification and verification["snapshot_sha256"] != snapshot(files):
                verification = None
            rejected_paths = self._apply_sandbox_changes(repo_worktree, changes)
            if verification and (rejected_paths or snapshot(self._collect_upload_files(repo_worktree)) != verification["snapshot_sha256"]):
                verification = None
        finally:
            if context is not None:
                close_artifacts(context)
            try:
                self.client.delete_sandbox(sandbox_id)
            except Exception:
                pass

        delivery_gate: dict[str, Any] | None = None
        if jit_manager is not None:
            final_snapshot = snapshot(self._collect_upload_files(repo_worktree))
            if jit_manager.pending_completion:
                # Defensive fallback: the loop normally finalizes while the sandbox is live.
                jit_completion = jit_manager.finalize_step(
                    verification=verification or {"status": "not_verified",
                                                  "reason": "completion request was not settled in-loop"},
                    snapshot_sha256=final_snapshot,
                )
            delivery_gate = (context.extras.get("final_gate") if context is not None else None)
            if not delivery_gate or delivery_gate.get("snapshot_sha256") != final_snapshot:
                delivery_gate = jit_manager.final_gate(snapshot_sha256=final_snapshot)
            jit_manager.save_checkpoint(
                snapshot_sha256=final_snapshot, snapshot_ref=f"worktree:{branch}",
                evidence=[verification or {"status": "not_verified"}],
                pending=[{"status": "confirmed" if delivery_gate.get("ok") else "unverified",
                          "result": delivery_gate}],
            )
            if delivery_gate.get("ok") and loop_result and loop_result.get("final_text"):
                jit_manager.submit_candidate(
                    title=str(task.get("title") or "worker result")[:200],
                    content=str(loop_result["final_text"])[:4000],
                    source_version=final_snapshot[:12],
                    evidence_refs=[f"worktree:{branch}", f"snapshot:{final_snapshot[:12]}"],
                )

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
        if delivery_gate is not None and not delivery_gate.get("ok") and not stop_reason:
            stop_reason = f"final_gate: {delivery_gate.get('reason') or delivery_gate.get('status')}"
        if loop_error:
            returncode = 1
            completion_error = None
        else:
            returncode = 0
            completion_error = None
            if stop_reason:
                reason = _STOP_REASONS.get(stop_reason, stop_reason)
                completion_error = (
                    f"{reason}。已停止并回收本轮成果，"
                    f"完成 {steps} 轮，调用工具 {tool_calls} 次，变更 {len(git_changes['changed_files'])} 个文件，尚未验收。"
                )
            elif loop_result is not None and loop_result.get("status") == "max_steps":
                completion_error = f"达到最大步数上限（{max_steps} 步）仍未给出最终总结。"
            elif writable and not git_changes["changed_files"] and not (
                jit_manager is not None and jit_manager.state.readonly
            ):
                completion_error = "模型已运行，但本轮没有产生可验收的文件变更。"

        violation = self._enforce_mandate_after_run(
            task, workspace, repo_worktree, branch, returncode, stdout, stderr or (loop_error or ""), git_changes
        )
        if violation is not None:
            return violation

        report = {
            "mode": self.name,
            "verification": verification or {"status": "not_verified"},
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
            "context_management": jit_enabled,
            "context": jit_manager.snapshot() if jit_manager else None,
            "context_metrics": list((loop_result or {}).get("context_metrics") or []),
            "context_tool_pairing": (loop_result or {}).get("tool_pairing"),
            "context_completion": jit_completion,
            "context_step_transitions": list((loop_result or {}).get("step_transitions") or []),
            "business_steps": list((loop_result or {}).get("business_steps") or []),
            "current_step": dict((loop_result or {}).get("current_step") or {}),
            "task_finished": bool((loop_result or {}).get("task_finished")),
            "final_gate": delivery_gate,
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
            "verification": report["verification"],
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
