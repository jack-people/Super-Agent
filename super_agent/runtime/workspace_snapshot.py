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

from . import delivery_storage as assets
from .shared_storage import check_volume, directory, publish_once, read_file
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
    if norm.startswith("/") or ":" in norm or any(ord(c) < 32 for c in norm):
        return None
    pure = PurePosixPath(norm)
    parts = pure.parts
    if pure.is_absolute() or not parts or any(
            p.casefold() == ".git" or p.endswith((" ", ".")) or
            re.fullmatch(r"(?i)(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", p) for p in parts):
        return None
    return Path(*parts)


def _safe_rel_posix(name: str) -> Path | None:
    rel = safe_relative_posix_path(name)
    return rel if rel and rel.as_posix() == name else None


def _serialize(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _v2_digest(data):
    return hashlib.sha256(_serialize({k: v for k, v in data.items() if k not in ("snapshot_id", "sha256")})).hexdigest()


class WorkspaceSnapshotStore:
    """Capture and restore dirty Git worktree changes as integrity-checked portable JSON bundles."""

    MAX_SNAPSHOT_BYTES = 10_000_000

    def __init__(self, root_dir: Path, *, storage_id="", policies=None, floor_mb=0):
        self.policies = policies or {}
        self.floor_mb = floor_mb
        self.storage_id = storage_id
        root = Path(root_dir).expanduser()
        self.root_dir = root.absolute() if storage_id else root.resolve()

    def _check(self):
        if self.storage_id:
            check_volume(self.root_dir, "artifacts", self.storage_id)
        else:
            directory(self.root_dir)

    def uri(self, snapshot_id):
        if self.storage_id:
            return "snapshot:" + snapshot_id
        return str(assets.manifest_path(self.root_dir, snapshot_id))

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

        # One NUL-delimited inventory for both the clean check and capture.
        # Explicit inventory also covers status.showUntrackedFiles=no.
        porcelain_z = subprocess.run(
            [git_bin, "-C", str(wt_root), "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True, text=False, timeout=15, shell=False,
        )
        if porcelain_z.returncode:
            raise WorkspaceSnapshotIncomplete(["status_unavailable"])
        if not porcelain_z.stdout and not (include_unchanged and self.storage_id):
            return None

        head_proc = subprocess.run(
            [git_bin, "-C", str(wt_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, shell=False,
        )
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

        if not _SHA_RE.fullmatch(head_sha) or (self.storage_id and base_commit and head_sha != base_commit):
            raise WorkspaceSnapshotIncomplete(["baseline_mismatch"])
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

        candidate_paths: list[str] = []
        if porcelain_z.stdout:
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
                        if safe_orig is None:
                            incomplete.append("unsafe_path")
                        elif safe_orig.as_posix() not in deleted_set:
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

        hashes: dict[str, str] = {}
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
            if src_file != candidate_path or not src_file.is_relative_to(wt_root):
                incomplete.append("path_escape")
                continue
            if not src_file.is_file():
                incomplete.append("non_regular_file")
                continue
            try:
                with src_file.open("rb") as handle:
                    raw_bytes = handle.read(self.MAX_SNAPSHOT_BYTES - total_bytes + 1)
            except OSError:
                incomplete.append("unreadable_file")
                continue
            if total_bytes + len(raw_bytes) > self.MAX_SNAPSHOT_BYTES:
                incomplete.append("capacity_exceeded")
                capacity_exceeded = True
                break
            hashes[posix] = hashlib.sha256(raw_bytes).hexdigest()
            total_bytes += len(raw_bytes)
            files[posix] = base64.b64encode(raw_bytes).decode("ascii")

        # A partial bundle must never be reported as a complete recovery point.
        if incomplete or capacity_exceeded:
            raise WorkspaceSnapshotIncomplete(incomplete or ["capacity_exceeded"])
        if not files and not deleted:
            return None

        owner = self._owner_block(project_id, binding_version, base_commit, ticket_id)
        return self._publish(files, deleted, hashes, head_sha, owner, attempt, request_id, include_unchanged)

    def capture_bundle(self, bundle, tracked, head, *, ticket, attempt, assignment, binding):
        """Checkpoint the sandbox view without writing unverified edits into the worktree."""
        if not bundle or sum(map(len, bundle.values())) > self.MAX_SNAPSHOT_BYTES:
            raise WorkspaceSnapshotIncomplete(["empty_or_oversized_bundle"])
        if not _SHA_RE.fullmatch(head) or (binding and head != binding.base_commit):
            raise WorkspaceSnapshotIncomplete(["baseline_mismatch"])
        owner = self._owner_block(binding.project_id if binding else "", binding.binding_version if binding else 0,
                                  binding.base_commit if binding else "", ticket)
        files = {name: base64.b64encode(raw).decode("ascii") for name, raw in bundle.items()}
        hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in bundle.items()}
        return self._publish(files, sorted(set(tracked) - files.keys()), hashes, head, owner,
                             attempt, f"{ticket}:{assignment}", True)

    def _publish(self, files, deleted, hashes, head_sha, owner, attempt, request_id, include_unchanged):
        ticket_id = owner["ticket_id"]
        payload = {
            "format": 2,
            "scope": "full" if include_unchanged else "delta",
            "file_sha256": hashes,
            "ticket_id": ticket_id,
            "attempt": attempt,
            "head_sha": head_sha,
            "request_id": str(request_id or ""),
            "complete": True,
            "owner": owner,
            "files": files,
            "deleted": sorted(deleted),
        }
        manifest_sha = _v2_digest(payload)
        project = owner["project_id"]
        policy = self.policies.get(project) if include_unchanged else None
        snapshot_id = "snap-v2-" + (project + "-" if policy else "") + manifest_sha
        payload.update(snapshot_id=snapshot_id, sha256=manifest_sha)
        encoded = _serialize(payload)
        if len(encoded) > 16_000_000:
            raise WorkspaceSnapshotIncomplete(["manifest_size"])
        prepared, _ = self._prepare_entries(payload)
        if not self.storage_id:
            self.root_dir.mkdir(parents=True, exist_ok=True)
        from ..infrastructure.execution_lease import publication
        target = assets.manifest_path(self.root_dir, snapshot_id)
        if policy:
            if len(files) > 10000:
                raise WorkspaceSnapshotIncomplete(["file_count"])
            compact = _serialize({k: v for k, v in payload.items() if k != "files"})
            blobs = {hashes[name]: raw for _, name, raw in prepared}
            assets.publish(target, compact, blobs, policy["quota_bytes"], self.floor_mb, self._check)
        else:
            publish_once(target, encoded, guard=publication, check=self._check)
        return {
            "snapshot_id": snapshot_id,
            "uri": self.uri(snapshot_id),
            "sha256": manifest_sha,
            "file_count": len(files) + len(deleted),
            "request_id": str(request_id or ""),
        }

    def manifest(
        self,
        snapshot_id: str,
        *,
        expected_project_id: str | None = None,
        expected_base_commit: str | None = None,
        expected_ticket_id: str | None = None,
        expected_binding_version: int | None = None,
        expected_digest: str | None = None,
        expected_request_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(snapshot_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", snapshot_id):
            raise UserError("invalid snapshot_id")
        self._check()
        try:
            target = assets.manifest_path(self.root_dir, snapshot_id)
            directory(target.parent)
            raw = read_file(target, 16_000_000)
            data = json.loads(raw.decode("utf-8"))
        except FileNotFoundError as exc:
            raise UserError(f"workspace snapshot not found: {snapshot_id}") from exc
        except (OSError, ValueError, RecursionError) as exc:
            raise UserError("corrupt workspace snapshot manifest") from exc
        if not isinstance(data, dict):
            raise UserError("corrupt workspace snapshot manifest")
        if str(data.get("snapshot_id") or "") != snapshot_id:
            raise UserError(f"workspace snapshot manifest identity mismatch for {snapshot_id}")
        if data.get("complete") is False:
            raise UserError(f"workspace snapshot is incomplete: {snapshot_id}")
        compact = assets.VERSION.fullmatch(snapshot_id)
        if compact:
            if ("files" in data or data.get("scope") != "full" or _serialize(data) != raw
                    or not isinstance(data.get("owner"), dict) or data["owner"].get("project_id") != compact[1]
                    or expected_project_id is not None and expected_project_id != compact[1]):
                raise UserError("invalid project delivery manifest")
            try:
                data["files"] = assets.expand(target.parent, data.get("file_sha256"), self.MAX_SNAPSHOT_BYTES)
            except OSError as exc:
                raise UserError("missing delivery object") from exc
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
        if snapshot_id.startswith("snap-v2-") or "format" in data:
            actual_sha = _v2_digest(data)
            if (snapshot_id != "snap-v2-" + (compact[1] + "-" if compact else "") + actual_sha
                    or (not compact and _serialize(data) != raw)
                    or data.get("format") != 2 or data.get("complete") is not True
                    or data.get("scope") not in ("full", "delta") or not head_sha
                    or not owner_ticket or not manifest_ticket or not (files or deleted)):
                raise UserError("workspace snapshot integrity mismatch")
        else:
            actual_sha = self._compute_manifest_digest(files, deleted, owner)
        if actual_sha != expected_sha:
            raise UserError(f"workspace snapshot integrity mismatch for {snapshot_id}")
        if expected_digest is not None:
            if not str(expected_digest or "") or str(expected_digest) != actual_sha:
                raise UserError(f"workspace snapshot trusted digest mismatch for {snapshot_id}")
        if expected_request_id is not None:
            recorded_request = str(data.get("request_id") or "")
            if not recorded_request or recorded_request != str(expected_request_id):
                raise UserError(f"workspace snapshot request mismatch for {snapshot_id}")

        if data.get("format") == 2:
            self._prepare_entries(data)
        return data

    def _prepare_entries(self, data):
        files, deleted = data["files"], data["deleted"]
        hashes = data.get("file_sha256")
        if data.get("format") == 2 and (not isinstance(hashes, dict) or hashes.keys() != files.keys()):
            raise UserError("workspace snapshot missing file digest")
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
            if hashes is not None and hashlib.sha256(raw_bytes).hexdigest() != hashes[posix]:
                raise UserError("workspace snapshot file digest mismatch")
            if posix.casefold() in all_paths:
                raise UserError("workspace snapshot path conflict")
            all_paths.add(posix.casefold())
            prepared_files.append((safe_rel, posix, raw_bytes))
        for rel_str in deleted:
            safe_rel = _safe_rel_posix(rel_str)
            if safe_rel is None:
                raise UserError("unsafe workspace snapshot path")
            posix = safe_rel.as_posix()
            if posix.casefold() in all_paths:
                raise UserError("workspace snapshot path conflict")
            all_paths.add(posix.casefold())
            prepared_deleted.append(safe_rel)
        for posix in all_paths:
            parts = PurePosixPath(posix).parts
            for i in range(1, len(parts)):
                if "/".join(parts[:i]) in all_paths:
                    raise UserError("workspace snapshot path conflict")

        return prepared_files, prepared_deleted

    def restore(self, snapshot_id: str, target_worktree: Path, *, expected_head=None, **expectations) -> int:
        data = self.manifest(snapshot_id, **expectations)
        if expected_head and data.get("head_sha") != expected_head:
            raise UserError("workspace snapshot baseline mismatch")
        prepared_files, prepared_deleted = self._prepare_entries(data)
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
