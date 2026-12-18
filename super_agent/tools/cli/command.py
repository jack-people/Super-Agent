"""run_command: execute an argv array directly inside the sandbox (no shell)."""
from __future__ import annotations

from ..builtin.artifacts import archive
from ..base import ToolBase
from ..builtin.filesystem import truncate_middle
from ..context import ToolContext
from ..result import CANCELLED, COMMAND_FAILED, INTERNAL_ERROR, INVALID_ARGUMENTS, TIMEOUT, ToolResult

MAX_ARGV_ITEMS = 40
MAX_ARGV_CHARS = 1_000
DEFAULT_TIMEOUT = 60.0
MAX_COMMAND_TIMEOUT = 120.0
STREAM_CHARS = 2_400


class RunCommandTool(ToolBase):
    name = "run_command"
    description = (
        "Run a command directly (argv list, no shell) in the workspace root. "
        "Use to run tests, builds, or inspections and read their output."
    )
    parameters = {
        "type": "object",
        "properties": {
            "argv": {
                "type": "array",
                "description": "Command and arguments, e.g. [\"python3\", \"-m\", \"unittest\"].",
                "minItems": 1,
                "maxItems": MAX_ARGV_ITEMS,
                "items": {"type": "string", "minLength": 1, "maxLength": MAX_ARGV_CHARS},
            },
            "timeout_seconds": {
                "type": "integer",
                "description": "Optional timeout in seconds (default 60, effective max 120 and limited by remaining task time).",
                "minimum": 1,
                "maximum": 3600,
            },
        },
        "required": ["argv"],
    }
    # Splitting the old combined write+command grant: arbitrary commands need an
    # explicit commands.run permission, and the task must still be allowed to
    # modify the workspace because read-only execution cannot be enforced.
    required_permissions = frozenset({"commands.run", "workspace.write"})
    timeout_seconds = MAX_COMMAND_TIMEOUT + 5.0
    max_output_chars = 6_000
    read_only = False
    requires_sandbox = True
    has_side_effects = True

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        argv = arguments.get("argv")
        if not isinstance(argv, list) or not argv or len(argv) > MAX_ARGV_ITEMS:
            return ToolResult.failure(INVALID_ARGUMENTS, "argv must be a non-empty list of strings")
        for item in argv:
            if not isinstance(item, str) or not item or len(item) > MAX_ARGV_CHARS or "\x00" in item:
                return ToolResult.failure(INVALID_ARGUMENTS, "argv items must be non-empty strings without NUL bytes")
        requested = arguments.get("timeout_seconds", DEFAULT_TIMEOUT)
        if type(requested) is bool or not isinstance(requested, (int, float)) or requested <= 0:
            return ToolResult.failure(INVALID_ARGUMENTS, "timeout_seconds must be a positive number")
        if context.is_cancelled():
            return ToolResult.failure(CANCELLED, "task was cancelled")
        remaining = context.remaining_seconds()
        if remaining <= 0:
            return ToolResult.failure(TIMEOUT, "task deadline exceeded")
        # Reserve a small margin so the tool returns before the dispatcher timeout.
        effective = min(float(requested), MAX_COMMAND_TIMEOUT, max(0.1, remaining - 0.25))
        try:
            sandbox_id, client = context.require_sandbox()
            res = client.run_command(
                sandbox_id, list(argv), context.workspace_root, effective
            )
        except Exception as exc:  # noqa: BLE001 - normalized into ToolResult
            name = type(exc).__name__
            if name == "SandboxInvalid":
                return ToolResult.failure(INTERNAL_ERROR, f"sandbox instance invalid: {exc}")
            if isinstance(exc, TimeoutError) or name == "TimeoutExpired":
                return ToolResult.failure(TIMEOUT, f"command timed out after {effective:.1f}s")
            return ToolResult.failure(COMMAND_FAILED, f"command failed to start: {name}: {exc}")
        if context.is_cancelled():
            return ToolResult.failure(CANCELLED, "task was cancelled")
        exit_code = int(res.get("exit_code", 0) or 0)
        stdout, cut_out = truncate_middle(str(res.get("stdout") or ""), STREAM_CHARS)
        stderr, cut_err = truncate_middle(str(res.get("stderr") or ""), STREAM_CHARS)
        truncated = cut_out or cut_err
        artifact = None
        if truncated:
            full = str(res.get("stdout") or "") + "\n--- stderr ---\n" + str(res.get("stderr") or "")
            artifact = archive(context, full, self.required_permissions)
        data = {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "timeout_seconds": round(effective, 3),
        }
        if exit_code != 0:
            return ToolResult.failure(
                COMMAND_FAILED,
                f"command exited with code {exit_code}",
                data=data,
                truncated=truncated, artifact_id=artifact,
            )
        return ToolResult.success(data, truncated=truncated, artifact_id=artifact)
