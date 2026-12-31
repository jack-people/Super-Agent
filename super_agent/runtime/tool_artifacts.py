"""Read verified snapshot entries and run an entry point without host execution."""
import base64
from collections import OrderedDict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from threading import Lock

from .verification_environment import acquire
from .workspace_snapshot import WorkspaceSnapshotStore, safe_relative_posix_path
from ..application.context_builder import redact_sensitive_text


# Additional types are only available to the isolated, read-only preview.
_WEB_TEXT = {".html", ".js", ".mjs", ".css", ".json", ".svg"}
_WEB_BINARY = {
    ".png": b"\x89PNG\r\n\x1a\n", ".gif": b"GIF8", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
    ".webp": b"RIFF", ".woff": b"wOFF", ".woff2": b"wOF2", ".ttf": b"\x00\x01\x00\x00", ".otf": b"OTTO",
    ".wav": b"RIFF", ".ogg": b"OggS", ".mp3": b"ID3", ".webm": b"\x1aE\xdf\xa3",
}


# No model text is interpolated into executable code or shell commands.
_RUNNER = b"""
import json, subprocess
with open('/workspace/.request', encoding='utf-8') as f:
    request = json.load(f)
process = subprocess.run(request['argv'], cwd=request['cwd'], input=request['stdin'],
                         text=True, timeout=8, shell=False)
raise SystemExit(process.returncode)
"""


class ToolArtifacts:
    def __init__(self, root, executor, *, storage_id=""):
        self.snapshots = WorkspaceSnapshotStore(Path(root), storage_id=storage_id)
        self.executor = executor
        # Cache only successful content checks in this runtime. Never retain
        # payloads, grants, paths or caller-provided file digests.
        self._screened = OrderedDict()
        self._screen_lock = Lock()

    def manifest(self, ticket, snapshot_id, digest):
        if not re.fullmatch(r"snap-[a-zA-Z0-9_-]+", snapshot_id):
            raise ValueError
        data = self.snapshots.manifest(snapshot_id, expected_digest=digest)
        if data["ticket_id"] != ticket or (self.snapshots.storage_id and
                (data.get("owner", {}).get("ticket_id") != ticket or data.get("complete") is not True)):
            raise ValueError
        return data

    def load(self, ticket, snapshot_id, digest):
        return self.entries(self.manifest(ticket, snapshot_id, digest))

    def entries(self, data, *, test_records=False, web=False):
        files = {}
        project = (data.get("owner") or {}).get("project_id") if data.get("format") == 2 else None
        for name, encoded in data["files"].items():
            rel = safe_relative_posix_path(name)
            suffix = rel.suffix.lower() if rel else ""
            if web and (suffix not in _WEB_TEXT and suffix not in _WEB_BINARY
                        or rel.name.lower() in {"package.json", "package-lock.json", "config.json",
                                                "test-entries.json", "test-results.json"}):
                continue
            if (not rel or rel.as_posix() != name or ":" in name or any(p.startswith(".") for p in rel.parts)
                    or any(ord(c) < 32 for c in name) or any(p.endswith((" ", ".")) for p in rel.parts)
                    or (not web and suffix not in {".py", ".js", ".ts", ".jsx", ".tsx", ".md", ".txt", ".html",
                                                   ".css", ".java", ".go", ".rs", ".cpp", ".c", ".sql"}
                        and not (test_records and name in {"test-entries.json", "test-results.json"}))
                    or re.search(r"secret|credential|password|private.key|config.local|token", name, re.I)):
                continue
            raw = base64.b64decode(encoded, validate=True)
            binary = web and suffix in _WEB_BINARY
            if binary and (not raw.startswith(_WEB_BINARY[suffix])
                           or suffix == ".webp" and raw[8:12] != b"WEBP"
                           or suffix == ".wav" and raw[8:12] != b"WAVE"):
                continue
            if len(raw) > (2_000_000 if binary else 256_000) or not binary and b"\0" in raw:
                continue
            # Ownership, manifest and path checks still run on every export.
            # Recompute from the decoded bytes even for previously seen files.
            # A lossy binary scan must never authorize a later UTF-8 text export.
            key = (project, hashlib.sha256(raw).digest()) if project and not binary else None
            if key:
                with self._screen_lock:
                    if key in self._screened:
                        self._screened.move_to_end(key)
                        files[name] = raw
                        continue
            try:
                text = raw.decode("utf-8", "replace" if binary else "strict")
            except UnicodeDecodeError:
                continue
            # A DOM node assigned to a variable called token is not a credential.
            probe = re.sub(r'\btoken\s*=\s*document\.createElement\(', 'node = document.createElement(', text)
            if ("PRIVATE KEY-----" in text or redact_sensitive_text(probe, max_chars=0) != probe
                    or re.search(r"""(?i)["']?(?:api[_-]?key|token|secret|password)["']?\s*[:=]\s*["'][^"'\r\n]{8,}["']""", text)):
                continue
            if key:
                with self._screen_lock:
                    self._screened[key] = None
                    if len(self._screened) > 2048:
                        self._screened.popitem(last=False)
            files[name] = raw
        return files

    @staticmethod
    def entry_command(files, path):
        entry = PurePosixPath(path)
        parent = entry.parent
        argv = ["node", "./" + entry.name]
        if entry.suffix == ".py":
            parts = [entry.stem]
            while parent != parent.parent and (parent / "__init__.py").as_posix() in files:
                parts.insert(0, parent.name)
                parent = parent.parent
            argv = ["python", "-m", ".".join(parts)] if len(parts) > 1 else ["python", "./" + entry.name]
        return {"argv": argv, "cwd": str(PurePosixPath("/workspace") / parent)}

    def run(self, files, path, args, stdin):
        executor = self.executor()
        if executor.name not in ("opensandbox", "direct_model"):
            raise ValueError
        client = executor.client
        request = self.entry_command(files, path)
        request["argv"].extend(args)
        request["stdin"] = stdin
        sid = acquire(executor.config, client, timeout=60)
        try:
            client.upload_files(sid, {**files, ".runner.py": _RUNNER, ".request": json.dumps(request).encode()})
            result = client.run_command(sid, ["python", "/workspace/.runner.py"], "/workspace", 12)
            return {"exit_code": result["exit_code"], "stdout": str(result.get("stdout", ""))[:1300],
                    "stderr": str(result.get("stderr", ""))[-500:]}
        finally:
            client.delete_sandbox(sid)
