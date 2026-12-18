"""get_diff: compare sandbox files against the baseline uploaded at task start.

No Git repository is required in the sandbox.  The baseline is the upload
bundle captured by the executor before the run; the current state is read from
the sandbox.  Diff viewing never writes into the host worktree.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
from typing import Any

from ..base import ToolBase
from ..builtin.filesystem import safe_tool_path
from ..context import ToolContext, parse_helper_result, run_sandbox_python, upload_helper_request
from ..result import DIFF_TOO_LARGE, FILE_NOT_FOUND, INTERNAL_ERROR, INVALID_ARGUMENTS, ToolResult, serialize_for_model

SCAN_MAX_FILES = 5_000
FETCH_MAX_FILE_BYTES = 2_000_000
FETCH_MAX_TOTAL_BYTES = 2_000_000
SUMMARY_FETCH_LIMIT = 200
DEFAULT_PAGE = 50
MAX_PAGE = 200
MAX_CONTEXT_LINES = 20
DIFF_LINE_CHARS = 2_000

_DIFF_SCAN_SCRIPT = r"""
import hashlib, json, os, sys
max_files = int(sys.argv[1])
root = os.path.realpath(os.getcwd())
files = []
complete = True
reason = ""

def hash_file(path):
    digest = hashlib.sha256()
    size = 0
    binary = False
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            if not binary and size < 8192 and b"\x00" in chunk[:8192 - size]:
                binary = True
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size, binary

stopped = False
for cur, dirs, names in os.walk(root, followlinks=False):
    dirs[:] = sorted(d for d in dirs if d != ".git" and not os.path.islink(os.path.join(cur, d)))
    for name in sorted(names):
        full = os.path.join(cur, name)
        if name == ".git" or os.path.islink(full):
            continue
        if len(files) >= max_files:
            complete = False
            reason = "file_limit"
            stopped = True
            break
        try:
            if not os.path.isfile(full):
                continue
            sha, size, binary = hash_file(full)
        except OSError:
            complete = False
            reason = "read_error"
            continue
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        files.append({"path": rel, "size": size, "sha256": sha, "binary": binary})
    if stopped:
        break
files.sort(key=lambda item: item["path"])
print(json.dumps({"ok": True, "files": files, "complete": complete, "reason": reason}))
"""

_DIFF_FETCH_SCRIPT = r"""
import base64, hashlib, json, os, sys
req_path = sys.argv[1]
def cleanup_req():
    try:
        os.unlink(req_path)
    except OSError:
        pass
try:
    try:
        with open(req_path, encoding="utf-8") as fh:
            req = json.load(fh)
    except Exception:
        print(json.dumps({"ok": False, "code": "INTERNAL_ERROR", "message": "invalid request file"}))
        sys.exit(0)
    root = os.path.realpath(os.getcwd())
    max_file_bytes = int(req.get("max_file_bytes", 2000000))
    max_total_bytes = int(req.get("max_total_bytes", 2000000))
    out = {}
    used = 0
    for rel in req.get("paths", []):
        parts = [p for p in str(rel).split("/") if p]
        blocked = False
        cur = root
        for part in parts[:-1]:
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                blocked = True
                break
        if blocked:
            out[rel] = {"exists": False, "reason": "PATH_NOT_ALLOWED"}
            continue
        target = os.path.realpath(os.path.join(root, *parts)) if parts else root
        if not target.startswith(root + os.sep):
            out[rel] = {"exists": False, "reason": "PATH_NOT_ALLOWED"}
            continue
        if os.path.islink(target) or not os.path.isfile(target):
            out[rel] = {"exists": False}
            continue
        try:
            size = os.path.getsize(target)
            if size > max_file_bytes:
                with open(target, "rb") as fh:
                    head = fh.read(8192)
                    fh.seek(0)
                    digest = hashlib.sha256()
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        digest.update(chunk)
                out[rel] = {"exists": True, "size": size, "sha256": digest.hexdigest(),
                            "binary": b"\x00" in head, "content": None, "content_truncated": True}
                continue
            with open(target, "rb") as fh:
                raw = fh.read()
        except OSError:
            out[rel] = {"exists": False, "reason": "read_error"}
            continue
        binary = b"\x00" in raw[:8192]
        entry = {"exists": True, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                 "binary": binary, "content": None, "content_truncated": False}
        if not binary:
            if used + len(raw) > max_total_bytes:
                entry["content_truncated"] = True
            else:
                entry["content"] = base64.b64encode(raw).decode("ascii")
                used += len(raw)
        out[rel] = entry
    print(json.dumps({"ok": True, "files": out}))
