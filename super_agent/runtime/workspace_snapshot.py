"""Portable uncommitted-worktree snapshot store decoupling Thread environment state from local worker disks."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from typing import Any
import uuid

from ..domain.clock import now
from ..domain.errors import UserError

_SHA_RE = re.compile(r"[0-9a-f]{40,64}")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class WorkspaceSnapshotIncomplete(UserError):
    """Raised when a capture cannot include every changed path or exceeds its size limit."""

    def __init__(self, reasons: list[str] | tuple[str, ...]):
        self.reasons = tuple(sorted(set(str(r) for r in reasons if r)))
        super().__init__("workspace snapshot incomplete: " + ",".join(self.reasons))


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
        request_id: str = "",
        include_unchanged: bool = False,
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

        incomplete: list[str] = []
        deleted_proc = subprocess.run(
            [git_bin, "-C", str(wt_root), "ls-files", "--deleted", "-z"],
            capture_output=True, text=False, timeout=15, shell=False,
        )
        deleted: list[str] = []
        deleted_set: set[str] = set()
        if deleted_proc.returncode == 0:
            for raw_bytes in deleted_proc.stdout.split(b"\0"):
                if not raw_bytes:
                    continue
                raw_line = raw_bytes.decode("utf-8", errors="replace")
                if not raw_line:
                    continue
                safe_rel = _safe_rel_posix(raw_line)
                if safe_rel is not None:
                    posix = safe_rel.as_posix()
                    if posix not in deleted_set:
                        deleted_set.add(posix)
                        deleted.append(posix)
                else:
                    incomplete.append("unsafe_path")
        else:
            incomplete.append("deleted_list_unavailable")

        # Collect modified & untracked paths via `git status --porcelain -z` or plain lines
        porcelain_z = subprocess.run(
            [git_bin, "-C", str(wt_root), "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True, text=False, timeout=15, shell=False,
        )
        candidate_paths: list[str] = []
        if porcelain_z.returncode == 0 and porcelain_z.stdout:
            tokens = porcelain_z.stdout.split(b"\x00")
            i = 0
            while i < len(tokens):
                entry = tokens[i]
                i += 1
                if not entry or len(entry) < 4:
                    continue
                code = entry[:2].decode("ascii", errors="replace")
                rel = entry[3:].decode("utf-8", errors="replace")
                if "R" in code:
                    # Next token is original path in `-z` output
                    if i < len(tokens):
                        orig_rel = tokens[i].decode("utf-8", errors="replace")
                        i += 1
                        safe_orig = _safe_rel_posix(orig_rel)
                        if safe_orig is not None and safe_orig.as_posix() not in deleted_set:
                            deleted_set.add(safe_orig.as_posix())
                            deleted.append(safe_orig.as_posix())
                if "D" in code:
                    safe_deleted = _safe_rel_posix(rel)
                    if safe_deleted is not None and safe_deleted.as_posix() not in deleted_set:
                        deleted_set.add(safe_deleted.as_posix())
                        deleted.append(safe_deleted.as_posix())
                    elif safe_deleted is None:
                        incomplete.append("unsafe_path")
                    continue
                candidate_paths.append(rel)
        elif porcelain_z.returncode != 0:
            incomplete.append("status_list_unavailable")

        # Git can report a staged deletion while the same path has already been
        # recreated in the working tree. Snapshots describe the final worktree,
        # so a present path must be captured as a file instead of remaining in
        # the deletion set.
        for posix in list(deleted):
            worktree_path = wt_root / posix
            if worktree_path.exists():
                deleted_set.discard(posix)
                deleted.remove(posix)
                if posix not in candidate_paths:
                    candidate_paths.append(posix)

        # A delivery snapshot must describe the complete deliverable workspace, not
        # only the changed paths, so unchanged tracked files (tests, docs, etc.) are
        # included alongside the edits. Resume checkpoints keep the compact default.
        if include_unchanged:
            tracked_proc = subprocess.run(
                [git_bin, "-C", str(wt_root), "ls-files", "-z"],
                capture_output=True, text=False, timeout=15, shell=False,
            )
            if tracked_proc.returncode == 0:
                seen = set(candidate_paths)
                for rel in tracked_proc.stdout.decode("utf-8", errors="replace").split("\x00"):
                    if rel and rel not in seen and rel not in deleted_set:
                        seen.add(rel)
                        candidate_paths.append(rel)
            else:
                incomplete.append("tracked_list_unavailable")

        files: dict[str, str] = {}
        total_bytes = 0
        capacity_exceeded = False
        for raw_rel in candidate_paths:
            safe_rel = _safe_rel_posix(raw_rel)
            if safe_rel is None:
                incomplete.append("unsafe_path")
                continue
            posix = safe_rel.as_posix()
            if posix in deleted_set:
                continue
            candidate_path = wt_root / safe_rel
            if _is_reparse_or_symlink(candidate_path):
                incomplete.append("symlink_or_junction")
                continue
            src_file = candidate_path.resolve()
            if not src_file.is_relative_to(wt_root):
                incomplete.append("path_escape")
                continue
            if not src_file.is_file():
                incomplete.append("non_regular_file")
                continue
            try:
                raw_bytes = src_file.read_bytes()
            except OSError:
                incomplete.append("unreadable_file")
                continue
            if total_bytes + len(raw_bytes) > self.MAX_SNAPSHOT_BYTES:
                incomplete.append("capacity_exceeded")
                capacity_exceeded = True
                break
            total_bytes += len(raw_bytes)
            files[posix] = base64.b64encode(raw_bytes).decode("ascii")

        # A partial bundle must never be reported as a complete recovery point.
        if incomplete or capacity_exceeded:
            raise WorkspaceSnapshotIncomplete(incomplete or ["capacity_exceeded"])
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
            "request_id": str(request_id or ""),
            "complete": True,
            "created_at": now(),
            "owner": owner,
            "files": files,
            "deleted": sorted(deleted),
        }
        self.root_dir.mkdir(parents=True, exist_ok=True)
        target = self.root_dir / f"{snapshot_id}.json"
        tmp = self.root_dir / f".{snapshot_id}.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        from ..infrastructure.execution_lease import publication
        try:
            with publication():
                tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        return {
            "snapshot_id": snapshot_id,
            "uri": str(target),
            "sha256": manifest_sha,
            "file_count": len(files) + len(deleted),
            "request_id": str(request_id or ""),
        }

    def restore(
        self,
        snapshot_id: str,
        target_worktree: Path,
        *,
        expected_project_id: str | None = None,
        expected_base_commit: str | None = None,
        expected_ticket_id: str | None = None,
        expected_binding_version: int | None = None,
        expected_digest: str | None = None,
        expected_request_id: str | None = None,
    ) -> int:
        if not isinstance(snapshot_id, str) or not snapshot_id or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" for c in snapshot_id):
            raise UserError("invalid snapshot_id")
        target_file = (self.root_dir / f"{snapshot_id}.json").resolve()
        if not target_file.is_relative_to(self.root_dir) or not target_file.is_file():
            raise UserError(f"workspace snapshot not found: {snapshot_id}")

        try:
            data = json.loads(target_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UserError("corrupt workspace snapshot manifest") from exc
        if not isinstance(data, dict):
            raise UserError("corrupt workspace snapshot manifest")
        if str(data.get("snapshot_id") or "") != snapshot_id:
            raise UserError(f"workspace snapshot manifest identity mismatch for {snapshot_id}")
        if data.get("complete") is False:
            raise UserError(f"workspace snapshot is incomplete: {snapshot_id}")
        files = data.get("files")
        deleted = data.get("deleted")
        if not isinstance(files, dict) or not isinstance(deleted, list):
            raise UserError("corrupt workspace snapshot manifest")
        owner = data.get("owner")
        if owner is not None and not isinstance(owner, dict):
            raise UserError("corrupt workspace snapshot manifest")

        # Ownership verification: once any expectation is supplied, the snapshot must
        # carry a matching owner block. Legacy snapshots without owner are rejected in
        # that case (fail closed) rather than silently reused across projects.
        expectations: dict[str, Any] = {
            "project_id": expected_project_id,
            "base_commit": expected_base_commit,
            "ticket_id": expected_ticket_id,
            "binding_version": expected_binding_version,
        }
        if any(v is not None for v in expectations.values()):
            if not isinstance(owner, dict):
                raise UserError(f"workspace snapshot has no ownership record: {snapshot_id}")
            for key, wanted in expectations.items():
                if wanted is None:
                    continue
                if key == "binding_version":
                    try:
                        actual_version = int(owner.get(key) or 0)
                    except (TypeError, ValueError) as exc:
                        raise UserError(
                            f"workspace snapshot ownership mismatch ({key}) for {snapshot_id}"
                        ) from exc
                    if actual_version != int(wanted):
                        raise UserError(
                            f"workspace snapshot ownership mismatch ({key}) for {snapshot_id}"
                        )
                    continue
                if str(owner.get(key, "")) != str(wanted):
                    raise UserError(
                        f"workspace snapshot ownership mismatch ({key}) for {snapshot_id}"
                    )

        manifest_ticket = str(data.get("ticket_id") or "")
        owner_ticket = str(owner.get("ticket_id") or "") if isinstance(owner, dict) else ""
        if manifest_ticket and owner_ticket and manifest_ticket != owner_ticket:
            raise UserError(f"corrupt workspace snapshot manifest for {snapshot_id}")
        head_sha = str(data.get("head_sha") or "")
        if head_sha and not _SHA_RE.fullmatch(head_sha):
            raise UserError(f"corrupt workspace snapshot manifest for {snapshot_id}")

        # Manifest digest and full-workspace hash are distinct: this checks the
        # manifest digest (self-declared + caller-supplied trusted digest); callers
        # compare the full workspace hash separately after restore.
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            raise UserError("corrupt workspace snapshot manifest")
        if not all(isinstance(item, str) for item in deleted):
            raise UserError("corrupt workspace snapshot manifest")
        expected_sha = data.get("sha256")
        if not isinstance(expected_sha, str) or not expected_sha:
            raise UserError(f"workspace snapshot integrity mismatch for {snapshot_id}")
        actual_sha = self._compute_manifest_digest(files, deleted, owner if isinstance(owner, dict) else None)
        if actual_sha != expected_sha:
            raise UserError(f"workspace snapshot integrity mismatch for {snapshot_id}")
        if expected_digest is not None:
            if not str(expected_digest or "") or str(expected_digest) != actual_sha:
                raise UserError(f"workspace snapshot trusted digest mismatch for {snapshot_id}")
        if expected_request_id is not None:
            recorded_request = str(data.get("request_id") or "")
            if not recorded_request or recorded_request != str(expected_request_id):
                raise UserError(f"workspace snapshot request mismatch for {snapshot_id}")

        # Pre-validate every entry before writing anything into the worktree.
        prepared_files: list[tuple[Path, str, bytes]] = []
        prepared_deleted: list[Path] = []
        all_paths: set[str] = set()
        total_bytes = 0
        for rel_str, b64_val in files.items():
            safe_rel = _safe_rel_posix(rel_str)
            if safe_rel is None:
                raise UserError("unsafe workspace snapshot path")
            posix = safe_rel.as_posix()
            try:
                raw_bytes = base64.b64decode(b64_val, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise UserError("corrupt workspace snapshot payload") from exc
            total_bytes += len(raw_bytes)
            if total_bytes > self.MAX_SNAPSHOT_BYTES:
                raise UserError("workspace snapshot exceeds size limit")
            if posix in all_paths:
                raise UserError("workspace snapshot path conflict")
            all_paths.add(posix)
            prepared_files.append((safe_rel, posix, raw_bytes))
        for rel_str in deleted:
            safe_rel = _safe_rel_posix(rel_str)
            if safe_rel is None:
                raise UserError("unsafe workspace snapshot path")
            posix = safe_rel.as_posix()
            if posix in all_paths:
                raise UserError("workspace snapshot path conflict")
            all_paths.add(posix)
            prepared_deleted.append(safe_rel)
        for posix in all_paths:
            parts = PurePosixPath(posix).parts
            for i in range(1, len(parts)):
                if "/".join(parts[:i]) in all_paths:
                    raise UserError("workspace snapshot path conflict")

        target_path = Path(target_worktree)
        if _is_reparse_or_symlink(target_path):
            raise UserError("workspace snapshot target cannot be a symlink or junction")
        dst_root = target_path.resolve()
        if not dst_root.is_dir():
            raise UserError("workspace snapshot target is not a directory")

        def checked_destination(safe_rel: Path, *, for_delete: bool = False) -> Path:
            cur = dst_root
            parts = safe_rel.parts
            for index, part in enumerate(parts):
                cur = cur / part
                if os.path.lexists(cur):
                    if _is_reparse_or_symlink(cur):
                        raise UserError("workspace snapshot target contains symlink or junction")
                    if index < len(parts) - 1 and not cur.is_dir():
                        raise UserError("workspace snapshot path conflict")
                    if index == len(parts) - 1 and cur.is_dir():
                        raise UserError("workspace snapshot path conflict")
                resolved = cur.resolve(strict=False)
                if not resolved.is_relative_to(dst_root):
                    raise UserError("workspace snapshot target escapes worktree")
            return cur

        destinations: list[tuple[Path, bytes]] = []
        for safe_rel, _posix, raw_bytes in prepared_files:
            destinations.append((checked_destination(safe_rel), raw_bytes))
        delete_targets: list[Path] = []
        for safe_rel in prepared_deleted:
            delete_targets.append(checked_destination(safe_rel, for_delete=True))

        applied = 0
        written: list[tuple[Path, bytes | None]] = []
        created_dirs: list[Path] = []
        removed: list[tuple[Path, bytes]] = []
        try:
            for dst_file, raw_bytes in destinations:
                missing: list[Path] = []
                cur = dst_file.parent
                while not cur.exists():
                    missing.append(cur)
                    cur = cur.parent
                for directory in reversed(missing):
                    directory.mkdir()
                    created_dirs.append(directory)
                original = dst_file.read_bytes() if dst_file.is_file() else None
                tmp = dst_file.with_name(f".{dst_file.name}.sa-tmp-{uuid.uuid4().hex[:8]}")
                try:
                    tmp.write_bytes(raw_bytes)
                    os.replace(tmp, dst_file)
                except Exception:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
                    raise
                written.append((dst_file, original))
                applied += 1
            for dst_file in delete_targets:
                if dst_file.is_file() and not _is_reparse_or_symlink(dst_file):
                    original = dst_file.read_bytes()
                    dst_file.unlink()
                    removed.append((dst_file, original))
                    applied += 1
        except Exception:
            for dst_file, original in reversed(written):
                try:
                    if original is None:
                        if dst_file.exists():
                            dst_file.unlink()
                    else:
                        dst_file.write_bytes(original)
                except OSError:
                    pass
            for dst_file, original in reversed(removed):
                try:
                    dst_file.write_bytes(original)
                except OSError:
                    pass
            for directory in reversed(created_dirs):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            raise
        return applied
