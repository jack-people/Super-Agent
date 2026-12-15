"""Shared doubles for tool unit tests (simulated sandbox, no real network or model)."""
from __future__ import annotations

import base64
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time

from super_agent.tools import create_tool_registry, make_context, serialize_for_model


class LocalSandboxClient:
    """In-process OpenSandboxClient double with an isolated directory per sandbox."""

    def __init__(self):
        self._tmp = TemporaryDirectory(prefix="sa-tool-sbx-")
        self.base = Path(self._tmp.name)
        self._roots: dict[str, Path] = {}
        self._lock = threading.Lock()
        self._counter = 0
        self.commands_run: list[dict] = []

    def root_of(self, sandbox_id: str) -> Path:
        return self._roots[sandbox_id]

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        with self._lock:
            self._counter += 1
            sid = f"sb-{self._counter}"
            root = self.base / sid
            root.mkdir(parents=True, exist_ok=True)
            self._roots[sid] = root
        return sid

    def upload_files(self, sandbox_id, files):
        root = self.root_of(sandbox_id)
        for rel, content in files.items():
            if ".." in Path(rel).parts or Path(rel).is_absolute():
                raise RuntimeError(f"unsafe upload path: {rel}")
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

    def run_command(self, sandbox_id, argv, cwd, timeout):
        root = self.root_of(sandbox_id)
        argv = list(argv)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable
        with self._lock:
            self.commands_run.append({"sandbox_id": sandbox_id, "argv": list(argv), "cwd": cwd, "timeout": timeout})
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, shell=False,
        )
        return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def download_changes(self, sandbox_id):
        root = self.root_of(sandbox_id)
        files = {}
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(root).as_posix()
            files[rel] = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"files": files, "deleted": []}

    def delete_sandbox(self, sandbox_id):
        pass

    def close(self):
        self._tmp.cleanup()


def setup_sandbox(files: dict[str, bytes | str] | None = None):
    client = LocalSandboxClient()
    sid = client.create_sandbox(image="python:3.12-slim", timeout_seconds=60, env={}, network_policy="deny_all")
    baseline: dict[str, bytes] = {}
    upload: dict[str, bytes] = {}
    for rel, content in (files or {}).items():
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        baseline[rel] = data
        upload[rel] = data
    if upload:
        client.upload_files(sid, upload)
    return client, sid, baseline


def context_for(
    client,
    sid,
    *,
    permissions=("workspace.read",),
    baseline=None,
    deadline_in: float = 60.0,
    cancelled=None,
    task_id: str = "task-tools",
    **extra,
):
    return make_context(
        task_id=task_id,
        assignment_id="assign-" + task_id,
        sandbox_id=sid,
        sandbox_client=client,
        permissions=permissions,
        deadline=time.monotonic() + deadline_in,
        cancelled=cancelled or (lambda: False),
        heartbeat=lambda **kwargs: None,
        baseline_files=baseline if baseline is not None else {},
        **extra,
    )


def run_tool(context, name: str, arguments: dict, registry=None):
    registry = registry or create_tool_registry()
    return registry.execute(name, arguments, context)


def payload(result) -> dict:
    import json

    return json.loads(serialize_for_model(result))


def write_text(root: Path, rel: str, text: str, encoding: str = "utf-8") -> bytes:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode(encoding)
    path.write_bytes(data)
    return data
