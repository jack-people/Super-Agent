"""Built-in workspace filesystem tools: list_files, read_file, write_file."""
from __future__ import annotations

import hashlib

from ...runtime.workspace_snapshot import safe_relative_posix_path
from ..base import ToolBase
from ..context import ToolContext, parse_helper_result, run_sandbox_python
from ..result import (
    INTERNAL_ERROR,
    INVALID_ARGUMENTS,
    NOT_TEXT_FILE,
    PATH_NOT_ALLOWED,
    ToolResult,
)

MAX_FILE_BYTES = 400_000
MAX_LIST_FILES = 300
MAX_LINE_CHARS = 2_000
READ_DEFAULT_LINES = 200
READ_MAX_LINES = 400
READ_CONTENT_BUDGET = 5_500


def truncate_middle(text: str, limit: int) -> tuple[str, bool]:
    """Keep head and tail of an overlong string, reporting whether it was cut."""
    if len(text) <= limit:
        return text, False
    if limit <= 40:
        return text[:limit], True
    half = (limit - 24) // 2
    return text[:half] + "\n...[truncated]...\n" + text[-half:], True


def safe_tool_path(raw: object, *, allow_root: bool = False) -> tuple[str | None, ToolResult | None]:
    """Validate a model-supplied workspace-relative path.

    Returns ``(relative_posix, None)`` on success or ``(None, ToolResult)``.
    Absolute paths, drive letters, NUL bytes, ``..`` traversal and any ``.git``
    component are rejected.  The host never joins this path with a host path.
    """
    if not isinstance(raw, str):
        return None, ToolResult.failure(INVALID_ARGUMENTS, "path must be a string")
    candidate = raw.strip().replace("\\", "/")
    if allow_root and candidate in ("", ".", "./"):
        return "", None
    safe = safe_relative_posix_path(candidate)
    if safe is None:
        return None, ToolResult.failure(PATH_NOT_ALLOWED, "path must stay inside the workspace")
    if any(part.casefold() == ".git" for part in safe.parts):
        return None, ToolResult.failure(PATH_NOT_ALLOWED, "the .git directory is not accessible")
    return safe.as_posix(), None


_LIST_FILES_SCRIPT = r"""
import json, os, sys
root = os.path.realpath(os.getcwd())
rel = sys.argv[1] if len(sys.argv) > 1 else ""
limit = 300
base = os.path.realpath(os.path.join(root, rel)) if rel else root
if not (base == root or base.startswith(root + os.sep)):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "path escapes workspace"})); sys.exit(0)
if os.path.islink(base):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic links are not listed"})); sys.exit(0)
if not os.path.exists(base):
    print(json.dumps({"ok": False, "code": "FILE_NOT_FOUND", "message": "path not found"})); sys.exit(0)
skip = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
if os.path.isfile(base):
    relp = os.path.relpath(base, root).replace(os.sep, "/")
    print(json.dumps({"ok": True, "path": relp, "files": [{"path": relp, "size": os.path.getsize(base)}],
                      "truncated": False, "limit": limit, "count": 1})); sys.exit(0)
files = []
truncated = False
for cur, dirs, names in os.walk(base, followlinks=False):
    dirs[:] = sorted(d for d in dirs if d not in skip and not os.path.islink(os.path.join(cur, d)))
    for name in sorted(names):
        full = os.path.join(cur, name)
        if os.path.islink(full):
            continue
        if len(files) >= limit:
            truncated = True
            break
        files.append({"path": os.path.relpath(full, root).replace(os.sep, "/"), "size": os.path.getsize(full)})
    if truncated:
        break
print(json.dumps({"ok": True, "path": rel or ".", "files": files, "truncated": truncated,
                  "limit": limit, "count": len(files)}))
"""

