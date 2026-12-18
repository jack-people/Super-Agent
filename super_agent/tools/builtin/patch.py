"""Transactional, hash-checked edits in the worker sandbox."""
import json

from ..base import ToolBase
from ..context import parse_helper_result, run_sandbox_python, upload_helper_request
from ..permissions import revalidate_permissions
from ..result import ToolResult
from .filesystem import safe_tool_path

_SCRIPT = r"""
import hashlib, json, os, stat, sys, tempfile
from pathlib import Path

class Reject(Exception):
    pass

def read(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise Reject("PATH_NOT_ALLOWED")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 400000:
        raise Reject("INVALID_ARGUMENTS")
    return path.read_bytes()

def digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None

def put(path, raw, mode):
    if raw is None:
        path.unlink()
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def apply(items):
    plans = []
    for item in items:
        p = Path(item["path"])
        before = read(p)
        if item["op"] == "create":
            if before is not None:
                raise Reject("VERSION_CONFLICT")
            after = item["content"].encode()
        else:
            if before is None or digest(before) != item["expected_sha256"]:
                raise Reject("VERSION_CONFLICT")
            after = None
            if item["op"] == "edit":
                text = before.decode("utf-8")
                nl = "\r\n" if "\r\n" in text else "\n"
                for edit in item["edits"]:
                    old, new = (edit[k].replace("\r\n", "\n").replace("\n", nl) for k in ("old_text","new_text"))
                    pos = text.find(old)
                    if pos < 0:
                        raise Reject("CONTENT_MISMATCH")
                    if text.find(old, pos + 1) >= 0:
                        raise Reject("MULTIPLE_MATCHES")
                    text = text[:pos] + new + text[pos+len(old):]
                after = text.encode()
        if after is not None and len(after) > 400000:
            raise Reject("INVALID_ARGUMENTS")
        mode = stat.S_IMODE(p.stat().st_mode) if before is not None else 0o644
        plans.append((p, before, after, mode))
    done, dirs = [], []
    try:
        for p, before, after, mode in plans:
            if read(p) != before:
                raise Reject("VERSION_CONFLICT")
            for folder in reversed(p.parents):
                if not folder.exists():
                    folder.mkdir()
                    dirs.append(folder)
            put(p, after, mode)
            done.append((p, before, after, mode))
    except Exception:
        failed = False
        for p, before, after, mode in reversed(done):
            try:
                if read(p) != after:
                    raise Reject("VERSION_CONFLICT")
                put(p, before, mode)
            except Exception:
                failed = True
        for folder in reversed(dirs):
            try:
                folder.rmdir()
            except OSError:
                pass
        if failed:
            raise Reject("ROLLBACK_FAILED")
        raise
    return {str(p): digest(after) for p, _, after, _ in plans}

try:
    req = Path(sys.argv[1])
    items = json.loads(req.read_bytes())
    req.unlink()
    print(json.dumps({"ok": True, "versions": apply(items)}))
except Reject as exc:
    print(json.dumps({"ok": False, "code": str(exc)}))
except Exception as exc:
    print(json.dumps({"ok": False, "code": "PATCH_FAILED", "detail": type(exc).__name__}))
"""

_ITEM = {
    "type": "object", "required": ["path", "op"], "additionalProperties": False,
    "properties": {
        "path": {"type": "string"}, "op": {"type": "string", "enum": ["edit", "create", "delete"]},
        "expected_sha256": {"type": "string"}, "content": {"type": "string"},
        "edits": {"type": "array", "items": {"type": "object", "required": ["old_text", "new_text"],
                  "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"}}}},
    },
}


class ApplyPatchTool(ToolBase):
    name = "apply_patch"
    description = ("Apply one transaction, one entry per file. create needs content. edit/delete need "
                   "expected_sha256. edit takes ordered unique old_text/new_text edits. Delete needs workspace.delete.")
    parameters = {"type": "object", "properties": {"changes": {
        "type": "array", "items": _ITEM, "minItems": 1, "maxItems": 32}}, "required": ["changes"]}
    required_permissions = frozenset({"workspace.read", "workspace.write"})
    read_only = False
    requires_sandbox = True
    has_side_effects = True

    def execute(self, context, arguments):
        changes = arguments["changes"]
        if len(json.dumps(changes, ensure_ascii=False).encode()) > 1_000_000:
            raise ValueError("Patch exceeds 1 MB")
        seen, deleted = set(), set()
        for item in changes:
            path, err = safe_tool_path(item.get("path"))
            if err:
                return err
            if path != item["path"] or path.casefold() in seen:
                raise ValueError("Use unique normalized file paths")
            seen.add(path.casefold())
            op = item.get("op")
            if op not in ("create", "edit", "delete"):
                raise ValueError("Invalid patch operation")
            keys = {"path", "op", "content" if op == "create" else "expected_sha256"}
            if op == "edit":
                keys.add("edits")
                edits = item.get("edits")
                if not isinstance(edits, list) or not 1 <= len(edits) <= 100:
                    raise ValueError("Expected 1-100 edits")
                for pair in edits:
                    if (not isinstance(pair, dict) or set(pair) != {"old_text", "new_text"}
                            or not all(isinstance(v, str) for v in pair.values()) or not pair["old_text"]):
                        raise ValueError("Invalid replacement")
            if set(item) != keys or not isinstance(item.get("content", item.get("expected_sha256")), str):
                raise ValueError("Invalid operation fields")
            if op == "delete":
                deleted.add(path)
        if deleted and "workspace.delete" not in revalidate_permissions(context)[0]:
            raise PermissionError("workspace.delete required")
        context.extras["unsafe_patch"] = True
        request = upload_helper_request(context, changes, prefix="patch")
        result, error = parse_helper_result(run_sandbox_python(context, _SCRIPT, [request], timeout=25))
        if not result or "ok" not in result or result.get("code") == "ROLLBACK_FAILED":
            context.extras["unsafe_patch"] = True
            return ToolResult.failure("ROLLBACK_FAILED", error or "Patch state uncertain; discard sandbox")
        context.extras.pop("unsafe_patch", None)
        if not result["ok"]:
            return ToolResult.failure(result["code"], result.get("detail", result["code"]))
        context.extras.setdefault("deleted_paths", set()).update(deleted)
        return ToolResult.success({"versions": result["versions"]})
