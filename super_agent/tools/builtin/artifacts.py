"""Bounded ephemeral output storage and task-local read cache."""
import copy
import json
import tempfile
import subprocess
import uuid

from ..base import ToolBase
from ..context import run_sandbox_python
from ..permissions import revalidate_permissions
from ..result import ToolResult

MAX_BYTES = 8 * 1024 * 1024


def archive(context, text, permissions):
    data = text.encode("utf-8")
    if len(data) > MAX_BYTES:
        return None
    entries = context.extras.setdefault("artifacts", {})
    while entries and sum(entry[2] for entry in entries.values()) + len(data) > MAX_BYTES:
        entries.pop(next(iter(entries)))[0].close()
    handle = tempfile.TemporaryFile()
    handle.write(data)
    key = uuid.uuid4().hex
    entries[key] = (handle, frozenset(permissions), len(data))
    return key


def close_artifacts(context):
    for handle, _, _ in context.extras.pop("artifacts", {}).values():
        handle.close()


class ReadArtifactTool(ToolBase):
    name = "read_artifact"
    description = "Read this task's long tool output by opaque artifact_id, using character offsets."
    required_permissions = frozenset({"workspace.read"})
    requires_sandbox = False
    has_side_effects = False
    parameters = {"type": "object", "properties": {
        "artifact_id": {"type": "string", "minLength": 1, "maxLength": 64},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 4000},
    }, "required": ["artifact_id"]}

    def execute(self, context, arguments):
        entry = context.extras.get("artifacts", {}).get(arguments["artifact_id"])
        if not entry or not entry[1] <= revalidate_permissions(context)[0]:
            raise PermissionError("Artifact unavailable for this task")
        handle = entry[0]
        handle.seek(0)
        text = handle.read().decode("utf-8")
        offset = arguments.get("offset", 0)
        page = text[offset:offset + arguments.get("limit", 2000)]
        while len(json.dumps(page, ensure_ascii=False)) > self.max_output_chars - 160:
            page = page[:len(page)//2]
        end = offset + len(page)
        return ToolResult.success({"content": page, "total_chars": len(text),
                                   "next_offset": end if end < len(text) else None})


# A separate sandbox probe detects changes made outside the tool registry.
_STAMP = r"""
import hashlib, os, stat, sys
h = hashlib.sha256()
def add(path):
    info = os.lstat(path)
    h.update(repr((path, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)).encode())
def fail(error):
    raise error
if sys.argv[1]:
    path = sys.argv[1]
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.join(os.path.realpath("."), os.path.normpath(path))) or not stat.S_ISREG(os.lstat(path).st_mode):
        sys.exit(1)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
else:
    for parent, dirs, names in os.walk(".", onerror=fail):
        dirs.sort()
        for name in dirs + sorted(names):
            add(os.path.join(parent, name))
print(h.hexdigest())
"""


def cached_execute(context, tool, args):
    if not tool.read_only:
        context.invalidate()
        # Snapshot-bound check records stay in extras so the manager can classify
        # the evidence as stale (instead of silently missing) after a write.
        context.extras.pop("verification", None)
        return tool.execute(context, args)
    if tool.name not in ("list_files", "read_file", "search_text"):
        return tool.execute(context, args)
    path = ""
    if tool.name == "read_file":
        from .filesystem import safe_tool_path
        path, error = safe_tool_path(args.get("path"))
        if error:
            return error

    def stamp():
        try:
            res = run_sandbox_python(context, _STAMP, [path], timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None if res.get("exit_code") else str(res.get("stdout", "")).strip()

    key = tool.name + ":" + json.dumps(args, sort_keys=True)
    old = context.cache.get(key)
    version = stamp()
    if old and version and version == old[0]:
        return copy.deepcopy(old[1])
    result = tool.execute(context, args)
    if result.ok and version:
        if len(context.cache) >= 32:
            context.cache.clear()
        context.cache[key] = (version, copy.deepcopy(result))
    return result
