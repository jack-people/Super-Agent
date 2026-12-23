"""Read verified snapshot entries and run an entry point without host execution."""
import base64
import json
from pathlib import Path, PurePosixPath
import re

from .workspace_snapshot import WorkspaceSnapshotStore, safe_relative_posix_path
from ..application.context_builder import redact_sensitive_text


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
    def __init__(self, root, executor):
        self.snapshots = WorkspaceSnapshotStore(Path(root))
        self.executor = executor

    def manifest(self, ticket, snapshot_id, digest):
        if not re.fullmatch(r"snap-[a-zA-Z0-9_-]+", snapshot_id):
            raise ValueError
        root = self.snapshots.root_dir.resolve()
        path = (root / (snapshot_id + ".json")).resolve()
        if path.parent != root or path.stat().st_size > 16_000_000:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        owner = data.get("owner") if isinstance(data.get("owner"), dict) else None
        if (data["ticket_id"] != ticket or data["snapshot_id"] != snapshot_id or data["sha256"] != digest
                or self.snapshots._compute_manifest_digest(data["files"], data["deleted"], owner) != digest):
            raise ValueError
        return data

    def load(self, ticket, snapshot_id, digest):
        return self.entries(self.manifest(ticket, snapshot_id, digest))

    @staticmethod
    def entries(data):
        files = {}
        for name, encoded in data["files"].items():
            rel = safe_relative_posix_path(name)
            if (not rel or rel.as_posix() != name or ":" in name or any(p.startswith(".") for p in rel.parts)
                    or any(ord(c) < 32 for c in name) or any(p.endswith((" ", ".")) for p in rel.parts)
                    or rel.suffix.lower() not in {".py", ".js", ".ts", ".jsx", ".tsx", ".md", ".txt", ".html",
                                                   ".css", ".java", ".go", ".rs", ".cpp", ".c", ".sql"}
                    or re.search(r"secret|credential|password|private.key|config.local|token", name, re.I)):
                continue
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > 256_000 or b"\0" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            # A DOM node assigned to a variable called token is not a credential.
            probe = re.sub(r'\btoken\s*=\s*document\.createElement\(', 'node = document.createElement(', text)
            if ("PRIVATE KEY-----" in text or redact_sensitive_text(probe, max_chars=0) != probe
                    or re.search(r"""(?i)["']?(?:api[_-]?key|token|secret|password)["']?\s*[:=]\s*["'][^"'\r\n]{8,}["']""", text)):
                continue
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
        sid = client.create_sandbox(image=executor.config.opensandbox_image, timeout_seconds=60,
                                    env={}, network_policy="deny_all")
        try:
            client.upload_files(sid, {**files, ".runner.py": _RUNNER, ".request": json.dumps(request).encode()})
            result = client.run_command(sid, ["python", "/workspace/.runner.py"], "/workspace", 12)
            return {"exit_code": result["exit_code"], "stdout": str(result.get("stdout", ""))[:1300],
                    "stderr": str(result.get("stderr", ""))[-500:]}
        finally:
            client.delete_sandbox(sid)
