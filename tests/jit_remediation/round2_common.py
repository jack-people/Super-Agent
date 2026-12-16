"""Round-2 harness helpers: real Workers.execute path with injectable hooks.

Only external transports (model client, sandbox client, inbox channel) are
replaced; task progress, verification, instruction application and final gate
are always driven by production code.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ROOT, SEED, ScriptedClient, config_for, event, reply_text, reply_tool,
    synthetic_text, marker_counts, token_breakdown, write_jsonl,
    ContextSettings, ContextStore, JITContextManager,
)
from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.runtime.context.config import settings_from_config  # noqa: E402
from super_agent.runtime.model_worker import run_tool_loop  # noqa: E402
from super_agent.tools.dispatcher import ToolDispatcher  # noqa: E402
from tests.test_direct_model_executor import LocalSandboxClient, _init_git_repo  # noqa: E402


class HookedScriptedClient(ScriptedClient):
    """Scripted model transport that can run a hook right before each reply."""

    def __init__(self, turns, on_request: Callable[[int], None] | None = None):
        super().__init__(turns)
        self.on_request = on_request

    def complete(self, messages, tools=None, **kwargs):
        index = len(self.requests)
        if self.on_request is not None:
            self.on_request(index)
        return super().complete(messages, tools, **kwargs)


class DispatchCounter:
    """Counts tool dispatches at the registry dispatcher boundary."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.calls: list[dict[str, Any]] = []
        self._original = None

    def __enter__(self):
        counter = self
        self._original = ToolDispatcher.execute

        def wrapped(dispatcher_self, registry, name, arguments, context):
            counter.counts[name] = counter.counts.get(name, 0) + 1
            counter.calls.append({"name": name, "arguments": json.loads(json.dumps(arguments, ensure_ascii=False))})
            return counter._original(dispatcher_self, registry, name, arguments, context)

        ToolDispatcher.execute = wrapped
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._original is not None:
            ToolDispatcher.execute = self._original
        return False


def _write_fixture_repo(repo: Path, files: dict[str, str] | None) -> None:
    if not (repo / ".git").exists():
        _init_git_repo(repo)
    for name, content in (files or {}).items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_text(encoding="utf-8", errors="replace") == content:
            continue
        target.write_text(content, encoding="utf-8")
    if files:
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"], capture_output=True)
        if staged.returncode != 0:
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "acceptance fixtures"],
                           check=True, capture_output=True)


