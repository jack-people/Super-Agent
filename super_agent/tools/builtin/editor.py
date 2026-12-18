"""edit_file: exact, version-checked, single-match local edit inside the sandbox."""
from __future__ import annotations

import re

from ..base import ToolBase
from ..builtin.filesystem import MAX_FILE_BYTES, safe_tool_path
from ..context import ToolContext, parse_helper_result, run_sandbox_python, upload_helper_request
from ..result import INTERNAL_ERROR, INVALID_ARGUMENTS, ToolResult

_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")

_EDIT_SCRIPT = r"""
import difflib, hashlib, json, os, stat, sys, tempfile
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
    rel = req["path"]
    expected = str(req["expected_sha256"]).lower()
    old_text = req["old_text"]
    new_text = req["new_text"]
    max_bytes = int(req["max_bytes"])
    if not isinstance(old_text, str) or not old_text:
        print(json.dumps({"ok": False, "code": "INVALID_ARGUMENTS", "message": "old_text must not be empty"})); sys.exit(0)
    if not isinstance(new_text, str):
        print(json.dumps({"ok": False, "code": "INVALID_ARGUMENTS", "message": "new_text must be a string"})); sys.exit(0)
    parts = [p for p in rel.split("/") if p]
    cur = root
    for part in parts[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic link in parent path"})); sys.exit(0)
    target = os.path.realpath(os.path.join(root, *parts))
    if not target.startswith(root + os.sep):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "path escapes workspace"})); sys.exit(0)
    if os.path.islink(target):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "symbolic links are not editable"})); sys.exit(0)
    if not os.path.isfile(target):
        print(json.dumps({"ok": False, "code": "FILE_NOT_FOUND", "message": "file not found"})); sys.exit(0)
    with open(target, "rb") as fh:
        raw = fh.read()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != expected:
        print(json.dumps({"ok": False, "code": "VERSION_CONFLICT",
                          "message": "file changed since it was read; call read_file again for the current sha256",
                          "current_sha256": sha})); sys.exit(0)
    if b"\x00" in raw:
        print(json.dumps({"ok": False, "code": "NOT_TEXT_FILE", "message": "binary file is not editable"})); sys.exit(0)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        print(json.dumps({"ok": False, "code": "NOT_TEXT_FILE", "message": "file is not valid UTF-8 text"})); sys.exit(0)
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    if crlf > 0 and crlf >= lf:
        style = "\r\n"
    elif cr > 0 and cr > lf:
        style = "\r"
    else:
        style = "\n"
    def normalize(value):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    old_s = normalize(old_text).replace("\n", style)
    new_s = normalize(new_text).replace("\n", style)
    first = text.find(old_s)
    if first == -1:
        print(json.dumps({"ok": False, "code": "CONTENT_MISMATCH", "message": "old_text was not found verbatim in the file"})); sys.exit(0)
    count = 1
    pos = text.find(old_s, first + 1)
    while pos != -1:
        count += 1
        pos = text.find(old_s, pos + 1)
    if count > 1:
        print(json.dumps({"ok": False, "code": "MULTIPLE_MATCHES",
                          "message": "old_text matches " + str(count) + " times; include more surrounding context"})); sys.exit(0)
    updated = text[:first] + new_s + text[first + len(old_s):]
    new_raw = updated.encode("utf-8")
    if len(new_raw) > max_bytes:
        print(json.dumps({"ok": False, "code": "INVALID_ARGUMENTS", "message": "resulting file exceeds " + str(max_bytes) + " bytes"})); sys.exit(0)
    line_start = text.count("\n", 0, first) + 1
    line_end = line_start + new_s.count("\n") - (1 if new_s.endswith("\n") else 0)
    if line_end < line_start:
        line_end = line_start
    old_lines = text.splitlines()
    new_lines = updated.splitlines()
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile="a/" + rel, tofile="b/" + rel, n=2, lineterm=""))
    diff_text = "\n".join(diff_lines)
    if len(diff_text) > 2000:
        diff_text = diff_text[:2000] + "\n...[diff truncated]"
    mode = stat.S_IMODE(os.stat(target).st_mode)
    directory = os.path.dirname(target) or root
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".sa-edit-", suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(new_raw)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        with open(target, "rb") as fh:
            recheck = hashlib.sha256(fh.read()).hexdigest()
        if recheck != expected:
            print(json.dumps({"ok": False, "code": "VERSION_CONFLICT",
                              "message": "file changed during edit; call read_file again",
                              "current_sha256": recheck})); sys.exit(0)
        os.replace(tmp, target)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    new_sha = hashlib.sha256(new_raw).hexdigest()
    print(json.dumps({"ok": True, "data": {
        "path": rel, "sha256": new_sha, "old_sha256": sha,
        "line_start": line_start, "line_end": line_end,
        "bytes": len(new_raw), "diff": diff_text,
    }}))
finally:
    cleanup_req()
"""


class EditFileTool(ToolBase):
    name = "edit_file"
    description = (
        "Replace one exact, unique occurrence of old_text with new_text in an existing UTF-8 file. "
        "Requires expected_sha256 from read_file; rejects version conflicts, zero matches and multiple matches. "
        "Preserves newline style and file permissions with an atomic replace."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path relative to the workspace root.", "minLength": 1, "maxLength": 300},
            "old_text": {"type": "string", "description": "Exact existing text to replace (must match exactly once).", "minLength": 1},
            "new_text": {"type": "string", "description": "Replacement text."},
            "expected_sha256": {
                "type": "string",
                "description": "Whole-file sha256 returned by read_file.",
                "minLength": 64,
                "maxLength": 64,
            },
        },
        "required": ["path", "old_text", "new_text", "expected_sha256"],
    }
    required_permissions = frozenset({"workspace.read", "workspace.write"})
    timeout_seconds = 30.0
    max_output_chars = 4_000
    read_only = False
    requires_sandbox = True
    has_side_effects = True

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        rel, error = safe_tool_path(arguments.get("path"))
        if error:
            return error
        old_text = arguments.get("old_text")
        if not isinstance(old_text, str) or not old_text:
            return ToolResult.failure(INVALID_ARGUMENTS, "old_text must not be empty")
        new_text = arguments.get("new_text")
        if not isinstance(new_text, str):
            return ToolResult.failure(INVALID_ARGUMENTS, "new_text must be a string")
        expected = arguments.get("expected_sha256")
        if not isinstance(expected, str) or not _SHA256_RE.match(expected):
            return ToolResult.failure(INVALID_ARGUMENTS, "expected_sha256 must be the 64-character hex sha256 returned by read_file")
        request = {
            "path": rel,
            "expected_sha256": expected.lower(),
            "old_text": old_text,
            "new_text": new_text,
            "max_bytes": MAX_FILE_BYTES,
        }
        try:
            request_name = upload_helper_request(context, request, prefix="edit")
        except Exception as exc:  # noqa: BLE001
            return ToolResult.failure(INTERNAL_ERROR, f"could not prepare edit request: {type(exc).__name__}")
        res = run_sandbox_python(context, _EDIT_SCRIPT, [request_name], timeout=25.0)
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            code = str(parsed.get("code") or INTERNAL_ERROR)
            data = {}
            if "current_sha256" in parsed:
                data["current_sha256"] = parsed["current_sha256"]
            return ToolResult.failure(code, str(parsed.get("message") or "edit failed"), data=data or None)
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        context.invalidate(rel)
        return ToolResult.success(data)
