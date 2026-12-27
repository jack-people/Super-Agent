"""Short, isolated temporary roots for Git-worktree P1 tests.

Some host temp directories are long enough that Git cannot create a linked
worktree ($GIT_DIR too big / Filename too long) even though Python and SQLite
accept the path. Keep the production default where it is short enough, and
fall back to a dedicated short root under the project's ignored ``out``
directory. Set ``SA_P1_TEST_TMP_ROOT`` to force the short root explicitly.

Cleanup is deliberately strict: ``ignore_cleanup_errors`` is never used, and
callers must go through :func:`cleanup_temporary_directory`, which verifies
that the directory is really gone after the last attempt.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import time
from tempfile import TemporaryDirectory

DEFAULT_PATH_LIMIT = 80
# Windows runners can keep a worktree handle briefly after git/subprocess exit.
# Wait long enough for that transient release, but never hide a persistent lock.
CLEANUP_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0)


def short_temporary_directory(prefix: str) -> TemporaryDirectory:
    forced = os.getenv("SA_P1_TEST_TMP_ROOT")
    default_root = Path(tempfile.gettempdir())
    if not forced and len(str(default_root)) <= DEFAULT_PATH_LIMIT:
        return TemporaryDirectory(prefix=prefix)
    root = Path(forced) if forced else Path(__file__).resolve().parents[1] / "out" / "p1-tests"
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=str(root))


@contextmanager
def git_temporary_directory(prefix="sa-git-"):
    """Use the same strict cleanup with the temporary directory context syntax."""
    tmp = short_temporary_directory(prefix)
    try:
        yield tmp.name
    finally:
        cleanup_temporary_directory(tmp)


def cleanup_temporary_directory(tmp: TemporaryDirectory) -> None:
    """Remove a test root strictly, with a bounded wait for transient locks.

    A Windows worktree directory can briefly remain locked after git or a
    subprocess exits. Wait for that release, but surface the first OSError if
    the lock persists; never hide a failed cleanup.
    """
    path = Path(tmp.name)
    first_error: OSError | None = None
    for attempt in range(len(CLEANUP_RETRY_DELAYS) + 1):
        try:
            tmp.cleanup()
            break
        except OSError as exc:
            if first_error is None:
                first_error = exc
            if (os.name != "nt" or getattr(exc, "winerror", None) != 32
                    or attempt >= len(CLEANUP_RETRY_DELAYS)):
                raise
            time.sleep(CLEANUP_RETRY_DELAYS[attempt])
    if path.exists():
        if first_error is not None:
            raise RuntimeError(f"temporary root still exists after cleanup: {path}") from first_error
        raise RuntimeError(f"temporary root still exists after cleanup: {path}")