def run_round2(root: Path, *, turns: list[Callable], external_id: str, text: str,
               files: dict[str, str] | None = None, enabled: bool = True,
               instructions: list[str] | None = None, timeout: float = 120.0,
               max_steps: int = 24, required_checks: list[str] | None = None,
               task_patch: dict[str, Any] | None = None,
               synthetic_events: list[dict[str, Any]] | None = None,
               on_request: Callable[[int, dict[str, Any]], None] | None = None,
               on_sandbox_delete: Callable[[str, dict[str, Any]], None] | None = None,
               database_url: str | None = None,
               config_extra: dict[str, Any] | None = None,
               event_thread_key: str | None = None,
               event_kwargs: dict[str, Any] | None = None,
               count_dispatches: bool = True) -> dict[str, Any]:
    """Drive Workers.execute -> DirectModelExecutor.execute -> run_tool_loop -> manager."""
    repo = root / "repo"
    _write_fixture_repo(repo, files)
    sandbox = LocalSandboxClient()
    config_kwargs: dict[str, Any] = {}
    cfg = config_for(repo, enabled=enabled, max_steps=max_steps, timeout=timeout)
    if config_extra:
        import dataclasses
        known = {field.name for field in dataclasses.fields(cfg)}
        cfg = dataclasses.replace(cfg, **{k: v for k, v in config_extra.items() if k in known})
    app = Application(root / "state", cfg, database_url=database_url)
    old = app.workers.executor.client
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    context: dict[str, Any] = {"app": app, "task_id": None, "assignment_id": None,
                               "owner": None, "synthetic_served": False}
    if on_request is not None:
        def request_hook(index: int):
            on_request(index, context)
        app.workers.executor.chat_client = HookedScriptedClient(turns, on_request=request_hook)
    else:
        app.workers.executor.chat_client = HookedScriptedClient(turns)
    original_execute = app.workers.executor.execute

    def wrapped_execute(task, workspace, **kwargs):
        poll = kwargs.get("poll_inbox")
        if synthetic_events and poll is not None:
            def wrapped_poll():
                real = list(poll() or [])
                if not context["synthetic_served"]:
                    context["synthetic_served"] = True
                    return real + [dict(item) for item in synthetic_events]
                return real
            kwargs["poll_inbox"] = wrapped_poll
        return original_execute(task, workspace, **kwargs)

    app.workers.executor.execute = wrapped_execute
    original_delete = sandbox.delete_sandbox
    if on_sandbox_delete is not None:
        def delete_hook(sid):
            try:
                on_sandbox_delete(sid, context)
            finally:
                return original_delete(sid)
        sandbox.delete_sandbox = delete_hook
    counter = DispatchCounter()
    try:
        with counter:
            if event_thread_key:
                payload = dict(event(text, external_id))
                payload["thread_key"] = event_thread_key
                if event_kwargs:
                    payload.update(event_kwargs)
                created = app.engine.receive(payload)
            else:
                created = app.engine.receive(event(text, external_id))
            task_id = created["task_id"]
            context["task_id"] = task_id
            for index, extra in enumerate(instructions or []):
                if app.context_store is not None:
                    app.context_store.append_instruction(
                        task_id, f"harness-instruction:{external_id}:{index}", str(extra), "user",
                    )
            claimed = app.engine.claim(worker_id="acceptance-worker")
            if claimed is None:
                raise RuntimeError("claim returned no task")
            context["assignment_id"] = claimed.get("assignment_id")
            context["owner"] = claimed.get("assignment_id") or f"{claimed['id']}:{claimed.get('attempt', 0)}"
            if required_checks is not None:
                claimed["required_checks"] = list(required_checks)
            if task_patch:
                claimed.update(task_patch)
            started = time.time()
            app.workers.execute(claimed)
            elapsed = time.time() - started
        details = app.store.task(task_id)
        result = json.loads(details["task"]["result"] or "{}")
        report_path = Path(result.get("artifact") or "")
        report = {}
        if report_path.exists() and report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
        state = None
        instruction_rows: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        if app.context_store is not None:
            try:
                stored = app.context_store.get_state(task_id)
                state = stored.to_dict() if stored is not None else None
            except Exception:
                state = None
            try:
                with app.context_store.tx(write=False) as db:
                    rows = db.execute(
                        "SELECT task_id,seq,event_id,text,author,applied,supersedes "
                        "FROM ctx_instructions WHERE task_id=? ORDER BY seq", (task_id,)
                    ).fetchall()
                instruction_rows = [{k: row[k] for k in row.keys()} for row in rows]
            except Exception:
                instruction_rows = []
            try:
                events = app.context_store.events(task_id)
            except Exception:
                events = []
            try:
                candidates = app.context_store.candidates()
            except Exception:
                candidates = []
        return {
            "task_id": task_id,
            "assignment_id": claimed.get("assignment_id"),
            "worker_id": claimed.get("worker_id"),
            "status": details["task"]["status"],
            "result": result,
            "report": report,
            "state": state,
            "instructions": instruction_rows,
            "events": events,
            "candidates": candidates,
            "requests": app.workers.executor.chat_client.requests,
            "sandbox_created": sandbox.created_sandboxes,
            "sandbox_deleted": sandbox.deleted_sandboxes,
            "commands": sandbox.commands_run,
            "dispatch_counts": dict(counter.counts),
            "dispatch_calls": list(counter.calls),
            "elapsed_s": round(elapsed, 3),
            "thread_id": created.get("thread_id"),
            "decision": created.get("decision"),
            "context": context,
        }
    finally:
        app.close()
        sandbox.close()


def start_manager_task(manager: JITContextManager, *, required_checks: list[str] | None = None,
                       **kwargs) -> Any:
    """Call start_task with required_checks when the implementation supports it."""
    import inspect

    params = inspect.signature(manager.start_task).parameters
    if "required_checks" in params and required_checks is not None:
        kwargs["required_checks"] = list(required_checks)
    return manager.start_task(**kwargs)


