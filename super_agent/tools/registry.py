"""Per-task tool registry: registration, schema filtering and dispatch entry."""
from __future__ import annotations

from .base import BaseTool, ToolBase, validate_tool_declaration
from .context import ToolContext
from .permissions import tool_is_visible
from .result import ToolResult


class ToolRegistrationError(ValueError):
    """A tool declaration is invalid or conflicts with an existing registration."""


class ToolRegistry:
    def __init__(self, dispatcher=None):
        self._tools: dict[str, BaseTool] = {}
        if dispatcher is None:
            from .dispatcher import ToolDispatcher

            dispatcher = ToolDispatcher()
        self.dispatcher = dispatcher

    def register(self, tool: BaseTool) -> None:
        error = validate_tool_declaration(tool)
        if error:
            raise ToolRegistrationError(error)
        name = tool.name
        if name in self._tools:
            raise ToolRegistrationError(f"duplicate tool registration: {name}")
        self._tools[name] = tool

    def unregister(self, name: str) -> None:
        if name not in self._tools:
            raise KeyError(name)
        del self._tools[name]

    def get_tool(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def list_tools(self) -> list[BaseTool]:
        return list(self._tools.values())

    def get_available_tools(self, context: ToolContext) -> list[BaseTool]:
        return [tool for tool in self._tools.values() if tool_is_visible(tool, context.permissions)]

    def get_tool_schemas(self, context: ToolContext) -> list[dict]:
        return [tool.get_schema() for tool in self.get_available_tools(context)]

    def execute(self, name: str, arguments: dict, context: ToolContext) -> ToolResult:
        return self.dispatcher.execute(self, name, arguments, context)


def create_tool_registry(*, include_builtin: bool = True, dispatcher=None) -> ToolRegistry:
    """Build a fresh task-level registry with the built-in tools registered."""
    registry = ToolRegistry(dispatcher=dispatcher)
    if include_builtin:
        from .builtin import register_builtin_tools

        register_builtin_tools(registry)
    return registry


__all__ = [
    "BaseTool",
    "ToolBase",
    "ToolRegistry",
    "ToolRegistrationError",
    "create_tool_registry",
]
