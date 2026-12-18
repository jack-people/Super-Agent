"""Task-local source index. Only definitions and digests cross the sandbox boundary."""
import json
import re
from pathlib import Path

from ..base import ToolBase
from ..builtin.filesystem import safe_tool_path
from ..context import parse_helper_result
from ..result import ToolResult, serialize_for_model

_SCRIPT = Path(__file__).with_name("indexer.py").read_text(encoding="utf8")
_PATH = {"type": "string", "maxLength": 300}
_OFFSET = {"type": "integer", "minimum": 0}


class Symbols(ToolBase):
    required_permissions = frozenset({"workspace.read"})
    requires_sandbox = True
    has_side_effects = False

    def execute(self, context, arguments):
        target, error = safe_tool_path(arguments.get("path", ""), allow_root=self.name != "list_symbols")
        if error:
            return error
        cache = context.extras.setdefault("definitions", {})
        # Use isolated mode with site-packages to allow optional sandbox grammars.
        if self.name == "list_symbols" and not target:
            return ToolResult.failure("INVALID_ARGUMENTS", "Specify a source file")
        sandbox_id, client = context.require_sandbox()
        result = client.run_command(
            sandbox_id, ["python3", "-I", "-c", _SCRIPT, target, json.dumps(list(cache))],
            context.workspace_root, min(context.remaining_seconds(), 20))
        payload, error = parse_helper_result(result)
        if not payload or "error" in payload:
            return ToolResult.failure("INDEX_FAILED", error or (payload or {}).get("error", "index unavailable"))
        if self.name == "list_symbols" and any(path != target for path in payload["files"]):
            return ToolResult.failure("INVALID_ARGUMENTS", "Specify a file, not a directory")
        rows, fresh = [], {}
        terms = set(re.findall(r"\w+", arguments.get("query", "").casefold()))
        for path, (key, symbols) in payload["files"].items():
            if symbols is None:
                symbols = cache[key]
            fresh[key] = symbols
            for name, line, signature in symbols:
                if self.name == "find_symbol" and arguments["name"] != name:
                    continue
                score = sum(3 * (t in name.casefold()) + (t in path.casefold()) for t in terms)
                rows.append((-score, path, line, name, signature))
        cache.update(fresh)
        while len(cache) > 256:
            del cache[next(iter(cache))]
        rows.sort()
        offset = arguments.get("offset", 0)
        skipped = payload["skipped"]
        data = {"symbols": [], "skipped": [[p[:120], why] for p, why in skipped[:3]],
                "skipped_count": len(skipped), "next_offset": None}
        # UTF-8 byte bound is conservative for byte-level BPE tokenizers.
        cap = min(self.max_output_chars, arguments.get("max_tokens", 1200))
        def size():
            return len(serialize_for_model(ToolResult.success(data)).encode())
        while data["skipped"] and size() > cap // 2:
            data["skipped"].pop()
        for _, path, line, name, signature in rows[offset:offset+50]:
            data["symbols"].append({"path": path, "line": line, "name": name, "signature": signature})
            if size() > cap - 32:
                data["symbols"].pop()
                if not data["symbols"]:
                    return ToolResult.failure("OUTPUT_LIMIT", "Increase max_tokens or narrow the path")
                break
        end = offset + len(data["symbols"])
        if end < len(rows):
            data["next_offset"] = end
        return ToolResult.success(data, truncated=end < len(rows) or bool(skipped))


class ListSymbols(Symbols):
    name = "list_symbols"
    description = "List definitions in one source file, with signatures and line numbers."
    parameters = {"type": "object", "properties": {"path": _PATH, "offset": _OFFSET}, "required": ["path"]}


class FindSymbol(Symbols):
    name = "find_symbol"
    description = "Find exact symbol definitions in Python, or JS/TS when grammars are installed."
    parameters = {"type": "object", "properties": {"name": {"type": "string", "minLength": 1},
                  "path": _PATH, "offset": _OFFSET}, "required": ["name"]}


class RepoMap(Symbols):
    name = "repo_map"
    description = "Rank source definitions by task keywords. Optional path and offset narrow the map."
    parameters = {"type": "object", "properties": {"path": _PATH, "offset": _OFFSET,
                  "query": {"type": "string", "maxLength": 300},
                  "max_tokens": {"type": "integer", "minimum": 512, "maximum": 4096}}}