def loop_probe(*, task_id: str, db_path: Path, turns: list[Callable],
               poll_batches: list[list[dict[str, Any]]] | None = None,
               max_steps: int = 8, required_checks: list[str] | None = None,
               execute_spy: Callable[[str, dict[str, Any]], str] | None = None,
               settings: ContextSettings | None = None) -> dict[str, Any]:
    """Run run_tool_loop with a real JITContextManager and scripted inbox batches."""
    store = ContextStore.sqlite(db_path)
    manager = JITContextManager(store, settings or ContextSettings(), task_id=task_id, owner="loop-owner")
    start_manager_task(
        manager, required_checks=list(required_checks or []),
        task_id=task_id, goal="loop probe", constraints=["keep API"], acceptance=["ok"],
        user_prompt="loop probe task", instruction_event_id=f"{task_id}:start",
        first_step={"id": "S1", "objective": "probe", "requires": [],
                    "checks": list(required_checks or [])},
    )
    batches = [list(batch) for batch in (poll_batches or [])]
    calls: list[dict[str, Any]] = []

    def poll_inbox():
        if batches:
            return batches.pop(0)
        return []

    def default_execute(name, args):
        calls.append({"name": name, "args": json.loads(json.dumps(args, ensure_ascii=False))})
        return json.dumps({"ok": True, "tool": name}, ensure_ascii=False)

    spy = execute_spy or default_execute
    client = HookedScriptedClient(turns)
    try:
        result = run_tool_loop(
            client=client, system_prompt="system", user_prompt="probe",
            tools=[], execute_tool=spy, max_steps=max_steps,
            deadline=time.monotonic() + 60, context_manager=manager,
            poll_inbox=poll_inbox,
        )
        state = manager.state.to_dict()
        with store.tx(write=False) as db:
            rows = db.execute(
                "SELECT task_id,seq,event_id,text,author,applied,supersedes "
                "FROM ctx_instructions WHERE task_id=? ORDER BY seq", (task_id,)
            ).fetchall()
        instructions = [{k: row[k] for k in row.keys()} for row in rows]
        events = store.events(task_id)
        return {"result": result, "state": state, "instructions": instructions,
                "events": events, "spy_calls": calls, "requests": client.requests}
    finally:
        store.close()


def completed_manager(task_id: str, db_path: Path, *, required_checks: list[str] | None = None,
                      snapshot: str = "a" * 64, instruction_version: int | None = None,
                      scope_hashes: dict[str, str] | None = None) -> tuple[ContextStore, JITContextManager]:
    """Create a finished task with one verified step (manager-level fixture)."""
    store = ContextStore.sqlite(db_path)
    manager = JITContextManager(store, ContextSettings(), task_id=task_id, owner="owner-a")
    checks = list(required_checks or [])
    start_manager_task(
        manager, required_checks=checks,
        task_id=task_id, goal="finish", constraints=["keep API"], acceptance=["done"],
        user_prompt="finish task", instruction_event_id=f"{task_id}:start",
        first_step={"id": "S1", "objective": "finish", "requires": [], "checks": checks},
    )
    manager.sync_instructions()
    state = manager.state
    requested = manager.step_complete(step_id="S1", revision=state.revision,
                                      artifact_refs=["app.py"], pending_checks=checks)
    if not requested.get("ok"):
        raise RuntimeError(f"step_complete failed: {requested}")
    evidence = make_evidence(
        task_id=task_id, step_id="S1", required_checks=checks,
        snapshot=snapshot, instruction_version=state.instruction_version,
        scope_hashes=scope_hashes or {"app.py": "f" * 64},
    )
    finalized = manager.finalize_step(verification=evidence, snapshot_sha256=snapshot)
    if not finalized.get("ok"):
        raise RuntimeError(f"finalize_step failed: {finalized}")
    return store, manager


def make_evidence(*, task_id: str, step_id: str, required_checks: list[str], snapshot: str,
                  instruction_version: int, scope_hashes: dict[str, str] | None = None,
                  passed_checks: list[str] | None = None, failed_checks: dict[str, str] | None = None,
                  status: str = "passed", source: str = "trusted_check_runner") -> dict[str, Any]:
    """Build evidence in the normalized shape produced by the executor."""
    passed = list(passed_checks if passed_checks is not None else required_checks)
    failed_checks = dict(failed_checks or {})
    check_rows = []
    for check_id in passed:
        check_rows.append({
            "check_id": check_id, "profile": check_id, "status": "passed",
            "snapshot_sha256": snapshot, "exit_code": 0,
            "test_count": 1 if check_id == "python_unittest" else None,
            "output_sha256": "0" * 64, "duration_ms": 1,
        })
    for check_id, fail_status in failed_checks.items():
        check_rows.append({
            "check_id": check_id, "profile": check_id, "status": fail_status,
            "snapshot_sha256": snapshot, "exit_code": 1 if fail_status == "failed" else None,
            "test_count": 0 if fail_status == "zero_tests" else None,
            "output_sha256": "1" * 64, "duration_ms": 1,
        })
    return {
        "status": status, "task_id": task_id, "step_id": step_id, "scope": step_id,
        "profile": passed[0] if passed else (next(iter(failed_checks), "")),
        "check_id": passed[0] if passed else (next(iter(failed_checks), "")),
        "checks": check_rows, "required_checks": list(required_checks),
        "snapshot_sha256": snapshot, "scope_hashes": dict(scope_hashes or {}),
        "instruction_version": instruction_version, "source": source,
        "reason": "" if status == "passed" else status,
    }


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def safe_call(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        value = fn()
        return value if isinstance(value, dict) else {"value": value}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-1500:]}
