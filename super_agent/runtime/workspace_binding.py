"""Immutable per-ticket execution bindings that pin a project repository and a fixed baseline.

A binding is authoritative only when it was resolved from trusted server-side state
(a project row plus a ticket row). Unbound/legacy tasks deliberately return ``None``
so the existing global-workspace behaviour is preserved; see the Phase D plan.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Any

from ..domain.clock import now
from ..domain.errors import UserError

_SHA_RE = re.compile(r"[0-9a-f]{40,64}")
_SAFE_CHOICE_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class WorkspaceBindingError(UserError):
    """Raised when a bound task cannot prove a safe repository / baseline; callers must block."""


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_ATTR)


def ensure_no_reparse_components(path: str | Path) -> Path:
    """Reject workspace paths whose existing components include symlinks, junctions, or reparse points."""
    candidate = Path(path)
    if not candidate.is_absolute():
        raise WorkspaceBindingError("workspace path must be absolute")
    chain: list[Path] = []
    cur = candidate
    while True:
        chain.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for item in reversed(chain):
        if os.path.lexists(item) and _is_reparse_or_symlink(item):
            raise WorkspaceBindingError("workspace path contains symlink or junction")
    return candidate.resolve(strict=False)


@dataclass(frozen=True)
class WorkspaceBinding:
    project_id: str
    binding_version: int
    base_commit: str
    repo_root: str
    workspace_ref: str
    kind: str = "managed"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def binding_workspace(
    managed_root: str | Path,
    project_id: str,
    task_id: str,
    attempt: int,
    assignment_id: str,
) -> Path:
    """Compute a task-and-assignment-scoped run directory (no filesystem mutation)."""
    if not _SAFE_CHOICE_RE.fullmatch(str(project_id)) or not _SAFE_CHOICE_RE.fullmatch(str(task_id)):
        raise WorkspaceBindingError("invalid project or task identifier for workspace binding")
    if not _SAFE_CHOICE_RE.fullmatch(str(assignment_id or "") or "none"):
        raise WorkspaceBindingError("invalid assignment identifier for workspace binding")
    return (
        Path(managed_root).expanduser().resolve()
        / "runs" / str(project_id) / str(task_id)
        / f"{int(attempt)}-{assignment_id}" / "repo"
    )


def _git(repo: Path, git_bin: str, *args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    return subprocess.run(
        [git_bin, "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, shell=False,
    )


def read_repo_head(repo_root: str | Path, git_bin: str = "git") -> str:
    """Read the HEAD commit of a trusted project root (read-only, no worktree changes)."""
    repo = Path(repo_root).expanduser().resolve()
    head = _git(repo, git_bin, "rev-parse", "HEAD")
    sha = head.stdout.strip() if head.returncode == 0 else ""
    if not _SHA_RE.fullmatch(sha):
        raise WorkspaceBindingError("project baseline commit is unavailable")
    return sha


def commit_spec(base_commit: str) -> str:
    """Require a fixed hexadecimal object name and let Git enforce the commit type."""
    value = str(base_commit or "").strip()
    if not _SHA_RE.fullmatch(value):
        raise WorkspaceBindingError("base_commit is missing or malformed")
    return f"{value}^{{commit}}"


def verify_base_commit(repo_root: str | Path, base_commit: str, git_bin: str = "git") -> str:
    """Prove that base_commit is a commit object belonging to the project repository."""
    repo = Path(repo_root).expanduser().resolve()
    check = _git(repo, git_bin, "cat-file", "-e", commit_spec(base_commit))
    if check.returncode != 0:
        raise WorkspaceBindingError("base_commit does not belong to the project repository")
    return str(base_commit).strip()


def resolve_task_binding(
    task: dict[str, Any],
    store: Any,
    config: Any,
    *,
    git_bin: str = "git",
    persist: bool = True,
) -> WorkspaceBinding | None:
    """Resolve and persist an immutable binding for a project-scoped task.

    Returns ``None`` for unbound/legacy tasks. Any failure to prove scope or baseline
    raises :class:`WorkspaceBindingError` so callers block the task instead of silently
    falling back to a global repository or HEAD.
    """
    project_id = str(task.get("project_id") or "").strip()
    if not project_id:
        return None

    with store.tx(write=False) as db:
        project = db.execute(
            "SELECT id, root_ref, binding_version, status, kind FROM projects WHERE id=?",
            (project_id,),
        ).fetchone()
        if project is None:
            raise WorkspaceBindingError("project not found")
        if project["status"] != "active":
            raise WorkspaceBindingError(f"project is {project['status']}")
        version = int(task.get("binding_version") or 0)
        project_version = int(project["binding_version"] or 0)
        if version and version != project_version:
            raise WorkspaceBindingError("binding_version mismatch")
        root_ref = str(project["root_ref"] or "")
        kind = str(project["kind"] or "managed")

    if not root_ref:
        raise WorkspaceBindingError("project root_ref is missing")

    # Path safety is checked outside the DB transaction.
    from ..application.projects import local_baseline_root, validate_registered_root, validate_safe_path

    managed_root = str(getattr(config, "managed_workspace_root", "") or "").strip()
    try:
        if kind == "local":
            validate_registered_root(root_ref)
            root = local_baseline_root(store, project_id)
        elif kind == "managed" and managed_root:
            root = validate_safe_path(root_ref, managed_root)
        else:
            root = validate_registered_root(root_ref)
    except UserError as exc:
        raise WorkspaceBindingError(f"unsafe project root: {exc}") from exc

    base_commit = str(task.get("base_commit") or "").strip()
    if not base_commit:
        raise WorkspaceBindingError("approved task has no fixed base_commit")
    verify_base_commit(root, base_commit, git_bin=git_bin)

    assignment_id = str(task.get("assignment_id") or "none")
    attempt = int(task.get("attempt") or 1)
    workspace_ref = str(
        binding_workspace(
            managed_root or root.parent, project_id, str(task["id"]), attempt, assignment_id
        )
    )
    binding = WorkspaceBinding(
        project_id=project_id,
        binding_version=project_version,
        base_commit=base_commit,
        repo_root=str(root),
        workspace_ref=workspace_ref,
        kind=kind,
    )
    if persist:
        with store.tx() as db:
            from ..infrastructure.execution_lease import owns
            store.lock_task(db, task["id"])
            current = db.execute("SELECT status FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if (not current or (current["status"] != "claimed"
                    and not owns(db, store, task["id"], assignment_id, worker=task.get("worker_id")))):
                raise WorkspaceBindingError("assignment no longer owns this workspace")
            if not db.execute("SELECT 1 FROM projects WHERE id=? AND status='active' AND binding_version=?",
                              (project_id, project_version)).fetchone():
                raise WorkspaceBindingError("project binding changed during resolution")
            db.execute(
                "UPDATE tasks SET base_commit=? WHERE id=? AND (base_commit IS NULL OR base_commit='')",
                (base_commit, task["id"]),
            )
            db.execute(
                "INSERT INTO execution_bindings("
                "task_id,assignment_id,attempt,project_id,binding_version,base_commit,workspace_ref,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET "
                "assignment_id=excluded.assignment_id, attempt=excluded.attempt, "
                "project_id=excluded.project_id, binding_version=excluded.binding_version, "
                "base_commit=excluded.base_commit, workspace_ref=excluded.workspace_ref, "
                "updated_at=excluded.updated_at",
                (
                    str(task["id"]), assignment_id, attempt, project_id, project_version,
                    base_commit, workspace_ref, now(),
                ),
            )
    return binding


def verified_linked_worktree(repo_root: str | Path, candidate: str | Path, *,
                             ticket_id: str, git_bin: str = "git",
                             expected_branch: str = "") -> str:
    """Verify a registered task worktree against its owning repository."""
    raw_tree = Path(candidate)
    if not raw_tree.is_absolute():
        raise WorkspaceBindingError("invalid task worktree path")
    ensure_no_reparse_components(raw_tree)
    repo = Path(repo_root).resolve()
    tree = raw_tree.resolve()
    if tree == repo or not tree.is_dir():
        raise WorkspaceBindingError("invalid task worktree path")
    if tree.is_relative_to(repo):
        raise WorkspaceBindingError("task worktree cannot be nested inside project repository")

    def value(path: Path, *args: str) -> str:
        result = _git(path, git_bin, *args)
        if result.returncode:
            raise WorkspaceBindingError("task worktree is not available")
        return result.stdout.strip()

    if Path(value(tree, "rev-parse", "--show-toplevel")).resolve() != tree:
        raise WorkspaceBindingError("task worktree top-level mismatch")
    if Path(value(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != Path(
        value(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    ).resolve():
        raise WorkspaceBindingError("task worktree belongs to another repository")
    branch_proc = _git(tree, git_bin, "symbolic-ref", "--short", "HEAD")
    if branch_proc.returncode:
        raise WorkspaceBindingError("task worktree has detached HEAD")
    branch = branch_proc.stdout.strip()
    if expected_branch and branch != expected_branch:
        raise WorkspaceBindingError("task worktree branch mismatch")
    if not branch.startswith(f"sa/{ticket_id[:12]}-"):
        raise WorkspaceBindingError("task worktree belongs to another ticket")
    listing = value(repo, "worktree", "list", "--porcelain")
    registered = [line[9:] for line in listing.splitlines() if line.startswith("worktree ")]
    if not any(Path(item).resolve() == tree for item in registered):
        raise WorkspaceBindingError("task worktree is not registered")
    return branch


def binding_from_task(task: dict[str, Any], *, verify: bool = True, git_bin: str = "git") -> WorkspaceBinding | None:
    """Rebuild a binding carried on a task dict and re-verify its baseline."""
    data = task.get("workspace_binding")
    if not isinstance(data, dict) or not data.get("project_id"):
        return None
    binding = WorkspaceBinding(
        project_id=str(data["project_id"]),
        binding_version=int(data.get("binding_version") or 0),
        base_commit=str(data.get("base_commit") or ""),
        repo_root=str(data.get("repo_root") or ""),
        workspace_ref=str(data.get("workspace_ref") or ""),
        kind=str(data.get("kind") or "managed"),
    )
    if verify:
        verify_base_commit(binding.repo_root, binding.base_commit, git_bin=git_bin)
    return binding
