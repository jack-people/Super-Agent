"""Tool dispatcher: lookup, argument validation, authorization, timeout, audit."""
from __future__ import annotations

from contextlib import nullcontext
import logging
import threading
import time
from uuid import uuid4
from typing import Any

from .builtin.artifacts import archive, cached_execute
from .base import validate_arguments
from .context import ToolContext
from ..infrastructure import capture, execution_lease
from .permissions import check_tool_access
from .result import (
    CANCELLED,
    FILE_NOT_FOUND,
    INTERNAL_ERROR,
    INVALID_ARGUMENTS,
    PERMISSION_DENIED,
    TIMEOUT,
    TOOL_NOT_FOUND,
    ToolResult,
    bound_result,
)

_LOGGER = logging.getLogger("super_agent.tools")


class ToolDispatcher:
    def __init__(self, *, clock=time.monotonic, logger: logging.Logger | None = None, audit_limit: int = 500):
        self.clock = clock
        self.logger = logger or _LOGGER
        self.audit_limit = audit_limit
        self.audit: list[dict[str, Any]] = []

    def execute(self, registry, name: str, arguments: object, context: ToolContext) -> ToolResult:
        started = self.clock()
        tool = registry.get_tool(name)
        if tool is None:
            return self._finish(
                context, name, started,
                ToolResult.failure(TOOL_NOT_FOUND, f"unknown tool: {name}"),
                output_chars=0,
            )
        error = validate_arguments(tool.parameters, arguments)
        if error:
            return self._finish(
                context, name, started,
                ToolResult.failure(INVALID_ARGUMENTS, error),
                output_chars=0,
            )
        allowed, reason = check_tool_access(tool, context)
        if not allowed:
            return self._finish(
                context, name, started,
                ToolResult.failure(PERMISSION_DENIED, reason or "permission denied"),
                output_chars=0,
            )
        if context.is_cancelled():
            return self._finish(
                context, name, started,
                ToolResult.failure(CANCELLED, "task was cancelled"),
                output_chars=0,
            )
        remaining = context.remaining_seconds()
        if remaining <= 0:
            return self._finish(
                context, name, started,
                ToolResult.failure(TIMEOUT, "task deadline exceeded"),
                output_chars=0,
            )
        hooks = context.extras.get("hooks")
        if hooks:
            uid = uuid4().hex
            try:
                denied = hooks.before(uid, name)
            except Exception:
                denied = True
            if denied or context.remaining_seconds() <= 0 or context.is_cancelled():
                return self._finish(context, name, started,
                                    ToolResult.failure(PERMISSION_DENIED, "Hook 拦截或前置检查未完成。"),
                                    output_chars=0)
            remaining = context.remaining_seconds()
        timeout = min(float(tool.timeout_seconds), remaining)
        dispatch = capture.authorized(name, arguments, context.permissions)
        result, exc, timed_out = self._run_with_timeout(cached_execute, (context, tool, arguments), timeout)
        if name == "apply_patch" and timed_out:
            context.extras["patch_timeout"] = True
        if timed_out:
            result = ToolResult.failure(TIMEOUT, f"tool {name} exceeded timeout of {timeout:.1f}s")
        elif exc is not None:
            result = self._map_exception(exc)
        elif not isinstance(result, ToolResult):
            result = ToolResult.failure(INTERNAL_ERROR, f"tool {name} returned an invalid result")
        else:
            # Tool may have finished after the deadline/cancel; surface that deterministically.
            if context.is_cancelled():
                result = ToolResult.failure(CANCELLED, "task was cancelled")
            elif context.remaining_seconds() < 0:
                result = ToolResult.failure(TIMEOUT, "task deadline exceeded during tool execution")
        result.duration_ms = int(round((self.clock() - started) * 1000))
        if name != "read_artifact" and not result.artifact_id and self._output_size(result) > tool.max_output_chars:
            from .result import serialize_for_model
            result.artifact_id = archive(context, serialize_for_model(result), tool.required_permissions)
        if hooks:
            try:
                hooks.after(uid, name, result)
            except Exception:
                self.logger.warning("PostToolUse observation unavailable")
        capture.returned(dispatch, result)
        bounded = bound_result(result, tool.max_output_chars)
        bounded.duration_ms = result.duration_ms
        return self._finish(context, name, started, bounded, output_chars=self._output_size(bounded))

    @staticmethod
    def _run_with_timeout(fn, args, timeout: float):
        box: dict[str, Any] = {}
        # Carry this dispatch's live lease, not the caller's transaction.
        # Cancellation and publication still recheck the database deadline.
        lease = execution_lease.current()

        def target() -> None:
            try:
                with lease.bind() if lease is not None else nullcontext():
                    box["result"] = fn(*args)
            except BaseException as exc:  # noqa: BLE001 - converted to ToolResult
                box["error"] = exc

        thread = threading.Thread(target=target, name="sa-tool-call", daemon=True)
        thread.start()
        thread.join(max(0.001, timeout))
        if thread.is_alive():
            return None, None, True
        return box.get("result"), box.get("error"), False

    @staticmethod
    def _map_exception(exc: BaseException) -> ToolResult:
        if isinstance(exc, PermissionError):
            return ToolResult.failure(PERMISSION_DENIED, str(exc) or "permission denied")
        if isinstance(exc, (TimeoutError,)):
            return ToolResult.failure(TIMEOUT, str(exc) or "tool timed out")
        if type(exc).__name__ == "TimeoutExpired":
            return ToolResult.failure(TIMEOUT, str(exc) or "tool timed out")
        if isinstance(exc, FileNotFoundError):
            return ToolResult.failure(FILE_NOT_FOUND, str(exc) or "file not found")
        if isinstance(exc, ValueError):
            return ToolResult.failure(INVALID_ARGUMENTS, str(exc))
        return ToolResult.failure(INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _output_size(result: ToolResult) -> int:
        from .result import serialize_for_model

        return len(serialize_for_model(result))

    def _finish(self, context: ToolContext, name: str, started: float, result: ToolResult, *, output_chars: int) -> ToolResult:
        duration_ms = int(round((self.clock() - started) * 1000))
        if not result.duration_ms:
            result.duration_ms = duration_ms
        entry = {
            "tool": name,
            "task_id": context.task_id,
            "ok": result.ok,
            "code": result.code,
            "duration_ms": result.duration_ms,
            "output_chars": output_chars,
        }
        self.audit.append(entry)
        if len(self.audit) > self.audit_limit:
            del self.audit[: len(self.audit) - self.audit_limit]
        # Only metadata is logged: no file contents, environment values, or model reasoning.
        self.logger.info(
            "tool=%s task=%s ok=%s code=%s duration_ms=%d output_chars=%d",
            name, context.task_id, result.ok, result.code, result.duration_ms, output_chars,
        )
        return result
