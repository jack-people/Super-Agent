"""Executor contracts. The control plane depends on this protocol, not on an Agent vendor."""
from pathlib import Path
from typing import Any, Protocol


class ExecutorAdapter(Protocol):
    name: str

    def execute(self, task: dict[str, Any], workspace: Path, *, heartbeat, cancelled, stopping) -> dict[str, Any]:
        """Execute one Assignment and return status/result/error/workspace."""
        ...
