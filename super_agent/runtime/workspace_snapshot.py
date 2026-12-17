"""Portable uncommitted-worktree snapshot store decoupling Thread environment state from local worker disks."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
from typing import Any
import uuid

from ..domain.clock import now
from ..domain.errors import UserError


def safe_relative_posix_path(path_str: str) -> Path | None:
    """Reject empty, absolute, drive-letter, NUL, `.git`, or `..` traversal paths."""
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        return None
    norm = path_str.replace("\\", "/").strip()
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return None
    pure = PurePosixPath(norm)
    parts = pure.parts
    if pure.is_absolute() or not parts or any(p in ("", "..", ".", ".git") for p in parts):
        return None
    return Path(*parts)


_safe_rel_posix = safe_relative_posix_path


class WorkspaceSnapshotStore:
    """Capture and restore dirty Git worktree changes as integrity-checked portable JSON bundles."""

    MAX_SNAPSHOT_BYTES = 10_000_000

    def __init__(self, root_dir: Path):
        self.root_dir = Path(root_dir).expanduser().resolve()

    @staticmethod
    def _owner_block(project_id: str, binding_version: int, base_commit: str, ticket_id: str) -> dict[str, Any]:
        return {
            "project_id": str(project_id or ""),
            "binding_version": int(binding_version or 0),
            "base_commit": str(base_commit or ""),
            "ticket_id": str(ticket_id or ""),
        }

    def _compute_manifest_digest(
        self,
        files: dict[str, str],
        deleted: list[str],
        owner: dict[str, Any] | None = None,
    ) -> str:
        payload: dict[str, Any] = {"files": dict(sorted(files.items())), "deleted": sorted(deleted)}
        if owner and any(owner.values()):
            payload["owner"] = {k: owner[k] for k in sorted(owner)}
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def capture(
        self,
        repo_worktree: Path,
        git_bin: str,
        *,
        ticket_id: str,
        attempt: int,
        project_id: str = "",
        binding_version: int = 0,
        base_commit: str = "",
    ) -> dict[str, Any] | None:
        wt_root = Path(repo_worktree).resolve()
        if not wt_root.exists() or not wt_root.is_dir():
            return None

        status_proc = subprocess.run(
            [git_bin, "-C", str(wt_root), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        if status_proc.returncode != 0 or not status_proc.stdout.strip():
            return None

        head_proc = subprocess.run(
            [git_bin, "-C", str(wt_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, shell=False,
        )
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

        deleted_proc = subprocess.run(
            [git_bin, "-C", str(wt_root), "ls-files", "--deleted"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        deleted: list[str] = []
        deleted_set: set[str] = set()
        if deleted_proc.returncode == 0:
            for line in deleted_proc.stdout.splitlines():
                safe_rel = _safe_rel_posix(line.strip())
                if safe_rel is not None:
                    posix = safe_rel.as_posix()
                    if posix not in deleted_set:
                        deleted_set.add(posix)
                        deleted.append(posix)

        # Collect modified & untracked paths via `git status --porcelain -z` or plain lines
        porcelain_z = subprocess.run(
            [git_bin, "-C", str(wt_root), "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True, text=False, timeout=15, shell=False,
        )
        candidate_paths: list[str] = []
        if porcelain_z.returncode == 0 and porcelain_z.stdout:
            tokens = porcelain_z.stdout.decode("utf-8", errors="replace").split("\x00")
            i = 0
            while i < len(tokens):
                entry = tokens[i]
                i += 1
                if not entry or len(entry) < 4:
                    continue
                code = entry[:2]
                rel = entry[3:]
                if "R" in code or "C" in code:
                    # Next token is original path in `-z` output
                    if i < len(tokens):
                        orig_rel = tokens[i]
                        i += 1
                        safe_orig = _safe_rel_posix(orig_rel)
                        if safe_orig is not None and safe_orig.as_posix() not in deleted_set:
                            deleted_set.add(safe_orig.as_posix())
                            deleted.append(safe_orig.as_posix())
                if code.strip() == "D":
                    continue
                candidate_paths.append(rel)

        files: dict[str, str] = {}
        total_bytes = 0
        for raw_rel in candidate_paths:
            safe_rel = _safe_rel_posix(raw_rel)
            if safe_rel is None:
                continue
            posix = safe_rel.as_posix()
            if posix in deleted_set:
                continue
            src_file = (wt_root / safe_rel).resolve()
            if not src_file.is_relative_to(wt_root) or src_file.is_symlink() or not src_file.is_file():
                continue
            raw_bytes = src_file.read_bytes()
            if total_bytes + len(raw_bytes) > self.MAX_SNAPSHOT_BYTES:
                break
            total_bytes += len(raw_bytes)
            files[posix] = base64.b64encode(raw_bytes).decode("ascii")

        if not files and not deleted:
            return None

        owner = self._owner_block(project_id, binding_version, base_commit, ticket_id)
        manifest_sha = self._compute_manifest_digest(files, deleted, owner)
        snapshot_id = f"snap-{ticket_id[:12]}-a{attempt}-{uuid.uuid4().hex[:8]}"
        payload = {
            "snapshot_id": snapshot_id,
            "ticket_id": ticket_id,
            "attempt": attempt,
            "head_sha": head_sha,
            "sha256": manifest_sha,
            "created_at": now(),
            "owner": owner,
            "files": files,
            "deleted": sorted(deleted),
        }
        self.root_dir.mkdir(parents=True, exist_ok=True)
        target = self.root_dir / f"{snapshot_id}.json"
        tmp = self.root_dir / f".{snapshot_id}.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return {
            "snapshot_id": snapshot_id,
            "uri": str(target),
            "sha256": manifest_sha,
            "file_count": len(files) + len(deleted),
        }

    def restore(
        self,
        snapshot_id: str,
        target_worktree: Path,
        *,
        expected_project_id: str | None = None,
        expected_base_commit: str | None = None,
        expected_ticket_id: str | None = None,
    ) -> int:
        if not isinstance(snapshot_id, str) or not snapshot_id or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" for c in snapshot_id):
            raise UserError("invalid snapshot_id")
        target_file = (self.root_dir / f"{snapshot_id}.json").resolve()
        if not target_file.is_relative_to(self.root_dir) or not target_file.is_file():
            raise UserError(f"workspace snapshot not found: {snapshot_id}")

        data = json.loads(target_file.read_text(encoding="utf-8"))
        files = data.get("files") if isinstance(data, dict) else {}
        deleted = data.get("deleted") if isinstance(data, dict) else []
        if not isinstance(files, dict) or not isinstance(deleted, list):
            raise UserError("corrupt workspace snapshot manifest")

        # Ownership verification: once any expectation is supplied, the snapshot must
        # carry a matching owner block. Legacy snapshots without owner are rejected in
        # that case (fail closed) rather than silently reused across projects.
        owner = data.get("owner") if isinstance(data, dict) else None
        expectations = {
            "project_id": expected_project_id,
            "base_commit": expected_base_commit,
            "ticket_id": expected_ticket_id,
        }
        if any(v is not None for v in expectations.values()):
            if not isinstance(owner, dict):
                raise UserError(f"workspace snapshot has no ownership record: {snapshot_id}")
            for key, wanted in expectations.items():
                if wanted is None:
                    continue
                if str(owner.get(key, "")) != str(wanted):
                    raise UserError(
                        f"workspace snapshot ownership mismatch ({key}) for {snapshot_id}"
                    )

        expected_sha = data.get("sha256", "")
        actual_sha = self._compute_manifest_digest(files, deleted, owner if isinstance(owner, dict) else None)
        if not expected_sha or actual_sha != expected_sha:
            raise UserError(f"workspace snapshot integrity mismatch for {snapshot_id}")

        dst_root = Path(target_worktree).resolve()
        applied = 0
        for rel_str, b64_val in files.items():
            safe_rel = _safe_rel_posix(rel_str)
            if safe_rel is None:
                continue
            dst_file = (dst_root / safe_rel).resolve()
            if not dst_file.is_relative_to(dst_root) or dst_file.is_symlink():
                continue
            raw_bytes = base64.b64decode(b64_val, validate=True)
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.write_bytes(raw_bytes)
            applied += 1

        for rel_str in deleted:
            safe_rel = _safe_rel_posix(rel_str)
            if safe_rel is None:
                continue
            dst_file = (dst_root / safe_rel).resolve()
            if dst_file.is_relative_to(dst_root) and dst_file.is_file() and not dst_file.is_symlink():
                dst_file.unlink()
                applied += 1

        return applied
