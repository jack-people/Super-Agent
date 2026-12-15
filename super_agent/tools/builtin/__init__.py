"""Built-in tools registered for direct-model tasks."""
from __future__ import annotations

from ..analysis.symbols import FindSymbol, ListSymbols, RepoMap
from .artifacts import ReadArtifactTool
from .patch import ApplyPatchTool
from ..cli.testing import RunCheckTool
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
        ApplyPatchTool(),
        RunCheckTool(),
        ReadArtifactTool(),
        FindSymbol(),
        ListSymbols(),
        RepoMap(),
    ]


def register_builtin_tools(registry) -> None:
    for tool in builtin_tools():
        registry.register(tool)
