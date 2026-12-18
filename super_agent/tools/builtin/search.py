"""search_text: literal text search executed by Python stdlib inside the sandbox."""
from __future__ import annotations

from ..base import ToolBase
from ..builtin.filesystem import safe_tool_path
from ..context import ToolContext, parse_helper_result, run_sandbox_python
from ..result import INTERNAL_ERROR, INVALID_ARGUMENTS, ToolResult, serialize_for_model

DEFAULT_MAX_RESULTS = 20
MAX_RESULTS_LIMIT = 100
MAX_CONTEXT_LINES = 5
MAX_FILE_BYTES = 1_000_000
MAX_LINE_CHARS = 500
SCAN_LIMIT = 2_000
TIME_LIMIT = 10.0

_SEARCH_SCRIPT = r"""
import fnmatch, json, os, sys, time
query = sys.argv[1]
rel = sys.argv[2]
pattern = sys.argv[3] or "*"
case_sensitive = sys.argv[4] == "1"
context_lines = int(sys.argv[5])
scan_limit = int(sys.argv[6])
time_limit = float(sys.argv[7])
max_file_bytes = int(sys.argv[8])
max_line_chars = int(sys.argv[9])
started = time.monotonic()
root = os.path.realpath(os.getcwd())
if rel:
    base = os.path.realpath(os.path.join(root, rel))
    if os.path.normcase(base) != os.path.normcase(os.path.normpath(os.path.join(root, rel))):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "linked search path"})); sys.exit(0)
    if not (base == root or base.startswith(root + os.sep)):
        print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "path escapes workspace"})); sys.exit(0)
    if not os.path.exists(base):
        print(json.dumps({"ok": False, "code": "FILE_NOT_FOUND", "message": "search path not found"})); sys.exit(0)
else:
    base = root
skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache",
             ".tox", ".eggs", ".idea", ".vscode", ".next", ".nuxt", "dist", "build", ".svn", ".hg"}
import shutil, subprocess
backend, candidates = "python", None
# rg only narrows candidates. Python still owns ordering, context and paging.
# Keep Unicode case mapping on the Python path.
rg = shutil.which("rg")
if rg and query.isascii() and "\n" not in query and "\r" not in query:
    flags = ["--no-config", "--hidden", "--no-ignore", "--text", "--encoding", "none",
             "--fixed-strings", "--files-with-matches", "--null", "--max-filesize", str(max_file_bytes)]
    if not case_sensitive:
        flags.append("--ignore-case")
    for directory in sorted(skip_dirs):
        flags.extend(["--glob", "!**/" + directory + "/**"])
    try:
        proc = subprocess.run([rg, *flags, "--", query, base], capture_output=True, timeout=3)
        if proc.returncode in (0, 1) and not proc.stderr:
            candidates = {os.path.normcase(os.path.normpath(os.fsdecode(p))) for p in proc.stdout.split(b"\0") if p}
            backend = "ripgrep"
    except (OSError, subprocess.TimeoutExpired):
        pass
needle = query if case_sensitive else query.lower()
matches = []
skipped = {"binary": 0, "large": 0, "non_text": 0, "symlink": 0}
files_scanned = 0
truncated_scan = False
timed_out = False
stopped = False

def clip(line):
    if len(line) > max_line_chars:
        return line[:max_line_chars] + "...[line truncated]"
    return line

def consider(full):
    global files_scanned, truncated_scan, timed_out, stopped
    if stopped:
        return
    if time.monotonic() - started > time_limit:
        timed_out = True
        stopped = True
        return
    if os.path.islink(full):
        skipped["symlink"] += 1
        return
    try:
        size = os.path.getsize(full)
    except OSError:
        return
    if size > max_file_bytes:
        skipped["large"] += 1
        return
    try:
        with open(full, "rb") as fh:
            raw = fh.read()
    except OSError:
        return
    if b"\x00" in raw[:8192]:
        skipped["binary"] += 1
        return
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        skipped["non_text"] += 1
        return
    files_scanned += 1
    relp = os.path.relpath(full, root).replace(os.sep, "/")
    if candidates is not None and (case_sensitive or text.isascii()) and os.path.normcase(os.path.normpath(full)) not in candidates:
        return
    lines = text.splitlines()
    for idx, line in enumerate(lines, start=1):
        hay = line if case_sensitive else line.lower()
        if needle in hay:
            entry = {"path": relp, "line": idx, "content": clip(line)}
            if context_lines > 0:
                lo = max(0, idx - 1 - context_lines)
                hi = min(len(lines), idx + context_lines)
                entry["before"] = [clip(x) for x in lines[lo:idx - 1]]
                entry["after"] = [clip(x) for x in lines[idx:hi]]
            matches.append(entry)
            if len(matches) >= scan_limit:
                truncated_scan = True
                stopped = True
                return

if os.path.isfile(base):
    if pattern == "*" or fnmatch.fnmatch(os.path.basename(base), pattern) or fnmatch.fnmatch(rel, pattern):
        consider(base)
elif os.path.isdir(base):
    for cur, dirs, names in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs and not os.path.islink(os.path.join(cur, d)))
        for name in sorted(names):
            full = os.path.join(cur, name)
            if os.path.islink(full):
                skipped["symlink"] += 1
                continue
            relp = os.path.relpath(full, root).replace(os.sep, "/")
            if pattern != "*" and not (fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(relp, pattern)):
                continue
            consider(full)
            if stopped:
                break
        if stopped:
            break
else:
    print(json.dumps({"ok": False, "code": "PATH_NOT_ALLOWED", "message": "search path is not a file or directory"})); sys.exit(0)
matches.sort(key=lambda m: (m["path"], m["line"]))
print(json.dumps({"ok": True, "matches": matches, "truncated_scan": truncated_scan, "timed_out": timed_out,
                  "backend": backend, "skipped": skipped, "files_scanned": files_scanned}))
"""


