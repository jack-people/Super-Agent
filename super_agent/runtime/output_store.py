"""Publish only the verified exportable snapshot, never the worker's repository."""
from contextlib import nullcontext
import errno
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
import zipfile

from ..application.context_builder import redact_sensitive_text
from ..domain.errors import UserError
from .delivery_storage import StorageLimit, check_space, export_usage, vault, writer
from .shared_storage import check_volume, directory, read_file, redirected, sync_dir, write_file
from .workspace_snapshot import safe_relative_posix_path


def temporary_conflict(exc):
    return (exc.errno in (errno.EBUSY, errno.EAGAIN, errno.EINTR)
            or getattr(exc, "winerror", None) in (5, 32, 33))


def archive_bytes(files):
    if not files:
        raise UserError("没有可导出的安全文件。")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in sorted(files):
            rel = safe_relative_posix_path(name)
            if not rel or rel.as_posix() != name:
                raise UserError("快照包含不安全的文件名。")
            # Stable bytes across OS, clock and zlib versions. The snapshot is size bounded.
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, files[name])
    return buf.getvalue()


class OutputStore:
    def __init__(self, root, *, storage_id=""):
        self.storage_id = storage_id
        self.root = Path(root).absolute() if storage_id else Path(root).resolve()
        if not storage_id:
            self.root.mkdir(parents=True, exist_ok=True)
        self._check()

    def _check(self):
        if self.storage_id:
            commit = check_volume(self.root.parent, "state", self.storage_id)
            check_volume(self.root, "output", self.storage_id, commit)
        else:
            directory(self.root)

    @staticmethod
    def _verify(root, objects, *, editable_copy=False):
        directory(root)
        # A single-node project/ is the user's editable copy. Only the
        # published ZIP and manifest are authoritative on subsequent opens.
        if editable_copy:
            directory(root / "project")
        expected = {name for name in objects if not (editable_copy and name.startswith("project/"))}
        folders = {parent.as_posix() for name in expected for parent in Path(name).parents if parent.parts}
        pending = [root]
        while pending:
            for item in pending.pop().iterdir():
                rel = item.relative_to(root).as_posix()
                if redirected(item):
                    raise UserError("交付目录包含重定向。")
                if editable_copy and rel == "project":
                    continue
                if rel in folders and item.is_dir():
                    pending.append(item)
                elif rel in expected and read_file(item, len(objects[rel])) == objects[rel]:
                    expected.remove(rel)
                else:
                    raise UserError("交付文件校验失败，未覆盖。")
        if expected:
            raise UserError("交付文件缺失，未覆盖。")

    def publish(self, goal, work_id, number, ticket, digest, files, *, guard=None, floor_mb=None, restore="",
                export_project="", export_quota=None):
        if (not all(re.fullmatch("[a-f0-9]{32}", value) for value in (work_id, ticket))
                or not re.fullmatch("[a-f0-9]{64}", digest) or type(number) is not int or number < 1):
            raise UserError("交付版本信息无效。")
        title = re.sub(r"[^\w-]+", "-", redact_sensitive_text(goal, max_chars=120))[:32].strip("-_") or "项目"
        project = (vault(self.root, export_project, copies=True) if export_quota is not None
                   else self.root / f"{title}-{work_id[:8]}")
        version = project / f"v{number:03d}-{ticket[:8]}-{digest[:12]}"
        if restore:
            if not re.fullmatch("[a-f0-9]{32}", restore):
                raise UserError("恢复标识无效。")
            version = project / ("restore-" + restore)
        self._check()
        package = archive_bytes(files)
        objects = {"delivery.zip": package, **{"project/" + name: content for name, content in files.items()}}
        record = {"format": 1, "ticket": ticket, "work": work_id, "version": number, "snapshot_sha256": digest,
                  "files": {name: {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
                            for name, content in objects.items()}}
        objects["manifest.json"] = json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
        project.mkdir(exist_ok=True)
        directory(project)
        sync_dir(self.root)
        with writer(project) if export_quota is not None else nullcontext():
            if not version.exists():
                size = sum(map(len, objects.values()))
                if export_quota is not None and export_usage(project) + size > export_quota:
                    raise StorageLimit("delivery_export_quota_exceeded")
                if floor_mb is not None:
                    check_space(self.root, size, floor_mb)
            self._install(project, version, objects, restore, guard)
        return version

    def _install(self, project, version, objects, restore, guard):
        with tempfile.TemporaryDirectory(dir=project, prefix=".staging-") as tmp:
            stage = Path(tmp) / "bundle"
            if not version.exists():
                stage.mkdir()
                parents = {parent for name in objects for parent in (stage / name).parents
                           if parent.is_relative_to(stage)}
                ordered = sorted(parents, key=lambda p: len(p.parts))
                for parent in ordered:
                    if parent != stage:
                        parent.mkdir(exist_ok=True)
                for name, content in objects.items():
                    write_file(stage / name, content)
                for parent in reversed(ordered):
                    sync_dir(parent)
                self._verify(stage, objects)
            self._commit(stage, version, objects, guard)
            sync_dir(project)
            self._verify(version, objects, editable_copy=not (self.storage_id or restore))

    def _commit(self, stage, version, objects, guard):
        # Windows scanners can have a just-written file open. Rebuilding the
        # entire tree on every attempt also restarts that conflict. Wait with
        # no transaction held, and recheck both the bundle and publication grant.
        # Repeated Windows exports of large trees can need several seconds
        # before a rename succeeds. Keep both the count and total wait bounded.
        delays = (0.15, 2.0, 4.0, 6.0) if os.name == "nt" else (0.15, 0.5, 1.0, 2.0)
        for delay in (*delays, None):
            with guard() if guard else nullcontext():
                self._check()
                directory(version.parent)
                if version.exists():
                    return
                try:
                    stage.rename(version)
                    return
                except OSError as exc:
                    if version.exists():
                        return
                    if delay is None or not temporary_conflict(exc):
                        raise
                    logging.info("Transient delivery rename conflict (code=%s)",
                                 getattr(exc, "winerror", None) or exc.errno)
            # Reopening hundreds of files can itself trigger a new round of
            # Windows sharing conflicts. Leave a quiet interval *after* the
            # readback, then re-acquire the grant. _install verifies the final
            # directory byte for byte before returning it to the caller.
            self._verify(stage, objects)
            time.sleep(delay)