_READ_FILE_SCRIPT = r"""
import hashlib, json, os, sys
root = os.path.realpath(os.getcwd())
rel = sys.argv[1]
offset = max(0, int(sys.argv[2]))
limit = max(1, int(sys.argv[3]))
max_chars = int(sys.argv[4])
max_line = int(sys.argv[5])
parts = [p for p in rel.split("/") if p]
cur = root
for part in parts[:-1]:
    cur = os.path.join(cur, part)
    if os.path.islink(cur):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic link in path"})); sys.exit(0)
target = os.path.realpath(os.path.join(root, *parts))
if not target.startswith(root + os.sep):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "path escapes workspace"})); sys.exit(0)
if os.path.islink(target):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic links are not readable"})); sys.exit(0)
if not os.path.isfile(target):
    print(json.dumps({"ok": False, "code": "FILE_NOT_FOUND", "message": "file not found"})); sys.exit(0)
with open(target, "rb") as fh:
    raw = fh.read()
sha = hashlib.sha256(raw).hexdigest()
if b"\x00" in raw:
    print(json.dumps({"ok": False, "code": "NOT_TEXT_FILE", "message": "binary file is not text",
                      "sha256": sha, "size_bytes": len(raw)})); sys.exit(0)
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError:
    print(json.dumps({"ok": False, "code": "NOT_TEXT_FILE", "message": "file is not valid UTF-8 text",
                      "sha256": sha, "size_bytes": len(raw)})); sys.exit(0)
lines = text.splitlines()
total = len(lines)
base = {"ok": True, "path": rel, "total_lines": total, "sha256": sha, "size_bytes": len(raw)}
if total == 0:
    base.update({"start_line": 0, "end_line": 0, "content": "", "has_more": False,
                 "next_offset": None, "message": "empty file"})
    print(json.dumps(base)); sys.exit(0)
if offset >= total:
    base.update({"start_line": 0, "end_line": 0, "content": "", "has_more": False,
                 "next_offset": None, "message": "offset " + str(offset) + " is beyond end of file (" + str(total) + " lines)"})
    print(json.dumps(base)); sys.exit(0)
chunks = []
used = 0
end = offset
last_index = min(total, offset + limit)
for i in range(offset, last_index):
    line = lines[i]
    if len(line) > max_line:
        line = line[:max_line] + " ...[line truncated]"
    rendered = str(i + 1) + ": " + line
    extra = len(rendered) + (1 if chunks else 0)
    if chunks and used + extra > max_chars:
        break
    if not chunks and len(rendered) > max_chars:
        rendered = rendered[:max_chars]
    chunks.append(rendered)
    used += len(rendered) + (1 if len(chunks) > 1 else 0)
    end = i + 1
has_more = end < total
base.update({
    "start_line": offset + 1,
    "end_line": end,
    "content": "\n".join(chunks),
    "has_more": has_more,
    "next_offset": end if has_more else None,
})
print(json.dumps(base))
"""

_CHECK_WRITE_TARGET_SCRIPT = r"""
import json, os, sys
root = os.path.realpath(os.getcwd())
rel = sys.argv[1]
parts = [p for p in rel.split("/") if p]
cur = root
for part in parts[:-1]:
    cur = os.path.join(cur, part)
    if os.path.islink(cur):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic link in parent path"})); sys.exit(0)
    if os.path.exists(cur) and not os.path.isdir(cur):
        print(json.dumps({"ok": False, "code": "INVALID_ARGUMENTS", "message": "parent path is not a directory"})); sys.exit(0)
target = os.path.join(root, *parts)
if os.path.islink(target):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic links are not writable"})); sys.exit(0)
if os.path.isdir(target):
    print(json.dumps({"ok": False, "code": "INVALID_ARGUMENTS", "message": "target is a directory"})); sys.exit(0)
real_parent = os.path.realpath(os.path.dirname(target))
if not (real_parent == root or real_parent.startswith(root + os.sep)):
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "parent escapes workspace"})); sys.exit(0)
print(json.dumps({"ok": True}))
"""


class ListFilesTool(ToolBase):
    name = "list_files"
    description = "List files in the workspace (relative paths and sizes). Use before reading to discover layout."
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Optional subdirectory relative to the workspace root.",
                "maxLength": 300,
            },
        },
        "required": [],
    }
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 30.0
    max_output_chars = 12_000
    read_only = True
    requires_sandbox = True
    has_side_effects = False

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        raw_path = arguments.get("path", "")
        rel, error = safe_tool_path(raw_path, allow_root=True)
        if error:
            return error
        res = run_sandbox_python(context, _LIST_FILES_SCRIPT, [rel] if rel else [], timeout=20.0)
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            return ToolResult.failure(str(parsed.get("code") or INTERNAL_ERROR), str(parsed.get("message") or "list failed"))
        data = {
            "path": parsed.get("path", "."),
            "files": parsed.get("files", []),
            "count": parsed.get("count", len(parsed.get("files", []))),
            "limit": MAX_LIST_FILES,
            "truncated": bool(parsed.get("truncated")),
        }
        return ToolResult.success(data, truncated=bool(parsed.get("truncated")))


