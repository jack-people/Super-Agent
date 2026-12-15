"""Built-in tools registered for direct-model tasks."""
from __future__ import annotations

from .diff import GetDiffTool
from .editor import EditFileTool
from .filesystem import ListFilesTool, ReadFileTool, WriteFileTool
from .search import SearchTextTool
from ..cli.command import RunCommandTool


def builtin_tools() -> list:
    return [
        ListFilesTool(),
        ReadFileTool(),
        SearchTextTool(),
        WriteFileTool(),
        EditFileTool(),
        GetDiffTool(),
        RunCommandTool(),
    ]


def register_builtin_tools(registry) -> None:
    for tool in builtin_tools():
        registry.register(tool)
