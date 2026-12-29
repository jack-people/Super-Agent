"""P2 long-task (50 deterministic rounds) crash/restore drill worker.

Runs through the real direct_model executor with a scripted model, a persistent
workspace sandbox and a small context window so model-directed compression and
evidence retrieval happen during the task. ``crash`` kills at the checkpoint
after round 34 (next request not sent); ``restart`` continues in a clean process.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import p2_interrupt_worker as base  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402

from super_agent.application.context_builder import estimate_tokens  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402

NEW_CONTENT = base.NEW_CONTENT
TARGET_TOKENS = 4200
SOFT_LIMIT = 3000
RESERVE_TOKENS = 512
PREVIEW_CHARS = 700
TOTAL_ROUNDS = 50
CRASH_AFTER_ROUND = 34


def data_content() -> str:
    lines = []
    for i in range(200):
        lines.append(f"line {i:03d}: " + " ".join(f"w{(i * 7 + j) % 97:02d}" for j in range(14)))
    return "\n".join(lines) + "\n"


def long_config(repo: Path, *, restore: bool = False, management: bool = True,
                log: bool = True, shadow: bool = True, target: int = TARGET_TOKENS,
                preview: int = PREVIEW_CHARS) -> Config:
    return Config(
        repository="example/demo", allowed_actors=("local-user",),
        executor_mode="direct_model", evaluator_mode="model_gateway",
        workspace_root=str(repo), evaluator_provider="openai_compatible",
        evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="deepseek-v4-flash",
        executor_model="deepseek-v4-pro", evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        opensandbox_domain="http://127.0.0.1:8080", opensandbox_image="python:3.12-slim",
        opensandbox_network_policy="deny_all", opensandbox_timeout_seconds=120,
        step_delay=0, task_timeout=120,
        mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        executor_task_tokens=2_000_000, executor_review_enabled=True,
        executor_max_steps=100, executor_repeat_limit=0, executor_stall_limit=0,
        verifier_max_revisions=1,
        context_management_enabled=management, context_session_log_enabled=log,
        context_shadow_rebuild_enabled=shadow, context_restore_enabled=restore,
        context_takeover_enabled=True,
        context_target_tokens=target, context_soft_limit_tokens=min(SOFT_LIMIT, target - 100),
        context_reserve_tokens=RESERVE_TOKENS, context_tool_preview_chars=preview,
        context_recent_turns=8,
        workers=1,
    )


def fixture_bytes(line_ending: str = "crlf") -> bytes:
    """Fixture bytes for the chosen line ending, independent of host OS.

    Both LF and CRLF are first-class scenarios.  Each scenario compares its own
    control and restored runs against the same input; the two scenarios are not
    required to produce equal digests between themselves.
    """
    text = data_content()
    if line_ending == "crlf":
        text = text.replace("\n", "\r\n")
    elif line_ending != "lf":
        raise ValueError(f"unsupported line ending: {line_ending}")
    return text.encode("utf-8")


def ensure_repo(root: Path, *, line_ending: str = "crlf") -> Path:
    repo = root / "repo"
    if not (repo / ".git").exists():
        dm._init_git_repo(repo)
        # Pin the fixture to explicit bytes on every platform so the request
        # digests are OS-independent.  The line ending is a test parameter, not
        # a workaround: LF and CRLF are both exercised and each must replay
        # byte-for-byte across a crash/restore within its own scenario.
        (repo / "data.txt").write_bytes(fixture_bytes(line_ending))
        subprocess.run(["git", "-C", str(repo), "add", "data.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add data"], check=True,
                       capture_output=True)
    return repo


def open_app(root: Path, *, restore: bool = False, management: bool = True,
             log: bool = True, shadow: bool = True, target: int = TARGET_TOKENS,
             preview: int = PREVIEW_CHARS, line_ending: str = "crlf"):
    repo = ensure_repo(root, line_ending=line_ending)
    config = long_config(repo, restore=restore, management=management, log=log,
                         shadow=shadow, target=target, preview=preview)
    app = Application(root / "state", config)
    sandbox = base.PersistentWorkspaceSandbox(root / "sandbox")
    old = getattr(app.workers.executor, "client", None)
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    return app, sandbox, config


def _last_assistant_call(messages: list[dict]) -> tuple[str, str, str]:
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            call = message["tool_calls"][-1]
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            return (str(call.get("id") or ""), str(function.get("name") or ""),
                    str(function.get("arguments") or ""))
    return "", "", ""


def _find_tool_env(messages: list[dict], predicate) -> dict:
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        try:
            env = json.loads(str(message.get("content") or "{}"))
        except ValueError:
            continue
        if isinstance(env, dict) and predicate(env):
            return env
    return {}


def round_reply(messages: list[dict]) -> dict:
    """Deterministic reply for the next round, derived from the visible tail only."""
    last_call, last_name, last_args = _last_assistant_call(messages)
    rnd = int(last_call[1:]) + 1 if last_call.startswith("c") and last_call[1:].isdigit() else 1
    if rnd >= TOTAL_ROUNDS:
        return dm._reply_text("done")
    if rnd == 45:
        return base._reply_tool(f"c{rnd}", "write_file",
                                {"path": "app.py", "content": NEW_CONTENT})
    if rnd % 10 == 0:
        return base._reply_tool(f"c{rnd}", "write_file",
                                {"path": "notes.txt", "content": f"note round {rnd}\n"})
    if rnd == 22:
        # Retrieve the original evidence behind an archived (L2) observation.
        archived = _find_tool_env(
            messages, lambda env: env.get("retention") == "L2"
            and str(env.get("context_ref") or "").startswith("tool_output-"))
        if archived:
            return base._reply_tool(f"c{rnd}", "memory_load",
                                    {"id": archived["context_ref"], "level": "L2"})
    if rnd == 23 and last_name == "memory_load":
        # Repeated retrieval of the same evidence must stay idempotent.
        try:
            ref = json.loads(last_args).get("id")
        except ValueError:
            ref = ""
        if ref:
            return base._reply_tool(f"c{rnd}", "memory_load", {"id": ref, "level": "L2"})
    if rnd == 21 and last_name == "write_file" and "notes.txt" in last_args:
        # Keep the notes observation resident for the rest of the step.
        notes = _find_tool_env(
            messages, lambda env: env.get("tool") == "write_file"
            and "notes.txt" in str(env.get("preview") or ""))
        if notes:
            return base._reply_tool(f"c{rnd}", "memory_pin",
                                    {"id": notes["context_ref"], "expires_step": "S1",
                                     "reason": "keep notes evidence until the step ends"})
    offset = 0 if rnd % 7 == 0 else (rnd * 7) % 170
    return base._reply_tool(f"c{rnd}", "read_file", {"path": "data.txt", "offset": offset,
                                                     "limit": 20})


class LongScriptChat:
    """Scripted model: main rounds plus deterministic pressure review replies."""
    model = "fake-worker-model"

    def __init__(self, *, sleep_at: int = 0, ready_path: Path | None = None,
                 ready_info: dict | None = None, holder: dict | None = None,
                 bad_review: bool = False):
        self.bad_review = bad_review
        self.sleep_at = sleep_at
        self.ready_path = ready_path
        self.ready_info = ready_info or {}
        self.holder = holder if holder is not None else {}
        self.main_requests: list[dict] = []
        self.request_digests: list[str] = []
        self.request_bytes: list[int] = []
        self.review_calls = 0
        self.compress_calls = 0
        self.review_tokens = 0
        self.main_prompt_tokens = 0
        self.main_completion_tokens = 0
        self.first_request_messages: list[dict] = []
        self.first_request_tools: list = []

    def complete(self, messages, tools=None, *, budget=None):
        reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
        system = str((messages[0] or {}).get("content") or "") if messages else ""
        if "Manage working memory" in system:
            self.review_calls += 1
            if self.bad_review:
                return {"content": "not-json", "tool_calls": [], "finish_reason": "stop",
                        "prompt_tokens": 1, "completion_tokens": 1}
            payload = json.loads(str(messages[-1].get("content") or "{}"))
            items = payload.get("items") or {}
            keys = list(items.keys())
            if "Shorten the needed items" in system:
                self.compress_calls += 1
                shortened = {}
                for key in keys:
                    body = str(items[key])
                    shorter = body[:max(1, len(body) // 2)]
                    if estimate_tokens(shorter) < estimate_tokens(body):
                        shortened[key] = shorter
                content = json.dumps(shortened)
            elif int(hashlib.sha256("|".join(
                    sorted(str(value) for value in items.values())).encode("utf-8")
            ).hexdigest()[:8], 16) % 4 == 0:
                # Sometimes everything is needed now: nothing is archived, so the
                # working set stays over the trigger and compression runs.  The
                # decision depends only on visible item text (never on ids or a
                # per-process counter), so control and restored runs agree.
                content = json.dumps({"L0": keys, "L1": {}, "L2": []})
            else:
                keep_l0 = keys[-2:]
                keep_l1 = keys[-4:-2] if len(keys) > 2 else []
                rest = [key for key in keys if key not in keep_l0 and key not in keep_l1]
                summaries = {}
                for key in keep_l1:
                    body = str(items[key])
                    summary = "s:" + body[:max(1, min(40, len(body) // 3))]
                    if estimate_tokens(summary) < estimate_tokens(body):
                        summaries[key] = summary
                    else:
                        rest.append(key)
                content = json.dumps({"L0": keep_l0, "L1": summaries, "L2": rest})
            reply = {"content": content, "tool_calls": [], "finish_reason": "stop",
                     "prompt_tokens": max(1, len(json.dumps(messages)) // 4),
                     "completion_tokens": max(1, len(content) // 4)}
            self.review_tokens += reply["prompt_tokens"] + reply["completion_tokens"]
            if budget:
                budget.settle(reservation, {"prompt_tokens": reply["prompt_tokens"],
                                            "completion_tokens": reply["completion_tokens"]})
            return reply
        index = len(self.main_requests) + 1
        raw_size = len(json.dumps(messages).encode("utf-8"))
        self.request_bytes.append(raw_size)
        self.request_digests.append(base._normalized_request_digest(messages))
        if not self.main_requests:
            self.first_request_messages = json.loads(json.dumps(messages))
            self.first_request_tools = json.loads(json.dumps(tools or []))
        self.main_requests.append({"size": raw_size, "turns": len(messages)})
        if self.sleep_at and index == self.sleep_at and self.ready_path is not None:
            info = dict(self.ready_info)
            info["main_requests"] = len(self.main_requests)
            info["review_calls"] = self.review_calls
            info["review_tokens"] = self.review_tokens
            info["main_prompt_tokens"] = self.main_prompt_tokens
            info["main_completion_tokens"] = self.main_completion_tokens
            info["request_bytes_total"] = sum(self.request_bytes)
            base.write_json_atomic(self.ready_path, info)
            time.sleep(60)
        reply = round_reply(messages)
        self.main_prompt_tokens += int(reply.get("prompt_tokens") or 0)
        self.main_completion_tokens += int(reply.get("completion_tokens") or 0)
        if budget:
            budget.settle(reservation, {"prompt_tokens": reply.get("prompt_tokens", 0),
                                        "completion_tokens": reply.get("completion_tokens", 0)})
        return reply


def _summary_metrics(report: dict, chat: LongScriptChat, app, task_id: str) -> dict:
    context_metrics = report.get("context_metrics") or []
    compressed = sum(1 for item in context_metrics if item.get("compressed"))
    review_applied = sum(1 for item in context_metrics
                         if item.get("review_status") == "applied")
    # The executor also records the rejected assembly on ContextBudgetError.
    # Preserve its size separately: it never reaches LongScriptChat.complete.
    assembled = [item for item in context_metrics if not item.get("blocked")]
    peak_request = max((int(item.get("final_request_tokens") or 0) for item in assembled), default=0)
    peak_blocked = max((int(item.get("final_request_tokens") or 0) for item in context_metrics
                        if item.get("blocked")), default=0)
    max_estimated = max((int(item.get("estimated_input_tokens") or 0) for item in context_metrics),
                        default=0)
    assembly_ms = sum(float(item.get("elapsed_ms") or 0) for item in context_metrics)
    degradation: dict[str, int] = {}
    for item in context_metrics:
        for action in item.get("degradation_actions") or []:
            key = str(action).split(":")[0]
            degradation[key] = degradation.get(key, 0) + 1
    shadow = report.get("context_shadow_compare") or {}
    restore = report.get("context_restore") or {}
    entries = artifacts = (0, 0)
    if app.context_store is not None:
        with app.context_store.tx(write=False) as db:
            entries = db.execute(
                "SELECT count(*), coalesce(sum(length(payload_json)),0) FROM ctx_session_entries "
                "WHERE task_id=?", (task_id,)).fetchone()
            artifacts = db.execute(
                "SELECT count(*), coalesce(sum(length(content)),0) FROM ctx_artifacts "
                "WHERE task_id=?", (task_id,)).fetchone()
    context_state = (report.get("context") or {}).get("state") or {}
    return {
        "status": report.get("status"),
        "execute_error": report.get("execute_error", ""),
        "main_requests": len(chat.main_requests),
        "review_calls": chat.review_calls,
        "compress_calls": chat.compress_calls,
        "review_tokens": chat.review_tokens,
        "main_prompt_tokens": chat.main_prompt_tokens,
        "main_completion_tokens": chat.main_completion_tokens,
        "request_bytes_total": sum(chat.request_bytes),
        "request_bytes_peak": max(chat.request_bytes or [0]),
        # Cost scope: request_bytes counts ONLY len(json.dumps(messages).encode())
        # for main requests.  It excludes tool schemas, review/compaction payloads
        # (those never enter request_bytes), and output token reservation.  The
        # review exchange is counted separately as review_tokens; the reservation
        # is a budget concept, not message bytes.  Do not sum these into one number.
        "cost_scope": {
            "request_bytes": "main request messages only: len(json.dumps(messages).encode('utf-8'))",
            "excluded_from_request_bytes": [
                "tool schemas", "review/compaction request+response payloads",
                "output token reservation", "persisted session/artifact bytes",
            ],
            "review_tokens": "scripted review request+completion tokens, reported separately",
            "budget_tokens": "configured hard limit / reservation, not message bytes",
            "estimate": "project character estimator, not vendor tokenizer",
        },
        "compressed_turns": compressed,
        "review_applied_turns": review_applied,
        "assembled_requests": len(assembled),
        "peak_blocked_tokens": peak_blocked,
        "peak_final_request_tokens": peak_request,
        "peak_estimated_input_tokens": max_estimated,
        "assembly_ms_total": round(assembly_ms, 2),
        "degradation_actions": degradation,
        "shadow": {key: shadow.get(key) for key in (
            "main_requests", "compared", "matched", "diff", "uncomparable", "errors",
            "skipped_no_checkpoint", "uncomparable_reasons")},
        "restore": {key: restore.get(key) for key in (
            "enabled", "status", "reason", "restore_allowed", "checkpoint_seq",
            "entries_read", "history_count", "base_messages", "history_messages",
            "history_reset")},
        "budget": report.get("budget"),
        "tool_calls": report.get("tool_calls"),
        "steps": report.get("steps"),
        "instruction_cursor": context_state.get("instruction_version"),
        "session_entries": int(entries[0]),
        "session_payload_bytes": int(entries[1]),
        "artifacts": int(artifacts[0]),
        "artifact_bytes": int(artifacts[1]),
        "request_digests": chat.request_digests,
        "first_request_digest": chat.request_digests[0] if chat.request_digests else "",
    }


def _report(app, sandbox, task_id: str, chat: LongScriptChat, error: str = "") -> dict:
    details = app.store.task(task_id)
    task = details["task"]
    result = json.loads(task.get("result") or "{}") if task.get("result") else {}
    report = {}
    if result.get("artifact") and Path(result["artifact"]).exists():
        report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
    worktree_app = ""
    worktree = result.get("worktree") or ""
    if worktree:
        candidate = Path(worktree) / "app.py"
        if candidate.exists():
            worktree_app = candidate.read_text(encoding="utf-8")
    session_rows = []
    if app.context_store is not None:
        with app.context_store.tx(write=False) as db:
            session_rows = db.execute(
                "SELECT kind, payload_json FROM ctx_session_entries WHERE task_id=? ORDER BY seq",
                (task_id,)).fetchall()
    retrieval_calls = retrieval_ok = pin_calls = pin_ok = 0
    for row in session_rows:
        if row["kind"] != "tool_result":
            continue
        payload = json.loads(row["payload_json"])
        content = str(payload.get("message_content") or "")
        if '"tool":"memory_load"' in content:
            retrieval_calls += 1
            if content.startswith('{"ok":true') and '\\"level\\":\\"L2\\"' in content:
                retrieval_ok += 1
        if '"tool":"memory_pin"' in content:
            pin_calls += 1
            if content.startswith('{"ok":true'):
                pin_ok += 1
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
    payload = _summary_metrics(report, chat, app, task_id)
    payload.update({
        "task_id": task_id,
        "task_status": task.get("status"),
        "task_error": task.get("error") or "",
        "execute_error": error,
        "worktree_app": worktree_app,
        "worktree_app_sha256": __import__("hashlib").sha256(
            worktree_app.encode("utf-8")).hexdigest() if worktree_app else "",
        "retrieval_calls": retrieval_calls,
        "retrieval_ok": retrieval_ok,
        "pin_calls": pin_calls,
        "pin_ok": pin_ok,
        "outbox_statuses": outbox,
        "delivery_count": len(outbox),
        "uploads_new_content": sum(
            1 for entry in uploads
            if isinstance((entry.get("files") or {}).get("app.py"), dict)
            and (entry.get("files") or {})["app.py"].get("sha256") == base.NEW_CONTENT_SHA),
        "uploads_notes": sum(
            1 for entry in uploads
            if isinstance((entry.get("files") or {}).get("notes.txt"), dict)),
        "request_digests": chat.request_digests,
        "first_request_digest": chat.request_digests[0] if chat.request_digests else "",
        "first_request_tools": [t.get("function", {}).get("name")
                                for t in chat.first_request_tools],
    })
    (sandbox.base.parent / "requests_meta.json").write_text(
        json.dumps({"request_bytes": chat.request_bytes,
                    "first_request": chat.first_request_messages,
                    "first_request_tools": chat.first_request_tools},
                   ensure_ascii=False), encoding="utf-8")
    return payload


class _FixedUuid:
    def __init__(self, value: int):
        self.hex = f"{value:032x}"

    def __str__(self) -> str:
        return self.hex


def _create_task(app):
    # Deterministic task id: control and interrupted runs must describe the same
    # task instance so model-visible task-scoped information ids are comparable.
    counter = itertools.count(1)

    def deterministic_uuid4():
        return _FixedUuid(next(counter))

    with patch("uuid.uuid4", side_effect=deterministic_uuid4):
        with patch("super_agent.application.requirements.analyze", return_value=dm._draft()):
            request = base._event("Update app.py so run() returns v2 and verify it", "p2-long")
            proposal = app.engine.receive(request)
            approval = proposal["clarification_prompt"].split("「")[-1].split("」")[0]
            created = app.engine.receive(dict(request, external_id="approve", text=approval))
    assert created["decision"] == "accepted", created
    return str(created["task_id"])


def _open_for_args(root: Path, args) -> tuple:
    return open_app(
        root, restore=bool(getattr(args, "restore", 0)),
        management=bool(getattr(args, "management", 1)),
        log=bool(getattr(args, "log", 1)),
        shadow=bool(getattr(args, "shadow", 1)),
        target=int(getattr(args, "target", TARGET_TOKENS)),
        preview=int(getattr(args, "preview", PREVIEW_CHARS)),
        line_ending=str(getattr(args, "line_ending", "crlf")),
    )


def mode_control(root: Path, args):
    app, sandbox, config = _open_for_args(root, args)
    try:
        task_id = _create_task(app)
        claimed = app.engine.claim("w-long-ctrl")
        chat = LongScriptChat(bad_review=bool(getattr(args, "bad_review", 0)))
        app.workers.executor.chat_client = chat
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            app.workers.execute(claimed)
        payload = _report(app, sandbox, task_id, chat)
        payload["mode"] = "control"
        (root / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    finally:
        app.close()


def mode_crash(root: Path, args):
    app, sandbox, config = _open_for_args(root, args)
    try:
        task_id = _create_task(app)
        claimed = app.engine.claim("w-long-crash")
        ready = root / "ready.json"
        info = {"task_id": task_id, "breakpoint": args.breakpoint}
        holder: dict = {}
        original_progress = JITContextManager.save_progress_checkpoint

        def hooked_progress(self):
            result = original_progress(self)
            if args.breakpoint == "long_round_35":
                count = int(getattr(self, "_p2_ckpt_count", 0)) + 1
                self._p2_ckpt_count = count
                if count == CRASH_AFTER_ROUND and result.get("ok") and not ready.exists():
                    chat = holder.get("chat")
                    if chat is not None:
                        info["main_requests"] = len(chat.main_requests)
                        info["review_calls"] = chat.review_calls
                        info["review_tokens"] = chat.review_tokens
                        info["main_prompt_tokens"] = chat.main_prompt_tokens
                        info["main_completion_tokens"] = chat.main_completion_tokens
                        info["request_bytes_total"] = sum(chat.request_bytes)
                    base.write_json_atomic(ready, info)
                    time.sleep(60)
            return result

        JITContextManager.save_progress_checkpoint = hooked_progress
        try:
            chat = LongScriptChat(holder=holder)
            holder["chat"] = chat
            app.workers.executor.chat_client = chat
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                       return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
                app.workers.execute(claimed)
        finally:
            JITContextManager.save_progress_checkpoint = original_progress
    finally:
        app.close()


def mode_restart(root: Path, args):
    restore = bool(args.restore)
    app, sandbox, config = _open_for_args(root, args)
    try:
        with app.store.tx(write=False) as db:
            task_id = str(db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"])
        with app.context_store.tx() as db:
            db.execute("UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' "
                       "WHERE task_id=?", (task_id,))
            db.execute("UPDATE ctx_checkpoints SET lease_until='2000-01-01T00:00:00.000+00:00' "
                       "WHERE task_id=?", (task_id,))
        app.engine.recover()
        claimed = app.engine.claim("w-long-restart")
        if claimed is None:
            raise RuntimeError("task was not claimable after restart")
        chat = LongScriptChat()
        app.workers.executor.chat_client = chat
        error = ""
        try:
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                       return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
                app.workers.execute(claimed)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        payload = _report(app, sandbox, task_id, chat, error)
        payload.update({"mode": "restart", "breakpoint": args.breakpoint,
                        "restore_enabled": restore})
        (root / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    finally:
        app.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--breakpoint", default="long_round_35")
    parser.add_argument("--restore", type=int, default=0)
    parser.add_argument("--management", type=int, default=1)
    parser.add_argument("--log", type=int, default=1)
    parser.add_argument("--shadow", type=int, default=1)
    parser.add_argument("--target", type=int, default=TARGET_TOKENS)
    parser.add_argument("--preview", type=int, default=PREVIEW_CHARS)
    parser.add_argument("--bad-review", type=int, default=0)
    parser.add_argument("--line-ending", choices=("crlf", "lf"), default="crlf")
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    globals()[f"mode_{args.mode}"](args.root, args)


if __name__ == "__main__":
    main()
