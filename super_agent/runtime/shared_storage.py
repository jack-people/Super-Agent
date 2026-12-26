"""Write-once files on trusted shared volumes. No implicit mount provisioning."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

from ..domain.errors import UserError


class SharedCheckpointError(RuntimeError):
    """The last confirmed checkpoint remains authoritative. Stop further model calls."""


def redirected(path: Path) -> bool:
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def directory(root: Path) -> None:
    if not root.is_dir() or redirected(root) or root.resolve(strict=True) != root.absolute():
        raise UserError("storage directory missing or redirected")


def read_file(path: Path, limit: int) -> bytes:
    if redirected(path) or not path.is_file() or path.stat().st_size > limit:
        raise UserError("invalid storage object")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise UserError("oversized storage object")
    return data


def sync_dir(root: Path) -> None:
    if os.name != "nt":
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_file(target: Path, data: bytes) -> None:
    with target.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def publish_once(target: Path, data: bytes, *, guard=nullcontext, check=None) -> None:
    """Never replace the winner of a race, even when its bytes are corrupt."""
    def verify(path):
        if read_file(path, len(data)) != data:
            raise UserError("immutable storage object mismatch")

    directory(target.parent)
    if check:
        check()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".upload-") as tmp:
        stage = Path(tmp) / "data"
        write_file(stage, data)
        verify(stage)
        with guard():
            if check:
                check()
            try:
                if os.name == "nt":
                    # Windows rename fails on an existing destination. POSIX rename replaces it.
                    stage.rename(target)
                else:
                    os.link(stage, target)
            except FileExistsError:
                pass
        # Flush and read back outside the assignment transaction. The caller
        # still has to commit the reference under its own database fence.
        sync_dir(target.parent)
        verify(target)
        if check:
            check()


def _marker(root, role):
    return root / f".super-agent-{role}-v1.json"


def check_volume(root: Path, role: str, storage_id: str, commit: str | None = None) -> str:
    directory(root)
    record = json.loads(read_file(_marker(root, role), 512))
    if (not isinstance(record, dict) or record.get("role") != role
            or not re.fullmatch("[0-9a-f]{32}", storage_id) or record.get("id") != storage_id
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", str(record.get("baseline", "")))
            or (commit is not None and record["baseline"] != commit)):
        raise UserError("shared storage identity or baseline mismatch")
    return record["baseline"]


def initialize_storage(state: Path, artifacts: Path, commit: str) -> str:
    """Offline provisioning only. Resume an interrupted initialization from state."""
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        raise UserError("invalid baseline commit")
    for root in (state, artifacts):
        if not root.is_absolute() or ".." in root.parts:
            raise UserError("absolute storage path required")
        directory(root)
    anchor = _marker(state, "state")
    storage_id = uuid.uuid4().hex
    if anchor.exists():
        storage_id = json.loads(read_file(anchor, 512))["id"]
        check_volume(state, "state", storage_id, commit)
    output = state / "out"
    roots = [(state, "state"), (artifacts, "artifacts"), (output, "output")]
    for root, role in roots:
        if _marker(root, role).exists():
            check_volume(root, role, storage_id, commit)
    output.mkdir(exist_ok=True)
    for root, role in roots:
        record = {"id": storage_id, "role": role, "baseline": commit}
        publish_once(_marker(root, role), json.dumps(record, sort_keys=True).encode())
    return storage_id


def publish_report(root, storage_id, content, digest):
    from ..infrastructure.execution_lease import publication
    if hashlib.sha256(content).hexdigest() != digest or len(content) > 16_000_000:
        raise UserError("invalid execution report")
    publish_once(root / f"report-{digest}.json", content, guard=publication,
                 check=lambda: check_volume(root, "artifacts", storage_id))
    return "report:sha256:" + digest


def read_report(root, storage_id, uri, digest, ticket):
    check_volume(root, "artifacts", storage_id)
    if not re.fullmatch("[0-9a-f]{64}", digest) or uri != "report:sha256:" + digest:
        raise UserError("invalid execution report reference")
    content = read_file(root / f"report-{digest}.json", 16_000_000)
    if hashlib.sha256(content).hexdigest() != digest:
        raise UserError("execution report integrity mismatch")
    report = json.loads(content)
    if not isinstance(report, dict) or report.get("task_id") != ticket:
        raise UserError("execution report owner mismatch")
    return report