finally:
    cleanup_req()
"""


def _is_binary(raw: bytes) -> bool:
    if b"\x00" in raw[:8192]:
        return True
    try:
        raw.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _lines_of(raw: bytes) -> list[str]:
    return raw.decode("utf-8").splitlines()


def _line_stats(old_lines: list[str], new_lines: list[str]) -> tuple[int, int]:
    added = removed = 0
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def _unified(old_lines: list[str], new_lines: list[str], path: str, context_lines: int) -> list[str]:
    return list(difflib.unified_diff(
        old_lines, new_lines, fromfile="a/" + path, tofile="b/" + path, n=context_lines, lineterm=""
    ))


class GetDiffTool(ToolBase):
    name = "get_diff"
    description = (
        "Show workspace changes against the baseline uploaded when the task started (no Git required). "
        "Without path: paginated list of added/modified/deleted files with line counts. "
        "With path: unified diff for that file (paginated via cursor). Binary files report type and size only."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Optional file path relative to the workspace root.", "maxLength": 300},
            "context_lines": {"type": "integer", "description": "Unified diff context lines (default 3, max 20).", "minimum": 0, "maximum": MAX_CONTEXT_LINES},
            "cursor": {"type": "string", "description": "Opaque next_cursor returned by a previous get_diff call.", "maxLength": 32},
            "limit": {"type": "integer", "description": "Files per page in summary mode (default 50, max 200).", "minimum": 1, "maximum": MAX_PAGE},
        },
        "required": [],
    }
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 30.0
    max_output_chars = 8_000
    read_only = True
    requires_sandbox = True
    has_side_effects = False

    def _parse_cursor(self, raw: Any) -> tuple[int | None, ToolResult | None]:
        if raw is None or raw == "":
            return 0, None
        if not isinstance(raw, str) or not raw.isdigit():
            return None, ToolResult.failure(INVALID_ARGUMENTS, "cursor is not valid for get_diff")
        return int(raw), None

    def _fetch(self, context: ToolContext, paths: list[str], *, max_file_bytes: int, max_total_bytes: int) -> tuple[dict | None, ToolResult | None]:
        if not paths:
            return {}, None
        request = {"paths": paths, "max_file_bytes": max_file_bytes, "max_total_bytes": max_total_bytes}
        try:
            request_name = upload_helper_request(context, request, prefix="diff")
        except Exception as exc:  # noqa: BLE001
            return None, ToolResult.failure(INTERNAL_ERROR, f"could not prepare diff request: {type(exc).__name__}")
        res = run_sandbox_python(context, _DIFF_FETCH_SCRIPT, [request_name], timeout=25.0)
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return None, ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            return None, ToolResult.failure(str(parsed.get("code") or INTERNAL_ERROR), str(parsed.get("message") or "diff fetch failed"))
        files = parsed.get("files")
        return (files if isinstance(files, dict) else {}), None

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        raw_path = arguments.get("path", "")
        if not isinstance(raw_path, str):
            return ToolResult.failure(INVALID_ARGUMENTS, "path must be a string")
        context_lines = arguments.get("context_lines", 3)
        if type(context_lines) is not int or not 0 <= context_lines <= MAX_CONTEXT_LINES:
            return ToolResult.failure(INVALID_ARGUMENTS, f"context_lines must be between 0 and {MAX_CONTEXT_LINES}")
        limit = arguments.get("limit", DEFAULT_PAGE)
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
            return ToolResult.failure(INVALID_ARGUMENTS, f"limit must be between 1 and {MAX_PAGE}")
        cursor, error = self._parse_cursor(arguments.get("cursor"))
        if error:
            return error
        baseline: dict[str, bytes] = dict(getattr(context, "baseline_files", {}) or {})
        if raw_path.strip():
            rel, error = safe_tool_path(raw_path)
            if error:
                return error
            return self._diff_path(context, rel, baseline, context_lines=context_lines, cursor=cursor)
        return self._diff_summary(context, baseline, cursor=cursor, limit=limit)

    def _diff_path(self, context: ToolContext, rel: str, baseline: dict[str, bytes], *, context_lines: int, cursor: int) -> ToolResult:
        max_file_bytes = int(context.extras.get("diff_max_file_bytes", FETCH_MAX_FILE_BYTES))
        fetched, error = self._fetch(context, [rel], max_file_bytes=max_file_bytes, max_total_bytes=FETCH_MAX_FILE_BYTES)
        if error:
            return error
        entry = fetched.get(rel) if fetched else None
        if entry is None:
            return ToolResult.failure(INTERNAL_ERROR, "diff helper returned no entry for the requested path")
        old_bytes = baseline.get(rel)
        exists = bool(entry.get("exists"))
        if not exists and old_bytes is None:
            reason = entry.get("reason")
            if reason == "PATH_NOT_ALLOWED":
                return ToolResult.failure("PATH_NOT_ALLOWED", "path is not accessible")
            if reason == "read_error":
                return ToolResult.failure(INTERNAL_ERROR, "current file state could not be read; deletion is not assumed")
            return ToolResult.failure(FILE_NOT_FOUND, "file not found in workspace or baseline")
        if not exists:
            change = "deleted"
        elif old_bytes is None:
            change = "added"
        else:
            old_sha = hashlib.sha256(old_bytes).hexdigest()
            change = "unchanged" if old_sha == entry.get("sha256") else "modified"
        if exists and entry.get("content") is None and entry.get("content_truncated") and not entry.get("binary"):
            return ToolResult.failure(
                DIFF_TOO_LARGE,
                "current file is too large to diff; change type is " + change,
                data={"path": rel, "change": change, "size": entry.get("size")},
            )
        new_bytes = b""
        if exists and entry.get("content") is not None:
            try:
                new_bytes = base64.b64decode(entry["content"], validate=True)
            except Exception:  # noqa: BLE001
                return ToolResult.failure(INTERNAL_ERROR, "diff helper returned invalid content encoding")
        old_raw = old_bytes or b""
        binary = _is_binary(old_raw) or (exists and bool(entry.get("binary")))
        old_size = len(old_raw)
        new_size = len(new_bytes) if exists else 0
        if binary:
            return ToolResult.success({
                "path": rel,
                "change": change,
                "binary": True,
                "old_size": old_size,
                "new_size": new_size,
                "added_lines": None,
                "removed_lines": None,
                "unified_diff": None,
                "message": "binary file; text diff omitted",
                "truncated": False,
                "next_cursor": None,
            })
        old_lines = _lines_of(old_raw) if old_raw else []
        new_lines = _lines_of(new_bytes) if new_bytes else []
        added, removed = _line_stats(old_lines, new_lines)
        diff_lines = _unified(old_lines, new_lines, rel, context_lines)
        start = cursor
        page: list[str] = []
        used = 0
        index = start
        while index < len(diff_lines):
            line = diff_lines[index]
            if len(line) > DIFF_LINE_CHARS:
                line = line[:DIFF_LINE_CHARS] + " ...[line truncated]"
            extra = len(line) + (1 if page else 0)
            if page and used + extra > 3_500:
                break
            if not page and len(line) > 3_500:
                line = line[:3_500]
            page.append(line)
            used += len(line) + (1 if len(page) > 1 else 0)
            index += 1

        def build(page_lines: list[str], end_index: int) -> dict[str, Any]:
            next_cursor = str(end_index) if end_index < len(diff_lines) else None
            return {
                "path": rel,
                "change": change,
                "binary": False,
                "old_size": old_size,
                "new_size": new_size,
                "added_lines": added,
                "removed_lines": removed,
                "unified_diff": "\n".join(page_lines),
                "total_diff_lines": len(diff_lines),
                "truncated": next_cursor is not None,
                "next_cursor": next_cursor,
            }

        data = build(page, index)
        while len(page) > 1 and len(serialize_for_model(ToolResult.success(data))) > self.max_output_chars - 50:
            page.pop()
            index -= 1
            data = build(page, index)
        return ToolResult.success(data, truncated=bool(data["truncated"]))

    def _diff_summary(self, context: ToolContext, baseline: dict[str, bytes], *, cursor: int, limit: int) -> ToolResult:
        max_files = int(context.extras.get("diff_scan_max_files", SCAN_MAX_FILES))
        res = run_sandbox_python(context, _DIFF_SCAN_SCRIPT, [str(max_files)], timeout=25.0)
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            return ToolResult.failure(str(parsed.get("code") or INTERNAL_ERROR), str(parsed.get("message") or "diff scan failed"))
        complete = bool(parsed.get("complete"))
        incomplete_reason = parsed.get("reason") or None
        current: dict[str, dict] = {}
        for item in parsed.get("files") or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                current[item["path"]] = item
        changes: list[tuple[str, str, dict | None]] = []
        unverified_missing = 0
        for path in sorted(set(baseline) | set(current)):
            old = baseline.get(path)
            cur = current.get(path)
            if old is not None and cur is not None:
                old_sha = hashlib.sha256(old).hexdigest()
                if old_sha != cur.get("sha256"):
                    changes.append((path, "modified", cur))
            elif old is not None and cur is None:
                if complete:
                    changes.append((path, "deleted", None))
                else:
                    # An incomplete listing must never be reported as a deletion.
                    unverified_missing += 1
            elif old is None and cur is not None:
                changes.append((path, "added", cur))

        fetch_paths: list[str] = []
        for path, change, cur in changes:
            if change in ("added", "modified") and cur is not None and not cur.get("binary"):
                fetch_paths.append(path)
            if len(fetch_paths) >= SUMMARY_FETCH_LIMIT:
                break
        max_file_bytes = int(context.extras.get("diff_max_file_bytes", FETCH_MAX_FILE_BYTES))
        fetched, error = self._fetch(
            context, fetch_paths, max_file_bytes=max_file_bytes, max_total_bytes=FETCH_MAX_TOTAL_BYTES
        )
        if error:
            return error
        fetched = fetched or {}

        entries: list[dict] = []
        for path, change, cur in changes:
            old_bytes = baseline.get(path) or b""
            new_bytes = b""
            content_available = True
            entry_meta = fetched.get(path) if change != "deleted" else None
            if change != "deleted":
                if entry_meta is None or entry_meta.get("content") is None:
                    content_available = False
                else:
                    try:
                        new_bytes = base64.b64decode(entry_meta["content"], validate=True)
                    except Exception:  # noqa: BLE001
                        content_available = False
            old_size = len(old_bytes) if change != "added" else 0
            new_size = len(new_bytes) if change != "deleted" else 0
            if change != "deleted" and cur is not None:
                new_size = int(cur.get("size", new_size))
            binary = _is_binary(old_bytes) or (cur is not None and bool(cur.get("binary"))) or (
                bool(new_bytes) and _is_binary(new_bytes)
            )
            added_lines: int | None = None
            removed_lines: int | None = None
            if not binary and content_available:
                old_lines = _lines_of(old_bytes) if old_bytes else []
                new_lines = _lines_of(new_bytes) if new_bytes else []
                added_lines, removed_lines = _line_stats(old_lines, new_lines)
            entries.append({
                "path": path,
                "change": change,
                "binary": binary,
                "old_size": old_size,
                "new_size": new_size,
                "added_lines": added_lines,
                "removed_lines": removed_lines,
            })

        total = len(entries)
        page = entries[cursor: cursor + limit] if cursor < total else []
        consumed = cursor + len(page)
        next_cursor = str(consumed) if consumed < total else None
        data: dict[str, Any] = {
            "complete": complete,
            "incomplete_reason": incomplete_reason,
            "files": page,
            "total": total,
            "next_cursor": next_cursor,
            "truncated": next_cursor is not None,
            "unverified_missing": unverified_missing,
        }
        budget = self.max_output_chars - 50
        while len(page) > 1 and len(serialize_for_model(ToolResult.success(data))) > budget:
            page.pop()
            consumed = cursor + len(page)
            next_cursor = str(consumed) if consumed < total else None
            data["files"] = page
            data["next_cursor"] = next_cursor
            data["truncated"] = next_cursor is not None
        if len(serialize_for_model(ToolResult.success(data))) > budget:
            data["truncated"] = True
        return ToolResult.success(data, truncated=bool(data.get("truncated")))
