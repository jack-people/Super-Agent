"""Project registry, managed Git workspace creation, and path safety validation."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import threading
import uuid

from ..domain.clock import now
from ..domain.errors import UserError

_FORBIDDEN_DIR_NAMES = {".ssh", ".aws", ".gnupg", ".git"}
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_CREATE_LOCKS_GUARD = threading.Lock()
_CREATE_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}


def _create_lock(key: tuple[str, str, str]) -> threading.Lock:
    with _CREATE_LOCKS_GUARD:
        lock = _CREATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CREATE_LOCKS[key] = lock
        return lock


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_ATTR)


def _has_unc_or_escape(raw: str) -> bool:
    if not raw or "\x00" in raw:
        return True
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    parts = raw.replace("\\", "/").split("/")
    return ".." in parts


def validate_safe_path(raw_path: str | Path, allowed_root: str | Path, *, allow_missing_leaf: bool = True) -> Path:
    """Validate that raw_path stays strictly inside allowed_root with no links/junctions/escapes."""
    raw_str = str(raw_path)
    if _has_unc_or_escape(raw_str):
        raise UserError("invalid or unsafe path")
    root = Path(allowed_root)
    if _has_unc_or_escape(str(root)):
        raise UserError("invalid allowed_root")
    resolved_root = root.resolve(strict=True)
    if _is_reparse_or_symlink(resolved_root):
        raise UserError("allowed_root cannot be a symlink or junction")

    candidate = Path(raw_str)
    if not candidate.is_absolute():
        candidate = resolved_root / candidate
    else:
        # Reject drive-letter or root mismatch before resolving.
        if os.path.normcase(candidate.drive) != os.path.normcase(resolved_root.drive):
            raise UserError("path escapes allowed drive")

    # Walk each existing component from root down to detect symlinks/junctions/case-aliases.
    try:
        rel = candidate.relative_to(resolved_root)
    except ValueError:
        # Try against unresolved root in case of case difference; reject case-alias mismatch if different.
        try:
            rel_raw = candidate.relative_to(root)
        except ValueError as exc:
            raise UserError("path escapes allowed_root") from exc
        if os.name == "nt" and str(candidate)[:len(str(root))] != str(root):
            raise UserError("path case alias mismatch")
        rel = rel_raw

    cur = resolved_root
    for part in rel.parts:
        cur = cur / part
        if cur.exists() or os.path.lexists(cur):
            if _is_reparse_or_symlink(cur):
                raise UserError("symlinks and junctions are not allowed")
            if os.name == "nt":
                # Verify exact casing on disk for existing components.
                try:
                    entries = {e.name for e in os.scandir(cur.parent)}
                except OSError:
                    entries = set()
                if entries and part not in entries:
                    raise UserError("path case alias mismatch")
        elif not allow_missing_leaf:
            raise UserError("target path does not exist")

    final = cur.resolve(strict=False)
    try:
        final.relative_to(resolved_root)
    except ValueError as exc:
        raise UserError("resolved path escapes allowed_root") from exc
    return final


def validate_registered_root(
    raw_root: str | Path,
    *,
    forbidden_roots: tuple[str | Path, ...] = (),
    existing_project_roots: tuple[str | Path, ...] = (),
) -> Path:
    """Validate a trusted admin-configured project root."""
    raw_str = str(raw_root or "").strip()
    if _has_unc_or_escape(raw_str):
        raise UserError("invalid registered project root")
    candidate = Path(raw_str)
    if not candidate.is_absolute():
        raise UserError("registered project root must be absolute")
    if _is_reparse_or_symlink(candidate):
        raise UserError("registered project root cannot be a symlink or junction")
    if not candidate.is_dir():
        raise UserError("registered project root must be an existing directory")
    resolved = candidate.resolve(strict=True)
    # Check every ancestor/component for reparse points.
    for parent in (resolved, *resolved.parents):
        if parent == parent.parent:
            break
        if _is_reparse_or_symlink(parent):
            raise UserError("registered project root contains symlink or junction")
    if resolved == resolved.parent:
        raise UserError("cannot register filesystem root as a project")
    if any(part in _FORBIDDEN_DIR_NAMES for part in resolved.parts):
        raise UserError("cannot register credential or git internal directory")
    for bad in forbidden_roots:
        if not bad:
            continue
        bad_resolved = Path(bad).resolve(strict=False)
        if resolved == bad_resolved or bad_resolved in resolved.parents or resolved in bad_resolved.parents:
            raise UserError("cannot register platform, state, or runs directory")
    for existing in existing_project_roots:
        if not existing:
            continue
        ex_resolved = Path(existing).resolve(strict=False)
        if resolved == ex_resolved or ex_resolved in resolved.parents or resolved in ex_resolved.parents:
            raise UserError("cannot nest registered project inside another project")
    return resolved


def _default_git_init(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    common = [
        "git",
        # Windows runners may place temporary managed projects below a long
        # sandbox path.  Enabling Git's long-path handling is harmless on
        # POSIX and prevents the initial empty commit from failing there.
        "-c", "core.longpaths=true",
        "-c", "user.name=Super-Agent",
        "-c", "user.email=noreply@super-agent.local",
    ]
    subprocess.run(["git", "init"], cwd=repo_dir, env=env, check=True, capture_output=True, text=True)
    subprocess.run([*common, "commit", "--allow-empty", "-m", "init"], cwd=repo_dir, env=env, check=True, capture_output=True, text=True)
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo_dir, env=env, check=True, capture_output=True, text=True).stdout.strip()
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, check=True, capture_output=True, text=True).stdout.strip()
    if not head or Path(top).resolve() != repo_dir.resolve():
        raise UserError("git repository verification failed")


class ProjectService:
    """Manage project records, access control, and managed Git base repositories."""

    def __init__(self, store, config, state_dir: Path | str | None = None):
        self.store = store
        self.config = config
        self.state_dir = Path(state_dir) if state_dir else None

    def managed_root(self) -> Path:
        raw = (getattr(self.config, "managed_workspace_root", "") or "").strip()
        if raw:
            root = Path(raw)
        elif self.state_dir is not None:
            root = self.state_dir / "managed_workspaces"
        else:
            raise UserError("managed_workspace_root is not configured")
        root.mkdir(parents=True, exist_ok=True)
        return root.resolve()

    def create_managed_project(
        self,
        *,
        repository: str,
        owner: str,
        source: str,
        display_name: str,
        request_id: str = "",
        git_init_fn=None,
    ) -> dict:
        if not display_name or not display_name.strip():
            raise UserError("display_name is required")
        display_name = display_name.strip()[:120]
        mroot = self.managed_root()
        stamp = now()
        lock_key = f"project_create:{repository}:{owner}:{request_id or display_name}"
        proc_lock = _create_lock((repository, owner, request_id or display_name))

        with proc_lock:
            with self.store.tx() as db:
                self.store.lock_thread_key(db, lock_key)
                if request_id:
                    existing = db.execute(
                        "SELECT * FROM projects WHERE owner=? AND repository=? AND request_id=?",
                        (owner, repository, request_id),
                    ).fetchone()
                    if existing:
                        if existing["status"] == "active":
                            return dict(existing)
                        if existing["status"] in ("blocked", "provisioning"):
                            project_id = existing["id"]
                            base_dir = Path(existing["root_ref"])
                            db.execute("UPDATE projects SET status='provisioning', updated_at=? WHERE id=?", (stamp, project_id))
                        else:
                            return dict(existing)
                    else:
                        project_id = uuid.uuid4().hex
                        base_dir = mroot / "projects" / project_id / "base"
                        db.execute(
                            "INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,binding_version,status,request_id,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (project_id, repository, owner, "managed", display_name, str(base_dir), 1, "provisioning", request_id, stamp, stamp),
                        )
                else:
                    project_id = uuid.uuid4().hex
                    base_dir = mroot / "projects" / project_id / "base"
                    db.execute(
                        "INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,binding_version,status,request_id,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (project_id, repository, owner, "managed", display_name, str(base_dir), 1, "provisioning", None, stamp, stamp),
                    )
                db.execute(
                    "INSERT INTO project_access(project_id,principal,source,role,version,created_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,principal,source) DO NOTHING",
                    (project_id, owner, source, "owner", 1, stamp),
                )

            # Initialize Git repo outside the DB write lock, then finalize status.
            init_fn = git_init_fn or _default_git_init
            try:
                init_fn(base_dir)
            except Exception as exc:
                with self.store.tx() as db:
                    db.execute("UPDATE projects SET status='blocked', updated_at=? WHERE id=?", (now(), project_id))
                raise UserError(f"failed to initialize managed project repository: {exc}") from exc

            with self.store.tx() as db:
                db.execute("UPDATE projects SET status='active', updated_at=? WHERE id=?", (now(), project_id))
                row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
                return dict(row)

    def register_project(
        self,
        *,
        project_id: str,
        repository: str,
        owner: str,
        source: str,
        display_name: str,
        root_ref: str,
    ) -> dict:
        with self.store.tx(write=False) as db:
            existing_roots = tuple(
                r["root_ref"] for r in db.execute("SELECT root_ref FROM projects WHERE id<>?", (project_id,)).fetchall()
            )
        forbidden = [self.state_dir] if self.state_dir else []
        if getattr(self.config, "managed_workspace_root", ""):
            forbidden.append(self.config.managed_workspace_root)
        resolved = validate_registered_root(
            root_ref,
            forbidden_roots=tuple(forbidden),
            existing_project_roots=existing_roots,
        )
        stamp = now()
        with self.store.tx() as db:
            db.execute(
                "INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,binding_version,status,request_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name, root_ref=excluded.root_ref, "
                "binding_version=projects.binding_version+1, status='active', updated_at=excluded.updated_at",
                (project_id, repository, owner, "registered", display_name, str(resolved), 1, "active", None, stamp, stamp),
            )
            db.execute(
                "INSERT INTO project_access(project_id,principal,source,role,version,created_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,principal,source) DO NOTHING",
                (project_id, owner, source, "owner", 1, stamp),
            )
            return dict(db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())

    def list_projects(self, principal: str, *, source: str | None = None, repository: str | None = None) -> list[dict]:
        sql = (
            "SELECT p.id, p.repository, p.owner, p.kind, p.display_name, p.binding_version, p.status, p.created_at, p.updated_at "
            "FROM projects p JOIN project_access a ON a.project_id=p.id "
            "WHERE a.principal=? AND p.status<>'archived'"
        )
        params: list = [principal]
        if source:
            sql += " AND a.source=?"
            params.append(source)
        if repository:
            sql += " AND p.repository=?"
            params.append(repository)
        sql += " ORDER BY p.updated_at DESC, p.id DESC"
        with self.store.tx(write=False) as db:
            return [dict(r) for r in db.execute(sql, tuple(params)).fetchall()]

    def get_project(self, project_id: str, principal: str, *, source: str | None = None) -> dict | None:
        if not project_id:
            return None
        sql = (
            "SELECT p.* FROM projects p JOIN project_access a ON a.project_id=p.id "
            "WHERE p.id=? AND a.principal=?"
        )
        params: list = [project_id, principal]
        if source:
            sql += " AND a.source=?"
            params.append(source)
        with self.store.tx(write=False) as db:
            row = db.execute(sql, tuple(params)).fetchone()
            return dict(row) if row else None


def bind_thread(db, thread_id: str, project_id: str | None, owner: str, source: str) -> None:
    """Bind a thread to a project or record its unbound scope; forbid cross-project rebinding."""
    existing = db.execute("SELECT * FROM thread_bindings WHERE thread_id=?", (thread_id,)).fetchone()
    stamp = now()
    if existing:
        if existing["project_id"] and project_id and existing["project_id"] != project_id:
            raise UserError("cannot rebind thread to a different project")
        if existing["owner"] and existing["owner"] != owner:
            raise UserError("thread belongs to a different principal")
        new_pid = project_id or existing["project_id"]
        new_status = "bound" if new_pid else existing["scope_status"]
        db.execute(
            "UPDATE thread_bindings SET project_id=?, scope_status=?, revision=revision+1, updated_at=? WHERE thread_id=?",
            (new_pid, new_status, stamp, thread_id),
        )
        return
    db.execute(
        "INSERT INTO thread_bindings(thread_id,project_id,owner,source,scope_status,revision,updated_at) VALUES(?,?,?,?,?,?,?)",
        (thread_id, project_id, owner, source, "bound" if project_id else "unbound", 1, stamp),
    )


def verify_project_binding(db, task: dict) -> tuple[bool, str]:
    """Verify that task's project binding, version, and principal access are still valid."""
    pid = task.get("project_id")
    if not pid:
        return True, ""
    proj = db.execute("SELECT id, status, binding_version FROM projects WHERE id=?", (pid,)).fetchone()
    if not proj:
        return False, "project_not_found"
    if proj["status"] != "active":
        return False, f"project_{proj['status']}"
    task_ver = int(task.get("binding_version") or 0)
    if task_ver and int(proj["binding_version"] or 0) != task_ver:
        return False, "project_binding_version_mismatch"
    access = db.execute(
        "SELECT 1 FROM project_access WHERE project_id=? AND principal=?",
        (pid, task.get("actor") or ""),
    ).fetchone()
    if not access:
        return False, "project_access_revoked"
    return True, ""
