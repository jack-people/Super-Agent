"""Test-side helpers for JIT acceptance. No production code is modified."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
import shutil
import struct
import subprocess
import sys
import time
import zlib
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from super_agent.application.context_builder import estimate_tokens  # noqa: E402
from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.config import ContextSettings  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.storage import ContextStore  # noqa: E402
from super_agent.runtime.model_worker import run_tool_loop  # noqa: E402
from tests.test_direct_model_executor import LocalSandboxClient, _init_git_repo  # noqa: E402

SEED = 20261215


def reply_tool(*calls, content="", turn=0):
    return {
        "content": content,
        "tool_calls": [
            {"id": f"call_{turn}_{i + 1}", "name": name, "arguments": json.dumps(args, ensure_ascii=False)}
            for i, (name, args) in enumerate(calls)
        ],
        "finish_reason": "tool_calls",
        "prompt_tokens": 100,
        "completion_tokens": 20,
    }


def reply_text(text, turn=0):
    return {"content": text, "tool_calls": [], "finish_reason": "stop",
            "prompt_tokens": 100, "completion_tokens": 20}


class ScriptedClient:
    """Records every request at the model transport boundary."""

    model = "acceptance-fake-model"

    def __init__(self, turns: list[Callable[[list[dict], int], dict]]):
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    def complete(self, messages, tools=None, **kwargs):
        index = len(self.requests)
        self.requests.append({
            "turn": index + 1,
            "messages": json.loads(json.dumps(messages)),
            "tools": json.loads(json.dumps(tools or [])),
            "at": time.time(),
        })
        if index >= len(self.turns):
            raise AssertionError("scripted client ran out of turns")
        return self.turns[index](messages, index)


def config_for(repo: Path, *, enabled: bool, max_steps: int = 24, timeout: float = 120.0) -> Config:
    return Config(
        executor_mode="direct_model",
        workspace_root=str(repo),
        evaluator_provider="openai_compatible",
        evaluator_endpoint="http://127.0.0.1:9/v1",
        evaluator_model="acceptance-fake-model",
        executor_model="acceptance-fake-model",
        evaluator_api_key_env="SA_ACCEPTANCE_UNUSED",
        opensandbox_domain="http://127.0.0.1:8080",
        opensandbox_image="python:3.12-slim",
        opensandbox_network_policy="deny_all",
        opensandbox_timeout_seconds=120,
        step_delay=0,
        task_timeout=timeout,
        mandate_permissions=("workspace.read", "workspace.write", "commands.run", "checks.run"),
        executor_max_steps=max_steps,
        context_management_enabled=enabled,
        context_tool_preview_chars=4000,
        context_target_tokens=16000,
        context_soft_limit_tokens=12000,
        context_reserve_tokens=4096,
    )


def event(text: str, external_id: str):
    return {
        "source": "manual", "external_id": external_id, "repository": "example/demo",
        "actor": "local-user", "kind": "issue", "text": text, "addressed": True,
    }


def run_full_path(root: Path, *, enabled: bool, turns: list[Callable], external_id: str,
                  text: str,                   trace: list[dict] | None = None, files: dict[str, str] | None = None,
                  database_url: str | None = None, timeout: float = 120.0,
                  instructions: list[str] | None = None, max_steps: int = 24):
    """Drive Workers.execute -> DirectModelExecutor.execute -> run_tool_loop -> manager."""
    repo = root / "repo"
    _init_git_repo(repo)
    for name, content in (files or {}).items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if files:
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"], capture_output=True)
        if staged.returncode != 0:
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "acceptance fixtures"],
                           check=True, capture_output=True)
    sandbox = LocalSandboxClient()
    app = Application(root / "state", config_for(repo, enabled=enabled, max_steps=max_steps, timeout=timeout), database_url=database_url)
    old = app.workers.executor.client
    app.workers.executor.client = sandbox
    app.workers.executor.chat_client = ScriptedClient(turns)
    if hasattr(old, "close"):
        old.close()
    original_delete = original_finalize = original_checkpoint = None
    try:
        created = app.engine.receive(event(text, external_id))
        for index, extra in enumerate(instructions or []):
            if app.context_store is not None:
                app.context_store.append_instruction(
                    created["task_id"], f"harness-instruction:{external_id}:{index}",
                    str(extra), "user",
                )
        claimed = app.engine.claim(worker_id="acceptance-worker")
        if claimed is None:
            raise RuntimeError("claim returned no task")
        if trace is not None:
            original_delete = sandbox.delete_sandbox
            original_finalize = JITContextManager.finalize_step
            original_checkpoint = JITContextManager.save_checkpoint

            def traced_delete(sid):
                trace.append({"event": "sandbox_deleted", "at": time.time(), "sandbox": sid})
                return original_delete(sid)

            def traced_finalize(self, **kwargs):
                result = original_finalize(self, **kwargs)
                trace.append({"event": "finalize_step", "at": time.time(),
                              "status": result.get("status"),
                              "step": result.get("step_id") or self.task_id,
                              "next_step": result.get("next_step")})
                return result

            def traced_checkpoint(self, **kwargs):
                result = original_checkpoint(self, **kwargs)
                trace.append({"event": "checkpoint_saved", "at": time.time(),
                              "ok": result.get("ok")})
                return result

            sandbox.delete_sandbox = traced_delete
            JITContextManager.finalize_step = traced_finalize
            JITContextManager.save_checkpoint = traced_checkpoint
        started = time.time()
        app.workers.execute(claimed)
        elapsed = time.time() - started
        details = app.store.task(created["task_id"])
        result = json.loads(details["task"]["result"] or "{}")
        report_path = Path(result.get("artifact") or "")
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() and report_path.is_file() else {}
        return {
            "task_id": created["task_id"],
            "assignment_id": claimed.get("assignment_id"),
            "worker_id": claimed.get("worker_id"),
            "status": details["task"]["status"],
            "result": result,
            "report": report,
            "requests": app.workers.executor.chat_client.requests,
            "sandbox_created": sandbox.created_sandboxes,
            "sandbox_deleted": sandbox.deleted_sandboxes,
            "elapsed_s": round(elapsed, 3),
            "trace": trace or [],
        }
    finally:
        if trace is not None and original_finalize is not None:
            JITContextManager.finalize_step = original_finalize
            JITContextManager.save_checkpoint = original_checkpoint
        app.close()
        sandbox.close()


def marker_counts(requests: list[dict], marker: str) -> dict[str, int]:
    return {
        f"turn_{r['turn']}": sum(str(m.get("content") or "").count(marker) for m in r["messages"])
        for r in requests
    }


def token_breakdown(requests: list[dict]) -> list[dict[str, Any]]:
    """Mutually exclusive token buckets computed from the transport boundary."""
    rows = []
    cumulative = 0
    for request in requests:
        buckets = {k: 0 for k in ("system_tokens", "task_state_tokens", "tool_definition_tokens",
                                  "history_tokens", "memory_index_tokens", "tool_result_tokens")}
        buckets["tool_definition_tokens"] = estimate_tokens(json.dumps(request["tools"], ensure_ascii=False))
        for message in request["messages"]:
            content = str(message.get("content") or "")
            size = estimate_tokens(content)
            if message.get("role") == "system" and content.startswith("WORKING STATE"):
                buckets["task_state_tokens"] += size
            elif message.get("role") == "system" and content.startswith(("REFERENCE ", "INDEX ")):
                buckets["memory_index_tokens"] += size
            elif message.get("role") == "tool":
                buckets["tool_result_tokens"] += size
            elif message.get("role") == "system":
                buckets["system_tokens"] += size
            else:
                buckets["history_tokens"] += size
        content_total = sum(buckets.values())
        envelope = estimate_tokens(json.dumps(request["messages"], ensure_ascii=False)) - content_total
        buckets["protocol_tokens"] = max(0, envelope)
        total = sum(buckets.values())
        cumulative += total
        rows.append({
            "turn": request["turn"], **buckets,
            "total_input_tokens": total, "cumulative_input_tokens": cumulative,
            "input_bytes": len(json.dumps([request["messages"], request["tools"]], ensure_ascii=False).encode()),
        })
    return rows


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


def synthetic_text(tokens: int, marker: str, seed: int = SEED) -> str:
    rng = random.Random(seed)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    # ASCII density is 0.25 token/char in the project estimator: 4 chars = 1 token.
    length = max(1, tokens * 4 - len(marker) - 1)
    filler = "".join(rng.choice(words) for _ in range(max(0, length // 5 - 1)))
    filler = (filler or "a")[:length]
    return f"{marker} {filler}"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- minimal PNG chart writer (no third-party dependency) ---
def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))


def write_line_chart(path: Path, series: list[list[float]], *, width: int = 680, height: int = 260) -> None:
    """Draw axes and colored lines; colors are documented in the report."""
    pixels = bytearray(b"\xf8" * (width * height * 3))

    def put(x: int, y: int, rgb: tuple[int, int, int]) -> None:
        if 0 <= x < width and 0 <= y < height:
            i = (y * width + x) * 3
            pixels[i:i + 3] = bytes(rgb)

    pad = 34
    for x in range(pad, width - 10):
        put(x, height - pad, (60, 60, 60))
    for y in range(10, height - pad + 1):
        put(pad, y, (60, 60, 60))
    values = [v for row in series for v in row]
    maximum = max(values) if values and max(values) > 0 else 1.0
    colors = [(210, 60, 60), (40, 130, 210), (60, 170, 100), (175, 90, 200),
              (225, 150, 40), (60, 180, 180), (120, 120, 120), (240, 100, 170)]
    for index, row in enumerate(series):
        if not row:
            continue
        color = colors[index % len(colors)]
        for i in range(1, len(row)):
            x0 = pad + int((i - 1) * (width - pad - 20) / max(1, len(row) - 1))
            x1 = pad + int(i * (width - pad - 20) / max(1, len(row) - 1))
            y0 = height - pad - int(row[i - 1] / maximum * (height - pad - 20))
            y1 = height - pad - int(row[i] / maximum * (height - pad - 20))
            steps = max(abs(x1 - x0), abs(y1 - y0), 1)
            for s in range(steps + 1):
                put(x0 + (x1 - x0) * s // steps, y0 + (y1 - y0) * s // steps, color)
    raw = b"".join(b"\x00" + bytes(pixels[y * width * 3:(y + 1) * width * 3]) for y in range(height))
    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + _png_chunk(b"IDAT", zlib.compress(raw, 9))
           + _png_chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
