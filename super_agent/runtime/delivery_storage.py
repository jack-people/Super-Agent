"""Project-scoped content storage. A version becomes visible at its manifest commit."""
from contextlib import contextmanager
import base64
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import zipfile

from ..domain.errors import UserError
from ..infrastructure import execution_lease
from ..infrastructure.process_lock import StateLock
from .shared_storage import directory, publish_once, read_file, sync_dir, write_file

VERSION = re.compile(r"snap-v2-([0-9a-f]{32})-([0-9a-f]{64})")
PACK = "initial.zip"
OBJECT = re.compile(r"[0-9a-f]{64}(\.json)?|initial\.zip")


class StorageLimit(UserError):
    pass


def vault(root, project, *, copies=False):
    if not re.fullmatch(r"[a-f0-9]{32}", project):
        raise UserError("invalid storage project")
    return root / (("copies-" if copies else "assets-") + project)


def manifest_path(root, version):
    match = VERSION.fullmatch(version)
    if match:
        return vault(root, match[1]) / (match[2] + ".json")
    return root / (version + ".json")


def available(root):
    # Newly provisioned projects may not have written any assets yet.
    current = Path(root)
    while not os.path.lexists(current) and current != current.parent:
        current = current.parent
    directory(current)
    return shutil.disk_usage(current).free


def check_space(root, size, floor_mb):
    if available(root) < size + floor_mb * 2**20:
        raise StorageLimit("storage_low")


def export_usage(folder):
    """Count user copies, including user edits. Never follow links or remove them."""
    if not os.path.lexists(folder):
        return 0
    pending = [folder]
    total = 0
    while pending:
        root = pending.pop()
        directory(root)
        with os.scandir(root) as entries:
            for item in entries:
                if root == folder and item.name == ".writer":
                    continue
                info = item.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise UserError("redirected export")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(item))
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                else:
                    raise UserError("unexpected export file")
    return total


def inventory(folder, *, sampling=False):
    """Count even unreferenced objects left by interrupted publications."""
    if not os.path.lexists(folder):
        return {}
    directory(folder)
    result = {}
    with os.scandir(folder) as entries:
        for item in entries:
            if item.name == ".writer" or item.name.startswith(".upload-"):
                continue
            # Windows DirEntry.stat reports zero for st_nlink. A POSIX
            # publication can briefly still have its private staging link.
            info = item.stat(follow_symlinks=False) if sampling else os.stat(item, follow_symlinks=False)
            if (not OBJECT.fullmatch(item.name) or not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400 or not sampling and info.st_nlink != 1):
                raise UserError("unexpected delivery storage object")
            result[item.name] = info.st_size
    return result


@contextmanager
def writer(folder):
    directory(folder)
    lockfile = folder / ".writer"
    deadline = time.monotonic() + 30
    while True:
        if os.path.lexists(lockfile):
            info = lockfile.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise UserError("invalid storage lock")
        try:
            lock = StateLock(folder, ".writer")
            break
        except UserError:
            if time.monotonic() >= deadline:
                raise StorageLimit("delivery_storage_busy") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.close()


def _read_blob(path, limit):
    # One lstat per object also covers links and Windows reparse points.
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1 or info.st_size > limit):
        raise UserError("invalid delivery object")
    with path.open("rb") as stream:
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise UserError("changed delivery object")
    return data


def _pack(blobs):
    """One immutable project seed, not an export. Its entries have no paths."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for digest, data in sorted(blobs.items()):
            archive.writestr(zipfile.ZipInfo(digest), data)
    return buffer.getvalue()


def packed(folder):
    # Avoid hundreds of independent opens on each publication and restore.
    # Read only bounded, uncompressed entries in memory, never extract paths.
    try:
        data = _read_blob(folder / PACK, 16_000_000)
    except FileNotFoundError:
        return {}
    contents = {}
    remaining = 10_000_000
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if not 1 <= len(archive.infolist()) <= 10000:
                raise UserError("invalid delivery pack")
            for entry in archive.infolist():
                if (entry.compress_type != zipfile.ZIP_STORED or entry.flag_bits & 1
                        or entry.file_size != entry.compress_size or entry.file_size > remaining
                        or entry.filename in contents or not re.fullmatch("[0-9a-f]{64}", entry.filename)):
                    raise UserError("invalid packed object")
                raw = archive.read(entry)
                if hashlib.sha256(raw).hexdigest() != entry.filename:
                    raise UserError("corrupt packed object")
                remaining -= len(raw)
                contents[entry.filename] = raw
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, ValueError, EOFError) as exc:
        raise UserError("corrupt delivery pack") from exc
    return contents


def publish(target, manifest, blobs, quota, floor_mb, check):
    """Serialize quota admission with publication across processes sharing this volume."""
    folder = target.parent
    check()
    folder.mkdir(exist_ok=True)
    sync_dir(folder.parent)
    with writer(folder):
        check()
        known = inventory(folder)
        seed = packed(folder)
        pending = {}
        for digest, data in blobs.items():
            if not re.fullmatch("[0-9a-f]{64}", digest) or hashlib.sha256(data).hexdigest() != digest:
                raise UserError("invalid delivery object")
            if digest in seed:
                if digest in known or seed[digest] != data:
                    raise UserError("inconsistent delivery object")
            elif digest not in known:
                pending[digest] = data
            elif _read_blob(folder / digest, len(data)) != data:
                raise UserError("immutable delivery object mismatch")
        if target.name in known:
            if pending or read_file(target, len(manifest)) != manifest:
                raise UserError("incomplete stored delivery")
            return
        if not known and len(pending) >= 32:
            pending = {PACK: _pack(pending)}
        extra = len(manifest) + sum(map(len, pending.values()))
        if sum(known.values()) + extra > quota:
            raise StorageLimit("delivery_quota_exceeded")
        check_space(folder, extra, floor_mb)
        # No database lock during content writes. Publish in small fenced batches,
        # then verify durable bytes before installing the only visible version.
        if pending:
            with tempfile.TemporaryDirectory(dir=folder, prefix=".upload-") as tmp:
                stage = Path(tmp)
                names = list(pending)
                for name in names:
                    write_file(stage / name, pending[name])
                for offset in range(0, len(names), 32):
                    check()
                    directory(folder)
                    with execution_lease.publication():
                        for name in names[offset:offset+32]:
                            if os.name == "nt":
                                (stage / name).rename(folder / name)
                            else:
                                os.link(stage / name, folder / name)
                                (stage / name).unlink()
                sync_dir(folder)
            for name, raw in pending.items():
                if _read_blob(folder / name, len(raw)) != raw:
                    raise UserError("delivery readback mismatch")
        publish_once(target, manifest, guard=execution_lease.publication, check=check)


def expand(folder, index, limit):
    """Rebuild the exact original logical snapshot. Never use a supplied filesystem path."""
    directory(folder)
    if not isinstance(index, dict) or len(index) > 10000:
        raise UserError("invalid delivery file index")
    files = {}
    seed = packed(folder)
    for name, digest in index.items():
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise UserError("invalid delivery digest")
        raw = seed[digest] if digest in seed else _read_blob(folder / digest, limit)
        if len(raw) > limit or hashlib.sha256(raw).hexdigest() != digest:
            raise UserError("delivery object integrity mismatch")
        files[name] = base64.b64encode(raw).decode("ascii")
        limit -= len(raw)
    return files
