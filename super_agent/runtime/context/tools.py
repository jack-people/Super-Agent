"""Controlled memory/state tools registered only when JIT context is enabled.

Every tool resolves IDs through the host-side manager; no model-supplied host
path is ever opened and no authorization, acceptance or budget field is writable.
"""
from __future__ import annotations

from typing import Any

from ...application import execution_book as book
from ...tools.base import ToolBase
from ...tools.context import ToolContext
from ...tools.result import PERMISSION_DENIED, ToolResult
from .manager import ContextPolicyError, JITContextManager


def _manager(context: ToolContext) -> JITContextManager | None:
    manager = context.extras.get("jit_manager")
    return manager if isinstance(manager, JITContextManager) else None


def _scoped(context: ToolContext, manager: JITContextManager) -> ToolResult | None:
    if manager.task_id != context.task_id:
        return ToolResult.failure(PERMISSION_DENIED, "context manager belongs to another task")
    return None


class JITTool(ToolBase):
    required_permissions = frozenset({"workspace.read"})
    read_only = True
    requires_sandbox = False
    has_side_effects = False
    timeout_seconds = 15.0
    max_output_chars = 6000


class MemorySearchTool(JITTool):
    name = "memory_search"
    description = "Page through valid, task-scoped information indexes (L0). Cross-task IDs are rejected."
    parameters = {
        "type": "object", "properties": {
            "query": {"type": "string", "maxLength": 200},
            "type": {"type": "string", "maxLength": 60},
            "cursor": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        }, "required": [],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        result = manager.memory.search(
            manager.task_id, query=str(arguments.get("query") or ""),
            info_type=str(arguments.get("type") or ""),
            cursor=int(arguments.get("cursor") or 0),
            limit=int(arguments.get("limit") or 20),
        )
        return ToolResult.success(result)


class MemoryLoadTool(JITTool):
    name = "memory_load"
    description = "Load a task-scoped record at L0 index, L1 summary or L2 full text/line range."
    parameters = {
        "type": "object", "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 200},
            "version": {"type": "string", "maxLength": 80},
            "level": {"type": "string", "enum": ["L0", "L1", "L2"]},
            "start": {"type": "integer", "minimum": 1},
            "end": {"type": "integer", "minimum": 1},
        }, "required": ["id"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        result = manager.memory.load(
            manager.task_id, str(arguments["id"]), version=str(arguments.get("version") or ""),
            level=str(arguments.get("level") or "L1"),
            start=arguments.get("start"), end=arguments.get("end"),
        )
        if not result.get("ok"):
            return ToolResult.failure(str(result.get("code") or "NOT_FOUND"), str(result.get("error") or ""))
        return ToolResult.success(result, truncated=bool(result.get("truncated")))


class MemorySaveTool(JITTool):
    has_side_effects = True
    name = "memory_save"
    description = "Save an observation or inference into task memory with its source and confidence."
    parameters = {
        "type": "object", "properties": {
            "conclusion": {"type": "string", "minLength": 1, "maxLength": 8000},
            "source": {"type": "string", "maxLength": 200},
            "scope": {"type": "string", "maxLength": 200},
            "confidence": {"type": "string", "enum": ["observation", "inference"]},
        }, "required": ["conclusion", "source"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        confidence = str(arguments.get("confidence") or "inference")
        if confidence not in ("observation", "inference"):
            return ToolResult.failure("INVALID_ARGUMENTS", "confirmation is program-owned")
        source = str(arguments["source"])
        prefix = f"[{confidence}][needs_review] " if confidence == "inference" else "[observation] "
        result = manager.memory.save(
            manager.task_id, info_type="decision",
            content=prefix + str(arguments["conclusion"]),
            source_step=source, content_ref=str(arguments.get("scope") or ""),
            source_version="model", summary=str(arguments["conclusion"])[:240],
        )
        manager.add_dependency(src=str(arguments.get("scope") or "current"), dst=result["id"],
                               relation="derived_from", origin="model", reason=source)
        manager.record_conclusion_source(result["id"], str(arguments.get("scope") or ""))
        return ToolResult.success(result)


class MemoryPinTool(JITTool):
    has_side_effects = True
    name = "memory_pin"
    description = "Ask the program to keep a bounded reference resident until a given step."
    parameters = {
        "type": "object", "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 200},
            "expires_step": {"type": "string", "maxLength": 40},
            "reason": {"type": "string", "minLength": 1, "maxLength": 300},
        }, "required": ["id", "expires_step", "reason"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        state = manager.state
        result = manager.memory.pin(
            manager.task_id, str(arguments["id"]), expires_step=str(arguments["expires_step"]),
            reason=str(arguments["reason"]),
            step_id=str(state.current_step.get("id") or "S1"), turn=len(manager.metrics),
        )
        if not result.get("ok"):
            return ToolResult.failure(str(result.get("code") or "INVALID_ARGUMENTS"), str(result.get("error") or ""))
        return ToolResult.success(result)


class MemoryReleaseTool(JITTool):
    has_side_effects = True
    name = "memory_release"
    description = "Request residency release for a work-set item; original evidence is retained."
    parameters = {
        "type": "object", "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 200},
        }, "required": ["id"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        result = manager.memory.release(manager.task_id, str(arguments["id"]))
        if not result.get("ok"):
            return ToolResult.failure(str(result.get("code") or "PERMISSION_DENIED"), str(result.get("error") or ""))
        manager.builder.pressure.release(manager.task_id, str(arguments["id"]))
        return ToolResult.success(result)


class UpdateTaskStateTool(JITTool):
    has_side_effects = True
    name = "update_task_state"
    description = "Refine milestones, current step, dependencies and open issues with an expected revision."
    parameters = {
        "type": "object", "properties": {
            "expected_revision": {"type": "integer", "minimum": 1},
            "delta": {"type": "object"},
        }, "required": ["expected_revision", "delta"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        try:
            result = manager.update_state(
                dict(arguments["delta"]), expected_revision=int(arguments["expected_revision"])
            )
        except ContextPolicyError as exc:
            return ToolResult.failure("PERMISSION_DENIED", str(exc))
        if not result.get("ok"):
            return ToolResult.failure(str(result.get("error") or "VERSION_CONFLICT"),
                                      "state changed; re-read before retrying")
        return ToolResult.success(result)


class StepCompleteTool(JITTool):
    has_side_effects = True
    name = "step_complete"
    description = (
        "Request completion of the current step; the program verifies it on the current snapshot. "
        "artifact_refs lists workspace-relative file paths changed by this step (for example app.py), "
        "never tool_output-... context IDs. pending_checks lists check profile IDs returned by run_check "
        "(for example python_compile), not acceptance prose."
    )
    parameters = {
        "type": "object", "properties": {
            "step": {"type": "string", "minLength": 1, "maxLength": 80},
            "revision": {"type": "integer", "minimum": 1},
            "artifact_refs": {
                "type": "array",
                "description": "Workspace-relative file paths claimed by this step (for example app.py); not tool_output IDs.",
                "items": {"type": "string", "maxLength": 200}, "maxItems": 30,
            },
            "pending_checks": {
                "type": "array",
                "description": "Check profile IDs such as python_compile or python_unittest; empty when no extra check is required.",
                "items": {"type": "string", "maxLength": 120}, "maxItems": 20,
            },
        }, "required": ["step", "revision"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        result = manager.step_complete(
            step_id=str(arguments["step"]), revision=int(arguments["revision"]),
            artifact_refs=[str(x) for x in arguments.get("artifact_refs") or []],
            pending_checks=[str(x) for x in arguments.get("pending_checks") or []],
        )
        if not result.get("ok"):
            return ToolResult.failure(
                str(result.get("error") or "STEP_MISMATCH"),
                f"current step: {result.get('current', state_hint(context))}",
            )
        return ToolResult.success(result)


class PlanReadTool(JITTool):
    name = "plan_read"
    description = (
        "Read the owning task's approved execution book by section and exact IDs "
        "(overview, requirements, criteria, steps, cases). Task and version are host-injected."
    )
    parameters = {
        "type": "object", "properties": {
            "section": {"type": "string",
                        "enum": ["overview", "requirements", "criteria", "steps", "cases"]},
            "ids": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 40},
            "cursor": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        }, "required": ["section"],
    }

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        manager = _manager(context)
        if manager is None:
            return ToolResult.failure(PERMISSION_DENIED, "JIT context is disabled for this task")
        denied = _scoped(context, manager)
        if denied:
            return denied
        ids = arguments.get("ids")
        if ids is not None and (not isinstance(ids, list)
                                or any(not isinstance(item, str) for item in ids)):
            return ToolResult.failure("INVALID_ARGUMENTS", "ids must be a list of strings")
        result = manager.plan_read(
            str(arguments.get("section") or ""), ids=ids,
            cursor=arguments.get("cursor") if arguments.get("cursor") is not None else 0,
            limit=arguments.get("limit") if arguments.get("limit") is not None else 5,
        )
        if not result.get("ok"):
            return ToolResult.failure(str(result.get("code") or "NOT_FOUND"),
                                      str(result.get("error") or ""))
        return ToolResult.success({k: v for k, v in result.items() if k != "ok"})


def state_hint(context: ToolContext) -> str:
    manager = _manager(context)
    if manager is None:
        return "unknown"
    try:
        return str(manager.state.current_step.get("id") or "")
    except Exception:
        return "unknown"


ALL_CONTEXT_TOOLS = (
    MemorySearchTool(), MemoryLoadTool(), MemorySaveTool(), MemoryPinTool(),
    MemoryReleaseTool(), UpdateTaskStateTool(), StepCompleteTool(), PlanReadTool(),
)


def register_context_tools(registry: Any, *, manager: JITContextManager, context: ToolContext) -> None:
    """Register the controlled tools into an existing task-level registry."""
    for tool in ALL_CONTEXT_TOOLS:
        if isinstance(tool, PlanReadTool) and (manager.state.workflow or {}).get("schema_version") != book.SCHEMA_VERSION:
            continue
        if registry.get_tool(tool.name) is None:
            registry.register(tool)
    context.extras["jit_manager"] = manager
