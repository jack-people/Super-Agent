"""Just-in-Time Context Management for the direct-model Worker.

The package is inert unless ``context_management_enabled`` is switched on.
It keeps task state, externalized information, dependencies, work sets and
checkpoints in the project's existing SQLite/PostgreSQL stores; the legacy
message-accumulation path in ``model_worker`` remains the default.
"""
from .config import ContextSettings
from .manager import JITContextManager
from .session_log import SessionLog, SessionLogConflict
from .models import (
    Checkpoint,
    Dependency,
    InfoObject,
    MemoryCandidate,
    TaskState,
    WorkItem,
)

__all__ = [
    "Checkpoint",
    "ContextSettings",
    "Dependency",
    "InfoObject",
    "JITContextManager",
    "MemoryCandidate",
    "SessionLog",
    "SessionLogConflict",
    "TaskState",
    "WorkItem",
]