class SearchTextTool(ToolBase):
    name = "search_text"
    description = (
        "Search for a literal text query in workspace files. Supports path and file-pattern filters, "
        "case sensitivity, context lines and stable cursor pagination. Binary files, symlinks, VCS "
        "directories and dependency caches are skipped."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Literal text to search for.", "minLength": 1, "maxLength": 500},
            "path": {"type": "string", "description": "Optional subdirectory or file relative to the workspace root.", "maxLength": 300},
            "file_pattern": {"type": "string", "description": "Optional glob such as '*.py' (default '*').", "maxLength": 200},
            "case_sensitive": {"type": "boolean", "description": "Match case when true (default false)."},
            "max_results": {"type": "integer", "description": "Matches per page (default 20, max 100).", "minimum": 1, "maximum": MAX_RESULTS_LIMIT},
            "context_lines": {"type": "integer", "description": "Lines of context before/after each match (default 0, max 5).", "minimum": 0, "maximum": MAX_CONTEXT_LINES},
            "cursor": {"type": "string", "description": "Opaque next_cursor returned by a previous search_text call.", "maxLength": 32},
        },
        "required": ["query"],
    }
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 30.0
    max_output_chars = 8_000
    read_only = True
    requires_sandbox = True
    has_side_effects = False

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:
        query = arguments.get("query")
        if not isinstance(query, str) or not query:
            return ToolResult.failure(INVALID_ARGUMENTS, "query must be a non-empty string")
        rel, error = safe_tool_path(arguments.get("path", ""), allow_root=True)
        if error:
            return error
        pattern = arguments.get("file_pattern", "*")
        if not isinstance(pattern, str):
            return ToolResult.failure(INVALID_ARGUMENTS, "file_pattern must be a string")
        pattern = pattern.strip() or "*"
        case_sensitive = arguments.get("case_sensitive", False)
        if type(case_sensitive) is not bool:
            return ToolResult.failure(INVALID_ARGUMENTS, "case_sensitive must be a boolean")
        max_results = arguments.get("max_results", DEFAULT_MAX_RESULTS)
        if type(max_results) is not int or not 1 <= max_results <= MAX_RESULTS_LIMIT:
            return ToolResult.failure(INVALID_ARGUMENTS, f"max_results must be between 1 and {MAX_RESULTS_LIMIT}")
        context_lines = arguments.get("context_lines", 0)
        if type(context_lines) is not int or not 0 <= context_lines <= MAX_CONTEXT_LINES:
            return ToolResult.failure(INVALID_ARGUMENTS, f"context_lines must be between 0 and {MAX_CONTEXT_LINES}")
        raw_cursor = arguments.get("cursor")
        offset = 0
        if raw_cursor is not None and raw_cursor != "":
            if not isinstance(raw_cursor, str) or not raw_cursor.isdigit():
                return ToolResult.failure(INVALID_ARGUMENTS, "cursor is not valid for this search")
            offset = int(raw_cursor)
        remaining = context.remaining_seconds()
        if remaining <= 0:
            return ToolResult.failure("TIMEOUT", "task deadline exceeded")
        time_limit = max(0.5, min(TIME_LIMIT, remaining - 1.0))
        res = run_sandbox_python(
            context,
            _SEARCH_SCRIPT,
            [
                query, rel, pattern, "1" if case_sensitive else "0", str(context_lines),
                str(SCAN_LIMIT), f"{time_limit:.3f}", str(MAX_FILE_BYTES), str(MAX_LINE_CHARS),
            ],
            timeout=time_limit + 5.0,
        )
        parsed, message = parse_helper_result(res)
        if parsed is None:
            return ToolResult.failure(INTERNAL_ERROR, message)
        if not parsed.get("ok"):
            return ToolResult.failure(str(parsed.get("code") or INTERNAL_ERROR), str(parsed.get("message") or "search failed"))
        all_matches = parsed.get("matches") if isinstance(parsed.get("matches"), list) else []
        page = list(all_matches[offset: offset + max_results])
        scan_truncated = bool(parsed.get("truncated_scan"))
        timed_out = bool(parsed.get("timed_out"))

        def build(entries: list[dict]) -> dict:
            consumed = offset + len(entries)
            more = consumed < len(all_matches)
            next_cursor = str(consumed) if more else None
            return {
                "backend": parsed.get("backend", "python"),
                "matches": entries,
                "truncated": bool(more or timed_out or scan_truncated),
                "next_cursor": next_cursor,
                "returned": len(entries),
                "total_matches": len(all_matches),
                "scan_truncated": scan_truncated,
                "timed_out": timed_out,
                "skipped": parsed.get("skipped") or {},
                "files_scanned": parsed.get("files_scanned", 0),
            }

        data = build(page)
        # Keep the page inside the output budget while preserving a correct cursor.
        budget = self.max_output_chars - 50
        while len(page) > 1 and len(serialize_for_model(ToolResult.success(data))) > budget:
            page.pop()
            data = build(page)
        if len(serialize_for_model(ToolResult.success(data))) > budget:
            data["truncated"] = True
        return ToolResult.success(data, truncated=bool(data.get("truncated")))