class ReadFileTool(ToolBase):
    name = "read_file"
    description = (
        "Read a UTF-8 text file from the workspace with line numbers. Returns total_lines, "
        "start_line, end_line, the whole-file sha256, content and has_more for pagination."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root.", "minLength": 1, "maxLength": 300},
            "offset": {"type": "integer", "description": "0-based first line to read (default 0).", "minimum": 0},
            "limit": {"type": "integer", "description": "Number of lines to read (default 200, max 400).", "minimum": 1, "maximum": READ_MAX_LINES},
        },
        "required": ["path"],
    }
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 30.0
    max_output_chars = 8_000
    read_only = True
    requires_sandbox = True
    has_side_effects = False

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        rel, error = safe_tool_path(arguments.get("path"))
        if error:
            return error
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", READ_DEFAULT_LINES)
        if type(offset) is not int or offset < 0:
            return ToolResult.failure(INVALID_ARGUMENTS, "offset must be a non-negative integer")
        if type(limit) is not int or limit < 1:
            return ToolResult.failure(INVALID_ARGUMENTS, "limit must be a positive integer")
        limit = min(limit, READ_MAX_LINES)
        res = run_sandbox_python(
            context,
            _READ_FILE_SCRIPT,
            [rel, str(offset), str(limit), str(READ_CONTENT_BUDGET), str(MAX_LINE_CHARS)],
            timeout=20.0,
        )
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            code = str(parsed.get("code") or INTERNAL_ERROR)
            data = {k: parsed[k] for k in ("sha256", "size_bytes") if k in parsed}
            if code == NOT_TEXT_FILE:
                data["path"] = rel
            return ToolResult.failure(code, str(parsed.get("message") or "read failed"), data=data or None)
        data = {
            "path": rel,
            "total_lines": parsed.get("total_lines", 0),
            "start_line": parsed.get("start_line", 0),
            "end_line": parsed.get("end_line", 0),
            "sha256": parsed.get("sha256"),
            "size_bytes": parsed.get("size_bytes"),
            "content": parsed.get("content", ""),
            "has_more": bool(parsed.get("has_more")),
            "next_offset": parsed.get("next_offset"),
        }
        if parsed.get("message"):
            data["message"] = parsed["message"]
        return ToolResult.success(data)


class WriteFileTool(ToolBase):
    name = "write_file"
    description = (
        "Create or overwrite a UTF-8 text file in the workspace with the COMPLETE new content. "
        "Parent directories are created automatically. Prefer edit_file for existing files."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root.", "minLength": 1, "maxLength": 300},
            "content": {"type": "string", "description": "Complete file content."},
        },
        "required": ["path", "content"],
    }
    required_permissions = frozenset({"workspace.write"})
    timeout_seconds = 30.0
    max_output_chars = 2_000
    read_only = False
    requires_sandbox = True
    has_side_effects = True

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        rel, error = safe_tool_path(arguments.get("path"))
        if error:
            return error
        content = arguments.get("content")
        if not isinstance(content, str):
            return ToolResult.failure(INVALID_ARGUMENTS, "content must be a string")
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            return ToolResult.failure(INVALID_ARGUMENTS, f"file content exceeds {MAX_FILE_BYTES} bytes")
        check = run_sandbox_python(context, _CHECK_WRITE_TARGET_SCRIPT, [rel], timeout=15.0)
        parsed, message = parse_helper_result(check)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            return ToolResult.failure(str(parsed.get("code") or PATH_NOT_ALLOWED), str(parsed.get("message") or "write rejected"))
        sandbox_id, client = context.require_sandbox()
        client.upload_files(sandbox_id, {rel: data})
        context.invalidate(rel)
        return ToolResult.success({"written": rel, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
