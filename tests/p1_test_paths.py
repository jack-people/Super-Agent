"""Short, isolated temporary roots for Git-worktree P1 tests.

Some host temp directories are long enough that Git cannot create a linked
worktree ($GIT_DIR too big / Filename too long) even though Python and SQLite
accept the path. Keep the production default where it is short enough, and
fall back to a dedicated short root under the project's ignored ``out``
directory. Set ``SA_P1_TEST_TMP_ROOT`` to force the short root explicitly.
"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tempfile

DEFAULT_PATH_LIMIT = 80


def short_temporary_directory(prefix: str) -> TemporaryDirectory:
    forced = os.getenv("SA_P1_TEST_TMP_ROOT")
    default_root = Path(tempfile.gettempdir())
    if not forced and len(str(default_root)) <= DEFAULT_PATH_LIMIT:
        return TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    root = Path(forced) if forced else Path(__file__).resolve().parents[1] / "out" / "p1-tests"
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=str(root), ignore_cleanup_errors=True)
