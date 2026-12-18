"""Task-scoped execution context for tools.

Every task attempt builds its own context: task identifiers, sandbox client,
permissions, deadline, cancellation callback, heartbeat callback, baseline
files and per-task cache.  A context is never serialized to the model; tools
only receive it on the host side.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
import uuid
from typing import Any, Callable, Mapping


class SandboxUnavailable(RuntimeError):
    """The task's main sandbox is not available for this tool call."""


@dataclass(frozen=True)
class ToolContext:
    task_id: str
    assignment_id: str
    sandbox_id: str
    sandbox_client: object
    permissions: frozenset[str]
    deadline: float
    cancelled: Callable[[], bool]
    heartbeat: Callable[..., None]
    # Controlled extras used by built-in tools.  All task-scoped.
    workspace_root: str = "/workspace"
    baseline_files: Mapping[str, bytes] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)
    mandate: dict | None = None
    repository: str = ""
    executor_mode: str = "direct_model"
    permission_verifier: Callable[[], tuple[bool, str, frozenset[str]]] | None = None
    # Optional resolver returning a ready generation-bound handle. When present,
    # tools obtain the current sandbox id from it on demand (lazy start) instead
    # of assuming a pre-created instance. An empty sandbox_id without a resolver
    # is never treated as ready.
    sandbox_provider: Callable[[], Any] | None = None

    def require_sandbox(self) -> tuple[str, object]:
        """Return ``(sandbox_id, client)`` for the current generation.

        Raises :class:`SandboxUnavailable` when the main sandbox has not been
        prepared and no resolver is attached, so tools cannot run against an
        empty id or a fake client.
        """
        if self.sandbox_provider is not None:
            try:
                handle = self.sandbox_provider()
            except Exception as exc:  # noqa: BLE001 - normalized for the tool dispatcher
                raise SandboxUnavailable(
                    f"sandbox preparation failed: {type(exc).__name__}: {exc}") from exc
            sandbox_id = str(getattr(handle, "sandbox_id", "") or "")
            if not sandbox_id:
                raise SandboxUnavailable("sandbox handle is not ready")
            return sandbox_id, self.sandbox_client
        if not self.sandbox_id or self.sandbox_client is None:
            raise SandboxUnavailable("sandbox is not ready")
        return self.sandbox_id, self.sandbox_client

    def is_cancelled(self) -> bool:
        try:
            return bool(self.cancelled())
        except Exception:
            return True

    def remaining_seconds(self) -> float:
        return self.deadline - time.monotonic()

    def heartbeat_safe(self, **kwargs: Any) -> None:
        try:
            self.heartbeat(**kwargs)
        except TypeError:
            try:
                self.heartbeat()
            except Exception:
                pass
        except Exception:
            pass

    def invalidate(self, path: str | None = None) -> None:
        """Drop cached task data related to a changed path (or all entries)."""
        if path is None:
            self.cache.clear()
            return
        normalized = path.replace("\\", "/")
        for key in list(self.cache.keys()):
            if isinstance(key, str) and (key == normalized or normalized in key or key.endswith(":" + normalized)):
                self.cache.pop(key, None)
        # Bump a generation counter so coarse-grained caches can detect invalidation.
        self.cache["generation"] = int(self.cache.get("generation", 0)) + 1


def make_context(
    *,
    task_id: str,
    sandbox_id: str = "",
    sandbox_client: object = None,
    permissions,
    deadline: float,
    cancelled: Callable[[], bool],
    heartbeat: Callable[..., None],
    assignment_id: str = "",
    sandbox_provider: Callable[[], Any] | None = None,
    **extras: Any,
) -> ToolContext:
    return ToolContext(
        task_id=task_id,
        assignment_id=assignment_id,
        sandbox_id=sandbox_id,
        sandbox_client=sandbox_client,
        sandbox_provider=sandbox_provider,
        permissions=frozenset(permissions),
        deadline=deadline,
        cancelled=cancelled,
        heartbeat=heartbeat,
        **extras,
    )


def run_sandbox_python(context: ToolContext, script: str, args: list[str] | None = None, timeout: float = 30.0) -> dict:
    """Run an isolated helper script inside the task's sandbox.

    Falls back from ``python3`` to ``python`` once per task.  All paths and
    arguments come from validated tool input; the host never executes the
    model-supplied path or command directly.
    """
    sandbox_id, client = context.require_sandbox()
    argv_args = list(args or [])
    python = str(context.extras.get("sandbox_python") or "python3")
    timeout = max(0.5, min(float(timeout), max(0.5, context.remaining_seconds())))
    result = client.run_command(
        sandbox_id, [python, "-I", "-S", "-c", script, *argv_args], context.workspace_root, timeout
    )
    exit_code = int(result.get("exit_code", 0) or 0)
    stderr = str(result.get("stderr") or "")
    if exit_code == 127 or (exit_code != 0 and "not found" in stderr.lower() and python == "python3"):
        retry = client.run_command(
            sandbox_id, ["python", "-I", "-S", "-c", script, *argv_args], context.workspace_root, timeout
        )
        if int(retry.get("exit_code", 0) or 0) == 0:
            context.extras["sandbox_python"] = "python"
            return retry
    return result


def parse_helper_result(result: dict) -> tuple[dict | None, str]:
    """Parse JSON printed by a sandbox helper; return (payload, error_message)."""
    exit_code = int(result.get("exit_code", 0) or 0)
    stdout = str(result.get("stdout") or "").strip()
    stderr = str(result.get("stderr") or "").strip()
    if not stdout:
        return None, stderr or f"helper exited with code {exit_code}"
    try:
        parsed = json.loads(stdout)
    except ValueError:
        return None, stderr or "helper returned invalid JSON"
    if not isinstance(parsed, dict):
        return None, stderr or "helper returned a non-object JSON payload"
    if exit_code != 0 and "ok" not in parsed:
        return None, stderr or f"helper exited with code {exit_code}"
    return parsed, ""


def upload_helper_request(context: ToolContext, payload: dict | list, *, prefix: str) -> str:
    """Upload a bounded JSON request file inside the sandbox for large arguments.

    Returns the relative path used.  The helper script is responsible for
    deleting it in a ``finally`` block so it never leaks into task changes.
    """
    name = f".sa-{prefix}-{uuid.uuid4().hex}.json"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sandbox_id, client = context.require_sandbox()
    client.upload_files(sandbox_id, {name: data})
    return name
