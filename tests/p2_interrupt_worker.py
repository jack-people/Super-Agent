"""P2 same-machine crash/restart worker (isolated subprocess harness).

Each run owns its own temporary root. ``crash`` signals readiness through
``ready.json`` and waits to be killed by the parent; ``restart`` starts a clean
process on the same state with context restore explicitly on/off.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import test_direct_model_executor as dm  # noqa: E402
from p1_interrupt_worker import PersistentSandbox, write_json_atomic  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.config import settings_from_config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.session_log import visible_digest  # noqa: E402

NEW_CONTENT = "def run():\n    return 'v2'\n"
NEW_CONTENT_SHA = __import__("hashlib").sha256(NEW_CONTENT.encode("utf-8")).hexdigest()


class PersistentWorkspaceSandbox(PersistentSandbox):
    """Directory-backed sandbox that survives a process restart.

    Re-attaching to the same workspace root mirrors a remote sandbox that keeps
    running while the worker process is replaced: baseline uploads never
    clobber files that already exist in the workspace.
    """

    def __init__(self, base: Path):
        super().__init__(base)
        self.workspace = base / "workspace"

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._log({"op": "create", "id": "sb-persist"})
        return "sb-persist"

    def _root(self, sandbox_id: str) -> Path:
        return self.workspace

    def upload_files(self, sandbox_id, files):
        root = self._root(sandbox_id)
        import hashlib as _hashlib
        written = {}
        baseline_upload = len(files) > 1
        for rel, content in files.items():
            target = root / rel
            if baseline_upload and target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            written[rel] = {"bytes": len(content),
                            "sha256": _hashlib.sha256(content).hexdigest()}
        self._log({"op": "upload", "id": sandbox_id, "files": written})


def _config(repo: Path, *, restore: bool = False, review: bool = True) -> Config:
    return Config(
        repository="example/demo",
        allowed_actors=("local-user",),
        executor_mode="direct_model",
        evaluator_mode="model_gateway",
        workspace_root=str(repo),
        evaluator_provider="openai_compatible",
        evaluator_endpoint="http://127.0.0.1:9/v1",
        evaluator_model="deepseek-v4-flash",
        executor_model="deepseek-v4-pro",
        evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        opensandbox_domain="http://127.0.0.1:8080",
        opensandbox_image="python:3.12-slim",
        opensandbox_network_policy="deny_all",
        opensandbox_timeout_seconds=120,
        step_delay=0,
        task_timeout=60,
        mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        executor_task_tokens=100000,
        executor_review_enabled=review,
        verifier_max_revisions=2,
        context_management_enabled=True,
        context_session_log_enabled=True,
        context_shadow_rebuild_enabled=True,
        context_restore_enabled=restore,
        context_takeover_enabled=True,
        workers=1,
    )


def _event(text: str, external_id: str):
    return {
        "source": "manual", "external_id": external_id, "repository": "example/demo",
        "actor": "local-user", "kind": "issue", "text": text, "addressed": True,
        "thread_key": f"web:{external_id}",
    }


def _ensure_repo(root: Path) -> Path:
    repo = root / "repo"
    if not repo.exists():
        dm._init_git_repo(repo)
    return repo


def _open(root: Path, *, restore: bool, review: bool = True):
    repo = _ensure_repo(root)
    config = _config(repo, restore=restore, review=review)
    app = Application(root / "state", config)
    sandbox = PersistentWorkspaceSandbox(root / "sandbox")
    old = getattr(app.workers.executor, "client", None)
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    return app, sandbox, config


class ScriptChat:
    """Scripted chat client with a hook at the n-th main request and budget accounting."""
    model = "fake-worker-model"

    def __init__(self, replies, *, sleep_at: int = 0, ready_path: Path | None = None,
                 ready_info: dict | None = None):
        self.replies = list(replies)
        self.sleep_at = sleep_at
        self.ready_path = ready_path
        self.ready_info = ready_info or {}
        self.requests: list[dict] = []

    def complete(self, messages, tools=None, *, budget=None):
        reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
        index = len(self.requests) + 1
        self.requests.append({
            "messages": json.loads(json.dumps(messages)),
            "tools": json.loads(json.dumps(tools or [])),
        })
        if self.sleep_at and index == self.sleep_at and self.ready_path is not None:
            write_json_atomic(self.ready_path, self.ready_info)
            time.sleep(60)
        if not self.replies:
            raise AssertionError("ScriptChat ran out of replies")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages)
        if budget:
            budget.settle(reservation, {
                "prompt_tokens": reply.get("prompt_tokens", 0),
                "completion_tokens": reply.get("completion_tokens", 0),
            })
        return reply


def _reply_tool(call_id: str, name: str, args: dict):
    return {"content": "",
            "tool_calls": [{"id": call_id, "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False)}],
            "finish_reason": "tool_calls", "prompt_tokens": 100, "completion_tokens": 20}


def _replies_write_then_text(call_id: str = "call_w1"):
    return [
        _reply_tool(call_id, "write_file", {"path": "app.py", "content": NEW_CONTENT}),
        dm._reply_text("done"),
    ]


_TASK_SCOPED_INFO_RE = None


def _mask_generated(content: str) -> str:
    """Mask task-scoped generated info ids (content digest prefix is preserved)."""
    global _TASK_SCOPED_INFO_RE
    import re
    if _TASK_SCOPED_INFO_RE is None:
        _TASK_SCOPED_INFO_RE = re.compile(
            r"((?:tool_output|assistant_note|file_observation)-[0-9a-f]{12}-[A-Za-z0-9_.-]+)-[0-9a-f]{16}")
    return _TASK_SCOPED_INFO_RE.sub(r"\1-<task>", content)


def _normalized_request_digest(messages: list[dict]) -> str:
    """Digest of the request with runtime-generated identifiers masked out.

    Only non-semantic runtime values are masked: program-owned state revision /
    epoch / timestamp counters (bumped by crash takeover) and the task-scoped
    suffix of generated information ids.  Content digests, text, tool call ids,
    names, arguments and result mapping remain part of the digest.
    """
    normalized = []
    for message in messages:
        item = dict(message)
        content = str(item.get("content") or "")
        if item.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                state = json.loads(content.split("\n", 1)[1])
                for key in ("revision", "epoch", "updated_at", "task_id"):
                    state.pop(key, None)
                workflow = state.get("workflow")
                if isinstance(workflow, dict):
                    workflow.pop("approval_event", None)
                    workflow.pop("version", None)
                item["content"] = _mask_generated(
                    "WORKING STATE\n" + json.dumps(state, sort_keys=True))
            except Exception:
                item["content"] = _mask_generated(content)
        else:
            # Reference blocks and archived-data projections embed task-scoped
            # generated ids; mask only their runtime suffix, never content digests.
            item["content"] = _mask_generated(content)
        calls = item.get("tool_calls")
        if isinstance(calls, list):
            masked_calls = []
            for call in calls:
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    function = dict(call["function"])
                    if isinstance(function.get("arguments"), str):
                        function["arguments"] = _mask_generated(function["arguments"])
                    masked_calls.append({**call, "function": function})
                else:
                    masked_calls.append(call)
            item["tool_calls"] = masked_calls
        normalized.append(item)
    return visible_digest(normalized)


def _task_id(app) -> str:
    with app.store.tx(write=False) as db:
        row = db.execute("SELECT id FROM tasks ORDER BY created_at DESC LIMIT 1").fetchone()
    return str(row["id"])


def _create_approved_task(app, root: Path) -> str:
    with patch("super_agent.application.requirements.analyze", return_value=dm._draft()):
        request = _event("Update app.py so run() returns v2 and verify it", "p2-task")
        proposal = app.engine.receive(request)
        if proposal.get("decision") == "accepted":
            created = proposal
        else:
            approval = proposal["clarification_prompt"].split("「")[-1].split("」")[0]
            created = app.engine.receive(dict(request, external_id="approve", text=approval))
    assert created["decision"] == "accepted", created
    return str(created["task_id"])


def _report(app, sandbox, task_id: str, chat, error: str = "") -> dict:
    details = app.store.task(task_id)
    task = details["task"]
    result = json.loads(task.get("result") or "{}") if task.get("result") else {}
    report = {}
    if result.get("artifact") and Path(result["artifact"]).exists():
        report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
    worktree = result.get("worktree") or ""
    worktree_app = ""
    if worktree:
        candidate = Path(worktree) / "app.py"
        if candidate.exists():
            worktree_app = candidate.read_text(encoding="utf-8")
    with app.store.tx(write=False) as db:
        outbox = [json.loads(row["payload"])["status"] for row in db.execute(
            "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? "
            "ORDER BY created_at,id", (task_id,)).fetchall()]
        uploads = []
        for line in (sandbox.log.read_text(encoding="utf-8").splitlines()
                     if sandbox.log.exists() else []):
            entry = json.loads(line)
            if entry.get("op") == "upload":
                uploads.append(entry)
    try:
        (sandbox.base.parent / "requests.json").write_text(
            json.dumps(chat.requests, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    first = chat.requests[0] if chat.requests else None
    context_state = (report.get("context") or {}).get("state") or {}
    root = sandbox.base.parent
    ledger = _budget_ledger(root)
    intents = []
    instructions = []
    state_view = None
    restore_diagnostic = None
    if app.context_store is not None:
        try:
            intents = [
                {"tool": str((item.get("payload") or {}).get("tool") or ""),
                 "status": str(item.get("status") or ""),
                 "applied": (item.get("result") or {}).get("applied"),
                 "call_id": str((item.get("payload") or {}).get("call_id") or "")}
                for item in app.context_store.intents(task_id)
            ]
            instructions = [
                {"seq": int(row["seq"]), "event_id": str(row["event_id"]),
                 "applied": int(row["applied"]), "kind": str(row["kind"]),
                 "text": str(row.get("text") or "")[:80]}
                for row in app.context_store.instructions(task_id)
            ]
            stored_state = app.context_store.get_state(task_id)
            if stored_state is not None:
                state_view = {
                    "instruction_version": int(stored_state.instruction_version),
                    "readonly": bool(stored_state.readonly),
                    "suspended": bool(stored_state.suspended),
                    "constraints": list(stored_state.constraints),
                    "current_step": (stored_state.current_step or {}).get("id"),
                    "revision": int(stored_state.revision),
                }
            diagnostic = JITContextManager(
                app.context_store, settings_from_config(app.engine.config), task_id=task_id,
                project="example/demo", owner="w-diagnostic")
            rebuilt = diagnostic.replay_rebuild(expected_project="example/demo",
                                                authorize=lambda task, checkpoint: True)
            restore_diagnostic = {key: rebuilt.get(key) for key in (
                "status", "reason", "restore_allowed", "restore_block_reason",
                "missing_calls", "confirmed_calls", "protocol", "entries_read",
                "checkpoint_seq", "unsettled_request", "history_count")}
        except Exception as exc:  # noqa: BLE001 - diagnostics must not hide the report
            restore_diagnostic = {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "task_id": task_id,
        "status": task.get("status"),
        "error": task.get("error") or "",
        "execute_error": error,
        "worktree_app": worktree_app,
        "outbox_statuses": outbox,
        "assignment_count": len(app.store.assignments(task_id)),
        "request_count": len(chat.requests),
        "first_request_digest": _normalized_request_digest(first["messages"]) if first else "",
        "request_digests": [_normalized_request_digest(req["messages"]) for req in chat.requests],
        "first_request_exact_digest": visible_digest(first["messages"]) if first else "",
        "first_request_tools": [t.get("function", {}).get("name") for t in (first or {}).get("tools", [])],
        "shadow": report.get("context_shadow_compare"),
        "restore": report.get("context_restore"),
        "budget": report.get("budget"),
        "budget_ledger": ledger,
        "intents": intents,
        "instructions": instructions,
        "context_state": state_view,
        "restore_diagnostic": restore_diagnostic,
        "instruction_cursor": context_state.get("instruction_version"),
        "checkpoint": context_state.get("current_step"),
        "report_tool_calls": report.get("tool_calls"),
        "uploads_new_content": sum(
            1 for entry in uploads
            if isinstance((entry.get("files") or {}).get("app.py"), dict)
            and (entry.get("files") or {})["app.py"].get("sha256") == NEW_CONTENT_SHA),
        "upload_events": len(uploads),
    }


def _budget_ledger(root: Path) -> dict:
    path = root / "state" / "worker-budget.sqlite"
    if not path.exists():
        return {"exists": False, "charges": 0, "pending": 0, "tokens": 0}
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT tokens, pending FROM charges ORDER BY id").fetchall()
    return {"exists": True, "charges": len(rows),
            "pending": sum(int(row[1] or 0) for row in rows),
            "tokens": sum(int(row[0] or 0) for row in rows)}


def _control_replies(breakpoint: str):
    if breakpoint in ("after_read_checkpoint", "amend_readonly", "inflight_readonly",
                      "pause_resume", "cancel_after_crash", "supplement_once"):
        return [
            _reply_tool("call_r1", "read_file", {"path": "app.py"}),
            _reply_tool("call_w1", "write_file", {"path": "app.py", "content": NEW_CONTENT}),
            dm._reply_text("done"),
        ]
    if breakpoint == "partial_after_checkpoint":
        return [
            _reply_tool("call_r1", "read_file", {"path": "app.py"}),
            {"content": "",
             "tool_calls": [
                 {"id": "call_p2", "name": "write_file",
                  "arguments": json.dumps({"path": "app.py", "content": NEW_CONTENT})},
                 {"id": "call_p3", "name": "read_file",
                  "arguments": json.dumps({"path": "app.py"})},
             ],
             "finish_reason": "tool_calls", "prompt_tokens": 100,
             "completion_tokens": 20},
            dm._reply_text("done"),
        ]
    return _replies_write_then_text()


def mode_control(root: Path, args):
    app, sandbox, config = _open(root, restore=False, review=bool(getattr(args, "review", 1)))
    try:
        task_id = _create_approved_task(app, root)
        claimed = app.engine.claim("w-ctrl")
        chat = ScriptChat(_control_replies(args.breakpoint))
        app.workers.executor.chat_client = chat
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            app.workers.execute(claimed)
        payload = _report(app, sandbox, task_id, chat)
        (root / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    finally:
        app.close()


def mode_crash(root: Path, args):
    app, sandbox, config = _open(root, restore=bool(args.restore), review=bool(getattr(args, "review", 1)))
    try:
        task_id = _create_approved_task(app, root)
        claimed = app.engine.claim("w-crash")
        ready = root / "ready.json"
        info = {"task_id": task_id, "breakpoint": args.breakpoint}
        breakpoint = args.breakpoint
        original_begin = JITContextManager.begin_side_effect
        original_confirm = JITContextManager.confirm_side_effect
        original_progress = JITContextManager.save_progress_checkpoint
        original_result = JITContextManager.record_tool_result_event

        def hooked_begin(self, *a, **kw):
            result = original_begin(self, *a, **kw)
            if (breakpoint == "intent_pending" and kw.get("tool") == "write_file"
                    and not result.get("duplicate") and not ready.exists()):
                write_json_atomic(ready, info)
                time.sleep(60)
            return result

        def hooked_confirm(self, intent_key, result, **kw):
            if (breakpoint == "confirm_pending" and result.get("applied")
                    and not ready.exists()):
                write_json_atomic(ready, info)
                time.sleep(60)
            return original_confirm(self, intent_key, result, **kw)

        def hooked_progress(self):
            result = original_progress(self)
            if (breakpoint in ("after_checkpoint", "after_read_checkpoint", "amend_readonly",
                               "inflight_readonly", "pause_resume", "cancel_after_crash",
                               "supplement_once")
                    and result.get("ok") and not ready.exists()):
                write_json_atomic(ready, info)
                time.sleep(60)
            return result

        def hooked_result(self, *a, **kw):
            result = original_result(self, *a, **kw)
            target = ("call_p2" if breakpoint == "partial_after_checkpoint" else "call_p1")
            if (breakpoint in ("partial_tool_group", "partial_after_checkpoint")
                    and kw.get("call_id") == target and not ready.exists()):
                write_json_atomic(ready, info)
                time.sleep(60)
            return result

        JITContextManager.begin_side_effect = hooked_begin
        JITContextManager.confirm_side_effect = hooked_confirm
        JITContextManager.save_progress_checkpoint = hooked_progress
        JITContextManager.record_tool_result_event = hooked_result
        try:
            if breakpoint in ("after_read_checkpoint", "amend_readonly", "inflight_readonly",
                              "pause_resume", "cancel_after_crash", "supplement_once"):
                crash_replies = _control_replies(breakpoint)
            elif breakpoint == "partial_tool_group":
                crash_replies = [
                    {"content": "",
                     "tool_calls": [
                         {"id": "call_p1", "name": "write_file",
                          "arguments": json.dumps({"path": "app.py", "content": NEW_CONTENT})},
                         {"id": "call_p2", "name": "read_file",
                          "arguments": json.dumps({"path": "app.py"})},
                     ],
                     "finish_reason": "tool_calls", "prompt_tokens": 100,
                     "completion_tokens": 20},
                    dm._reply_text("done"),
                ]
            elif breakpoint == "partial_after_checkpoint":
                crash_replies = [
                    _reply_tool("call_r1", "read_file", {"path": "app.py"}),
                    {"content": "",
                     "tool_calls": [
                         {"id": "call_p2", "name": "write_file",
                          "arguments": json.dumps({"path": "app.py", "content": NEW_CONTENT})},
                         {"id": "call_p3", "name": "read_file",
                          "arguments": json.dumps({"path": "app.py"})},
                     ],
                     "finish_reason": "tool_calls", "prompt_tokens": 100,
                     "completion_tokens": 20},
                    dm._reply_text("done"),
                ]
            else:
                crash_replies = _replies_write_then_text()
            chat = ScriptChat(
                crash_replies,
                sleep_at=2 if breakpoint == "after_request" else 0,
                ready_path=ready, ready_info=info,
            )
            app.workers.executor.chat_client = chat
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                       return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
                app.workers.execute(claimed)
        finally:
            JITContextManager.begin_side_effect = original_begin
            JITContextManager.confirm_side_effect = original_confirm
            JITContextManager.save_progress_checkpoint = original_progress
            JITContextManager.record_tool_result_event = original_result
    finally:
        app.close()


def mode_restart(root: Path, args):
    restore = bool(args.restore)
    breakpoint = args.breakpoint
    app, sandbox, config = _open(root, restore=restore, review=bool(getattr(args, "review", 1)))
    try:
        with app.store.tx(write=False) as db:
            task_id = str(db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"])
        # Simulate lease expiry while the process was dead (P1 takeover rule).
        with app.context_store.tx() as db:
            db.execute(
                "UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' "
                "WHERE task_id=?", (task_id,))
            db.execute(
                "UPDATE ctx_checkpoints SET lease_until='2000-01-01T00:00:00.000+00:00' "
                "WHERE task_id=?", (task_id,))
        app.engine.recover()
        claimed = app.engine.claim("w-restart")
        if claimed is None:
            current = app.store.task(task_id)["task"]
            chat = ScriptChat([])
            payload = _report(app, sandbox, task_id, chat, "")
            payload.update({"breakpoint": breakpoint, "restore_enabled": restore,
                            "claimable": False, "task_status": current.get("status"),
                            "task_error": current.get("error") or ""})
            (root / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
            return
        if breakpoint == "after_checkpoint":
            replies = [dm._reply_text("done")]
        elif breakpoint == "after_request":
            replies = _replies_write_then_text()
        elif breakpoint == "intent_pending":
            replies = [
                _reply_tool("call_w2", "write_file", {"path": "app.py", "content": NEW_CONTENT}),
                dm._reply_text("done"),
            ]
        elif breakpoint == "confirm_pending":
            replies = [dm._reply_text("done")]
        elif breakpoint in ("after_read_checkpoint", "amend_readonly", "supplement_once",
                            "pause_resume", "cancel_after_crash"):
            replies = [
                _reply_tool("call_w1", "write_file", {"path": "app.py", "content": NEW_CONTENT}),
                dm._reply_text("done"),
            ]
        elif breakpoint == "inflight_readonly":
            def inject_readonly(messages):
                app.engine.receive({
                    "source": "manual", "external_id": "p2-inflight-readonly",
                    "repository": "example/demo", "actor": "local-user", "kind": "comment",
                    "text": "补充：改为只读，只分析，不再修改", "addressed": True,
                    "thread_key": "web:p2-task",
                })
                return _reply_tool("call_w1", "write_file",
                                   {"path": "app.py", "content": NEW_CONTENT})
            replies = [inject_readonly, dm._reply_text("done")]
        else:
            replies = _replies_write_then_text()
        chat = ScriptChat(replies)
        app.workers.executor.chat_client = chat
        error = ""
        try:
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                       return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
                app.workers.execute(claimed)
        except Exception as exc:  # noqa: BLE001 - blocked restarts are reported
            error = f"{type(exc).__name__}: {exc}"
        payload = _report(app, sandbox, task_id, chat, error)
        payload["breakpoint"] = breakpoint
        payload["restore_enabled"] = restore
        payload["claimable"] = True
        (root / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    finally:
        app.close()


def mode_tamper(root: Path, args):
    """Corrupt durable state in a clean process to verify restore refusal paths."""
    with sqlite3.connect(root / "state" / "super-agent.sqlite") as db:
        kind = args.tamper
        if kind == "corrupt_log":
            # Force the rebuild to read entries from the start and break one.
            db.execute("UPDATE ctx_checkpoints SET last_seq=0 "
                       "WHERE task_id=(SELECT id FROM tasks LIMIT 1)")
            db.execute("UPDATE ctx_session_entries SET payload_json='{not json' "
                       "WHERE task_id=(SELECT id FROM tasks LIMIT 1) AND seq=1")
        elif kind == "artifact_corrupt":
            db.execute("UPDATE ctx_artifacts SET content='not json' "
                       "WHERE task_id=(SELECT id FROM tasks LIMIT 1) "
                       "AND kind='checkpoint_history'")
        elif kind == "project_mismatch":
            db.execute("UPDATE ctx_checkpoints SET project='other/project' "
                       "WHERE task_id=(SELECT id FROM tasks LIMIT 1)")
        elif kind == "expired_ref":
            db.execute("UPDATE ctx_artifacts SET replayable=0 "
                       "WHERE task_id=(SELECT id FROM tasks LIMIT 1) "
                       "AND kind='checkpoint_history'")
        else:
            raise ValueError(f"unknown tamper: {kind}")
    (root / "tamper.json").write_text(json.dumps({"tamper": kind}, ensure_ascii=False),
                                      encoding="utf-8")


def mode_action(root: Path, args):
    """Apply a user control action (amendment / supplement / pause / resume / cancel) in a clean process."""
    app, sandbox, config = _open(root, restore=False)
    try:
        with app.store.tx(write=False) as db:
            row = db.execute(
                "SELECT t.id, k.thread_id FROM tasks t JOIN tickets k ON k.id=t.id LIMIT 1"
            ).fetchone()
        task_id = str(row["id"])
        action = args.action
        if action in ("amend_readonly", "supplement"):
            text = ("补充：改为只读，只分析，不再修改" if action == "amend_readonly"
                    else "补充：修改后必须保留 run() 名称")
            outcome = app.engine.receive({
                "source": "manual", "external_id": f"p2-{action}", "repository": "example/demo",
                "actor": "local-user", "kind": "comment", "text": text, "addressed": True,
                "thread_key": "web:p2-task",
            })
            info = {"decision": outcome.get("decision"), "task_id": outcome.get("task_id")}
        elif action == "pause":
            info = app.engine.control(task_id, "pause")
        elif action == "resume":
            info = app.engine.control(task_id, "resume")
        elif action == "cancel":
            info = app.engine.cancel(task_id)
        elif action == "recover":
            info = app.engine.recover()
        else:
            raise ValueError(f"unknown action: {action}")
        payload = {"action": action, "task_id": task_id, "result": info}
        (root / "action.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    finally:
        app.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--breakpoint", default="after_checkpoint")
    parser.add_argument("--restore", type=int, default=0)
    parser.add_argument("--action", default="")
    parser.add_argument("--tamper", default="")
    parser.add_argument("--review", type=int, default=1)
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    globals()[f"mode_{args.mode}"](args.root, args)


if __name__ == "__main__":
    main()
