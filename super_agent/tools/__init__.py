"""Extensible tool system for the direct-model Worker.

Public surface:
- ``ToolContext`` / ``make_context``: task-scoped runtime environment.
- ``ToolResult``: unified tool result and model-facing serialization.
- ``BaseTool`` / ``ToolBase``: tool declaration interface.
- ``ToolRegistry`` / ``create_tool_registry``: per-task registration, filtering and dispatch.
- ``ToolDispatcher``: validation, authorization, timeout, output limit and audit.
"""
from .base import BaseTool, ToolBase, ToolCapabilities, tool_capabilities, validate_arguments, validate_tool_declaration
from .context import SandboxUnavailable, ToolContext, make_context, parse_helper_result, run_sandbox_python
from .dispatcher import ToolDispatcher
from .permissions import check_tool_access, revalidate_permissions, tool_is_visible
from .registry import ToolRegistrationError, ToolRegistry, create_tool_registry
from .result import ToolResult, bound_result, serialize_for_model

__all__ = [
    "BaseTool",
    "SandboxUnavailable",
    "ToolBase",
    "ToolCapabilities",
    "ToolContext",
    "ToolDispatcher",
    "ToolRegistrationError",
    "ToolRegistry",
    "ToolResult",
    "bound_result",
    "check_tool_access",
    "create_tool_registry",
    "make_context",
    "parse_helper_result",
    "revalidate_permissions",
    "run_sandbox_python",
    "serialize_for_model",
    "tool_capabilities",
    "tool_is_visible",
    "validate_arguments",
    "validate_tool_declaration",
]
