"""Local startup layout. Preserve absolute references to historical Git worktrees."""
from contextlib import ExitStack, closing
from pathlib import Path
import shutil
import sqlite3
import tempfile

from ..domain.errors import UserError
from ..infrastructure.process_lock import StateLock


def _copy_once(source, target):
    if not source.is_file() or source.is_symlink() or target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        pending = Path(tmp) / target.name
        if source.suffix == ".sqlite":
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(pending)) as dst:
                    src.backup(dst)
                    if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise UserError("旧版数据库副本校验失败，原始数据已保留。")
        else:
            shutil.copy2(source, pending)
        if not target.exists():
            pending.rename(target)


def prepare_storage(state):
    state = state.resolve()
    state.mkdir(parents=True, exist_ok=True)
    # Explicitly selected state directories stay self-contained (including Docker volumes).
    if state != (Path.cwd() / "log").resolve():
        return state / "out"
    old = state.parent / "data"
    marker = state / ".legacy-imported"
    if (not marker.exists() and old.is_dir() and not old.is_symlink() and old.resolve() != state
            and any((old / name).is_file() for name in ("host.lock", "super-agent.sqlite", "executor-mode", "feishu-inbox.sqlite"))):
        with ExitStack() as stack:
            # Do not fork a live host's event inbox or SQLite journal.
            for name in ("host.lock", "control-plane.lock", "coordinator.lock", "feishu.lock"):
                stack.callback(StateLock(old, name).close)
            for name in ("super-agent.sqlite", "feishu-inbox.sqlite", "notifications.jsonl", "executor-mode"):
                _copy_once(old / name, state / name)
            for snapshot in (old / "snapshots").glob("snap-*.json"):
                _copy_once(snapshot, state / "snapshots" / snapshot.name)
            marker.write_text("Historical worktrees retained in data/workspaces.\n", encoding="utf-8")
    return state.parent / "out"
