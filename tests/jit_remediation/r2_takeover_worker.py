"""Real worker process for T11/T12 crash takeover and storage acceptance.

Modes:
  a     create + claim + execute a 3-step task; inject a real process crash at
        the requested point (os._exit) and dump durable evidence first.
  b     new process, different local state dir, same isolated PostgreSQL main
        store and shared snapshot dir / budget ledger: recover + claim the
        crashed task and continue through production code.
  full  run the complete 3-step task (SQLite or PostgreSQL) for T12.

Only the model transport, sandbox client and process boundary are harness
controlled; task progress, leases, intents, snapshots, checks and final gate
all run in production code.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for entry in (str(ROOT), str(HERE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from common import ScriptedClient, config_for, event, reply_text, reply_tool  # noqa: E402
from round2_common import DispatchCounter, _write_fixture_repo  # noqa: E402
from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.runtime.context.checkpoint import CheckpointManager  # noqa: E402
from super_agent.runtime.context.config import settings_from_config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from tests.test_direct_model_executor import LocalSandboxClient  # noqa: E402

CTX_TABLES = (
    "ctx_task_states", "ctx_instructions", "ctx_info", "ctx_dependencies",
    "ctx_workset", "ctx_checkpoints", "ctx_events", "ctx_intents", "ctx_candidates",
)


def revision_from(messages) -> int:
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def working_states(requests) -> list[dict]:
    seen = []
    for request in requests:
        for message in request.get("messages") or []:
            content = str(message.get("content") or "")
            if message.get("role") == "system" and content.startswith("WORKING STATE"):
                try:
                    state = json.loads(content.split("\n", 1)[1])
                except Exception:
                    continue
                seen.append({
                    "turn": request.get("turn"),
                    "revision": state.get("revision"),
                    "instruction_version": state.get("instruction_version"),
                    "current_step": (state.get("current_step") or {}).get("id"),
                    "constraints": list(state.get("constraints") or []),
                    "readonly": bool(state.get("readonly")),
                    "finished": bool(state.get("finished")),
                })
    return seen


def table_counts(store) -> dict[str, int]:
    counts: dict[str, int] = {}
    if store is None:
        return counts
    for table in CTX_TABLES:
        try:
            with store.tx(write=False) as db:
                row = db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            counts[table] = int(row["n"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])
        except Exception:
            counts[table] = -1
    return counts


def read_ledger(path: Path, task_id: str) -> dict:
    if not path.is_file():
        return {"exists": False}
    out: dict = {"exists": True, "path": str(path), "rows": [], "task": {}}
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            for row in db.execute(
                "SELECT task, day, SUM(tokens) AS tokens, SUM(nano_usd) AS nano_usd, "
                "SUM(pending) AS pending, COUNT(*) AS n FROM charges GROUP BY task, day ORDER BY task, day"
            ):
                out["rows"].append({k: row[k] for k in row.keys()})
            row = db.execute(
                "SELECT COALESCE(SUM(tokens),0) AS tokens, COALESCE(SUM(nano_usd),0) AS nano_usd, "
                "COALESCE(SUM(pending),0) AS pending, COUNT(*) AS n FROM charges WHERE task=?",
                (task_id,),
            ).fetchone()
            out["task"] = {k: row[k] for k in row.keys()} if row else {}
        finally:
            db.close()
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def worktree_info(path: Path | None) -> dict:
    if path is None or not Path(path).is_dir():
        return {"exists": False}
    root = Path(path)
    files = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file() or ".git" in item.parts:
            continue
        files[item.relative_to(root).as_posix()] = hashlib.sha256(item.read_bytes()).hexdigest()
    info = {"exists": True, "worktree": str(root), "files": files, "file_count": len(files)}
    app_py = root / "app.py"
    if app_py.is_file():
        info["app_py"] = app_py.read_text(encoding="utf-8", errors="replace")
    note = root / "note.txt"
    if note.is_file():
        info["note_txt"] = note.read_text(encoding="utf-8", errors="replace")
    return info


def store_evidence(app, task_id: str, *, shared: Path, worktree: Path | None = None) -> dict:
    store = app.context_store
    state = store.get_state(task_id) if store is not None else None
    checkpoint = store.get_checkpoint(task_id) if store is not None else None
    lease = store.lease_state(task_id) if store is not None else {}
    intents = store.intents(task_id) if store is not None else []
    instructions = store.instructions(task_id) if store is not None else []
    events = store.events(task_id) if store is not None else []
    details = app.store.task(task_id)
    try:
        with app.store.tx(write=False) as db:
            assignments = [dict(row) for row in db.execute(
                "SELECT id,status,attempt_no,worker_id FROM assignments WHERE ticket_id=? ORDER BY created_at",
                (task_id,),
            ).fetchall()]
            task_row = dict(db.execute(
                "SELECT id,status,attempt,error,workspace FROM tasks WHERE id=?", (task_id,),
            ).fetchone() or {})
    except Exception as exc:
        assignments, task_row = [], {"error": f"{type(exc).__name__}: {exc}"}
    if worktree is None:
        try:
            candidates = sorted((app.state_dir / "workspaces" / task_id).glob("attempt-*/repo"))
            worktree = candidates[-1] if candidates else None
        except Exception:
            worktree = None
    return {
        "task_id": task_id,
        "task_row": task_row,
        "task_status": details["task"]["status"],
        "assignments": assignments,
        "state": state.to_dict() if state is not None else None,
        "checkpoint": checkpoint.to_dict() if checkpoint is not None else None,
        "lease": lease,
        "intents": intents,
        "instructions": [{k: row.get(k) for k in
                          ("task_id", "seq", "event_id", "text", "author", "applied", "supersedes")}
                         for row in instructions],
        "instruction_cursor": max([int(row.get("seq") or 0) for row in instructions] or [0]),
        "events_count": len(events),
        "table_counts": table_counts(store),
        "worktree": worktree_info(worktree),
        "budget": read_ledger(shared / "worker-budget.sqlite", task_id),
        "snapshots": sorted(p.name for p in (shared / "snapshots").glob("*.json")),
        "context_backend": getattr(store, "backend", "") if store is not None else "",
        "context_store_class": type(getattr(store, "store", None)).__name__ if store is not None else "",
        "main_store_backend": getattr(app.store, "backend", ""),
    }


def local_context_dbs(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("jit-context.sqlite"))


class BudgetedScriptedClient(ScriptedClient):
    """Charges the shared SQLite budget ledger exactly like the production client."""

    max_tokens = 2048

    def __init__(self, turns, *, on_request=None):
        super().__init__(turns)
        self.on_request = on_request
        self.phase_counts: list[dict] = []

    def complete(self, messages, tools=None, *, budget=None, **kwargs):
        payload = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens}
        if tools:
            payload["tools"] = tools
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.on_request is not None:
            try:
                self.on_request(len(self.requests), messages)
            except Exception:
                pass
        reservation = budget.reserve(len(body), self.max_tokens) if budget else None
        reply = super().complete(messages, tools, **kwargs)
        if budget:
            budget.settle(reservation, {
                "prompt_tokens": reply.get("prompt_tokens"),
                "completion_tokens": reply.get("completion_tokens"),
            })
        return reply


def step_turns(step_id: str, value: int):
    return [
        lambda m, i, v=value: reply_tool(
            ("write_file", {"path": "app.py", "content": f"VALUE = {v}\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i, sid=step_id: reply_tool(("step_complete", {
            "step": sid, "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i),
    ]


def a_turns(crash_point: str):
    turns = [
        lambda m, i: reply_tool(("update_task_state", {
            "expected_revision": revision_from(m),
            "delta": {"new_steps": [{"id": "S2", "objective": "step 2"},
                                    {"id": "S3", "objective": "step 3"}]},
        }), turn=i),
    ]
    turns += step_turns("S1", 2)
    turns += step_turns("S2", 3)
    if crash_point == "after_run_command":
        turns.append(lambda m, i: reply_tool(("run_command", {
            "argv": ["python3", "-c", "open('cmd.txt','w').write('SIDE_EFFECT')"],
        }), turn=i))
    else:
        turns += step_turns("S3", 4)
    turns.append(lambda m, i: reply_text("A completed all steps", turn=i))
    return turns


def b_turns(profile: str):
    if profile == "complete_s3":
        return step_turns("S3", 4) + [lambda m, i: reply_text("B resumed and completed S3", turn=i)]
    if profile == "redo_pending":
        # The restored state still has an uncommitted completion request: the first
        # write is skipped by the completion freeze, verification then blocks with
        # CHECK_MISSING and clears it, after which B re-applies and re-verifies S3.
        return [
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "VALUE = 4\n"}), turn=i),
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "VALUE = 4\n"}), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i: reply_tool(("step_complete", {
                "step": "S3", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
            }), turn=i),
            lambda m, i: reply_text("B re-verified and completed the pending S3 step", turn=i),
        ]
    if profile == "complete_from_s1":
        return (step_turns("S1", 2) + step_turns("S2", 3) + step_turns("S3", 4)
                + [lambda m, i: reply_text("B resumed from S1 and completed all steps", turn=i)])
    if profile == "resume_final":
        return [lambda m, i: reply_text("B resumed after committed checkpoint and delivered", turn=i)]
    if profile == "instruction":
        return [
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "VALUE = 33\n"}), turn=i),
            lambda m, i: reply_tool(("write_file", {"path": "note.txt", "content": "DONE\n"}), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i, : reply_tool(("step_complete", {
                "step": "S3", "revision": revision_from(m),
                "artifact_refs": ["app.py", "note.txt"], "pending_checks": ["python_compile"],
            }), turn=i),
            lambda m, i: reply_text("B applied the new requirement and completed S3", turn=i),
        ]
    if profile == "blocked":
        return [lambda m, i: reply_text("B must not be called when resume is blocked", turn=i)]
    if profile == "full3":
        return step_turns("S1", 2) + step_turns("S2", 3) + step_turns("S3", 4) + [
            lambda m, i: reply_text("full task completed", turn=i)]
    raise ValueError(f"unknown turns profile: {profile}")


def build_config(repo: Path, shared: Path, lease_seconds: float):
    cfg = config_for(repo, enabled=True, max_steps=30, timeout=120)
    return dataclasses.replace(
        cfg,
        artifact_store_dir=str(shared / "snapshots"),
        executor_task_tokens=200000,
        executor_daily_usd=1.0,
        executor_input_usd_per_million=0.14,
        executor_output_usd_per_million=0.28,
        context_lease_seconds=float(lease_seconds),
    )


def make_app(root: Path, shared: Path, dsn: str, lease_seconds: float):
    repo = root / "repo"
    _write_fixture_repo(repo, {"app.py": "VALUE = 1\n"})
    cfg = build_config(repo, shared, lease_seconds)
    app = Application(root / "state", cfg, database_url=dsn or None)
    sandbox = LocalSandboxClient()
    old = app.workers.executor.client
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    app.workers.executor.set_budget_path(shared / "worker-budget.sqlite")
    return app, sandbox, cfg, repo


def install_crash_hooks(crash_point: str, crash_step: str, tag: str, crash_cb) -> None:
    original_begin = JITContextManager.begin_side_effect
    original_confirm = JITContextManager.confirm_side_effect
    original_finalize = JITContextManager.finalize_step
    original_save = CheckpointManager.save
    original_ingest = JITContextManager.ingest_event
    step_index = int(str(crash_step).lstrip("S") or "0")

    def hooked_begin(self, **kwargs):
        intent = original_begin(self, **kwargs)
        step_id = str(kwargs.get("step_id") or "")
        tool = str(kwargs.get("tool") or "")
        if crash_point == "before_side_effect" and step_id == crash_step and tool == "write_file":
            crash_cb({"point": crash_point, "step": step_id, "tool": tool, "intent": intent})
        return intent

    def hooked_confirm(self, intent_key, result):
        if (crash_point == "after_side_effect"
                and f"|{crash_step}|write_file|" in str(intent_key)
                and (result or {}).get("applied")):
            crash_cb({"point": crash_point, "intent_key": intent_key, "result": result})
        if crash_point == "after_run_command" and f"|{crash_step}|run_command|" in str(intent_key):
            crash_cb({"point": crash_point, "intent_key": intent_key, "result": result})
        return original_confirm(self, intent_key, result)

    def hooked_finalize(self, **kwargs):
        request = dict(self.state.pending_completion or {})
        if (crash_point == "after_step_complete"
                and str(request.get("step_id") or "") == crash_step):
            crash_cb({"point": crash_point, "pending": request})
        return original_finalize(self, **kwargs)

    def hooked_save(self, state, **kwargs):
        if (crash_point == "during_checkpoint"
                and len(getattr(state, "completed_steps", None) or []) >= step_index):
            crash_cb({"point": crash_point, "step_index": step_index,
                      "snapshot_ref": kwargs.get("snapshot_ref"),
                      "completed_steps": [s.get("step_id") for s in state.completed_steps]})
        return original_save(self, state, **kwargs)

    def hooked_ingest(self, item, *, source="inbox"):
        result = original_ingest(self, item, source=source)
        raw_id = str(item.get("id") or item.get("event_id") or "") if isinstance(item, dict) else ""
        if crash_point == "instruction_unconfirmed" and raw_id == f"t11-instr-{tag}":
            crash_cb({"point": crash_point, "raw_id": raw_id,
                      "event_id": result.get("event_id"),
                      "row": result.get("row"), "duplicate": result.get("duplicate")})
        return result

    JITContextManager.begin_side_effect = hooked_begin
    JITContextManager.confirm_side_effect = hooked_confirm
    JITContextManager.finalize_step = hooked_finalize
    CheckpointManager.save = hooked_save
    JITContextManager.ingest_event = hooked_ingest


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def run_a(args) -> int:
    root = Path(args.root)
    shared = Path(args.shared)
    if root.exists():
        shutil.rmtree(root)
    shared.mkdir(parents=True, exist_ok=True)
    app, sandbox, cfg, repo = make_app(root, shared, args.dsn, args.lease_seconds)
    ctx = {"app": app, "task_id": "", "shared": shared, "evidence_path": Path(args.evidence)}

    def crash_cb(extra: dict):
        evidence = store_evidence(ctx["app"], ctx["task_id"], shared=ctx["shared"])
        evidence["crash"] = extra
        evidence["pid"] = os.getpid()
        evidence["at"] = time.time()
        write_json(ctx["evidence_path"], evidence)
        os._exit(137)

    client = BudgetedScriptedClient(
        a_turns(args.crash_point),
        on_request=lambda index, messages: client.phase_counts.append({
            "turn": index + 1,
            "counts": table_counts(app.context_store),
            "instruction_version": (app.context_store.get_state(ctx["task_id"]).instruction_version
                                    if ctx["task_id"] and app.context_store.get_state(ctx["task_id"]) else None),
        }),
    )
    app.workers.executor.chat_client = client
    install_crash_hooks(args.crash_point, args.crash_step, args.tag, crash_cb)
    if args.crash_point == "instruction_unconfirmed":
        original_execute = app.workers.executor.execute

        def wrapped_execute(task, workspace, **kwargs):
            poll = kwargs.get("poll_inbox")
            served = {"done": False}

            def wrapped_poll():
                items = list(poll() or []) if poll is not None else []
                if not served["done"]:
                    try:
                        state = app.context_store.get_state(task["id"])
                    except Exception:
                        state = None
                    if state is not None and len(state.completed_steps or []) >= 2:
                        served["done"] = True
                        items.append({
                            "id": f"t11-instr-{args.tag}",
                            "text": "New requirement: change app.py to VALUE = 33 and add note.txt containing DONE",
                            "author": "user",
                        })
                return items

            kwargs["poll_inbox"] = wrapped_poll
            return original_execute(task, workspace, **kwargs)

        app.workers.executor.execute = wrapped_execute
    result = {"mode": "a", "tag": args.tag, "crash_point": args.crash_point,
              "crash_step": args.crash_step, "pid": os.getpid()}
    try:
        created = app.engine.receive(event(
            "Update app.py across three verified steps while keeping the public API",
            f"t11-{args.tag}-{int(time.time() * 1000)}",
        ))
        task_id = created["task_id"]
        ctx["task_id"] = task_id
        claimed = app.engine.claim(worker_id=f"takeover-a-{args.tag}")
        if claimed is None or claimed.get("id") != task_id:
            raise RuntimeError("A claim returned no task")
        result.update({
            "task_id": task_id,
            "assignment_id": claimed.get("assignment_id"),
            "worker_id": claimed.get("worker_id"),
            "attempt": claimed.get("attempt"),
            "context_backend": getattr(app.context_store, "backend", ""),
            "context_store_class": type(getattr(app.context_store, "store", None)).__name__,
            "main_store_backend": getattr(app.store, "backend", ""),
        })
        write_json(Path(args.out), result)
        with DispatchCounter() as counter:
            try:
                app.workers.execute(claimed)
            except SystemExit:
                raise
            except Exception as exc:  # unexpected: record and exit non-zero
                result["error"] = f"{type(exc).__name__}: {exc}"
                result["dispatch_counts"] = dict(counter.counts)
                write_json(Path(args.out), result)
                return 2
        result["completed_without_crash"] = True
        result["dispatch_counts"] = dict(counter.counts)
        result["dispatch_calls"] = list(counter.calls)
        result["requests"] = len(client.requests)
        result["commands_run"] = len(sandbox.commands_run)
        result["local_context_dbs"] = local_context_dbs(root / "state")
        result["evidence"] = store_evidence(app, task_id, shared=shared)
        write_json(Path(args.out), result)
        return 0
    finally:
        try:
            app.close()
        except Exception:
            pass
        try:
            sandbox.close()
        except Exception:
            pass


def run_b(args) -> int:
    root = Path(args.root)
    shared = Path(args.shared)
    if root.exists():
        shutil.rmtree(root)
    app, sandbox, cfg, repo = make_app(root, shared, args.dsn, args.lease_seconds)
    client = BudgetedScriptedClient(
        b_turns(args.turns_profile),
        on_request=lambda index, messages: client.phase_counts.append({
            "turn": index + 1,
            "counts": table_counts(app.context_store),
        }),
    )
    app.workers.executor.chat_client = client
    if args.turns_profile == "instruction":
        original_execute = app.workers.executor.execute

        def wrapped_execute(task, workspace, **kwargs):
            poll = kwargs.get("poll_inbox")
            served = {"done": False}

            def wrapped_poll():
                items = list(poll() or []) if poll is not None else []
                if not served["done"]:
                    served["done"] = True
                    items.append({
                        "id": f"t11-instr-{args.tag}",
                        "text": "New requirement: change app.py to VALUE = 33 and add note.txt containing DONE",
                        "author": "user",
                    })
                return items

            kwargs["poll_inbox"] = wrapped_poll
            return original_execute(task, workspace, **kwargs)

        app.workers.executor.execute = wrapped_execute
    result: dict = {
        "mode": "b", "tag": args.tag, "turns_profile": args.turns_profile,
        "pid": os.getpid(), "task_id": args.task_id, "old_owner": args.old_owner,
    }
    error = ""
    try:
        app.engine.recover()
        claimed = app.engine.claim(worker_id=f"takeover-b-{args.tag}")
        if claimed is None:
            raise RuntimeError("B claim returned no task")
        result.update({
            "claimed_task_id": claimed.get("id"),
            "assignment_id": claimed.get("assignment_id"),
            "worker_id": claimed.get("worker_id"),
            "attempt": claimed.get("attempt"),
            "context_backend": getattr(app.context_store, "backend", ""),
            "context_store_class": type(getattr(app.context_store, "store", None)).__name__,
            "main_store_backend": getattr(app.store, "backend", ""),
        })
        with DispatchCounter() as counter:
            try:
                app.workers.execute(claimed)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                try:
                    app.engine.finish(claimed["id"], "failed", error=error[:1000],
                                      assignment_id=claimed.get("assignment_id"))
                except Exception:
                    pass
            result["dispatch_counts"] = dict(counter.counts)
            result["dispatch_calls"] = list(counter.calls)
        result["error"] = error
        result["requests"] = len(client.requests)
        result["commands_run"] = len(sandbox.commands_run)
        result["commands"] = list(sandbox.commands_run)
        result["phase_counts"] = client.phase_counts
        result["working_states"] = working_states(client.requests)
        result["requirement_in_requests"] = any(
            "VALUE = 33" in json.dumps(request.get("messages") or [], ensure_ascii=False)
            for request in client.requests
        )
        result["local_context_dbs"] = local_context_dbs(root / "state")
        details = app.store.task(claimed["id"])
        result["task_status"] = details["task"]["status"]
        task_result = json.loads(details["task"]["result"] or "{}")
        report_path = Path(task_result.get("artifact") or "")
        report = {}
        if report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception:
                report = {}
        result["report"] = {
            "final_gate": report.get("final_gate"),
            "verification": report.get("verification"),
            "stop_reason": report.get("stop_reason"),
            "steps": report.get("steps"),
            "worktree": report.get("worktree"),
            "budget": report.get("budget"),
            "step_transitions": [
                {"step": (t.get("request") or {}).get("step_id"),
                 "ok": bool((t.get("finalized") or {}).get("ok")),
                 "status": (t.get("finalized") or {}).get("status"),
                 "reason_code": (t.get("finalized") or {}).get("reason_code") or ""}
                for t in (report.get("context_step_transitions") or [])
            ],
        }
        wt = report.get("worktree")
        if not wt:
            try:
                candidates = sorted((app.state_dir / "workspaces" / claimed["id"]).glob("attempt-*/repo"))
                wt = str(candidates[-1]) if candidates else None
            except Exception:
                wt = None
        result["worktree"] = worktree_info(Path(wt) if wt else None)
        if args.old_owner:
            settings = settings_from_config(cfg)
            old_mgr = JITContextManager(
                app.context_store, settings, task_id=claimed["id"], owner=args.old_owner,
                project="example/demo", lease_seconds=args.lease_seconds,
            )
            def _attempt(fn):
                try:
                    return fn()
                except Exception as exc:
                    return {"error": f"{type(exc).__name__}: {exc}"}

            result["old_holder_attempt"] = {
                "update_state": _attempt(lambda: old_mgr.update_state({"open_issues": ["old-holder-write"]})),
                "save_checkpoint": _attempt(lambda: old_mgr.save_checkpoint(
                    snapshot_sha256="0" * 64, snapshot_ref="worktree:old-holder", pending=[])),
                "mutate": _attempt(lambda: old_mgr.mutate(lambda current: setattr(current, "open_issues", ["old-holder"]))),
            }
        result["evidence"] = store_evidence(
            app, claimed["id"], shared=shared,
            worktree=Path(wt) if wt else None,
        )
        write_json(Path(args.out), result)
        return 0
    except Exception as exc:
        error = error or f"{type(exc).__name__}: {exc}"
        result["error"] = error
        result["requests"] = len(client.requests)
        result["commands_run"] = len(sandbox.commands_run)
        result["local_context_dbs"] = local_context_dbs(root / "state")
        try:
            result["evidence"] = store_evidence(app, args.task_id, shared=shared)
        except Exception as inner:
            result["evidence_error"] = f"{type(inner).__name__}: {inner}"
        write_json(Path(args.out), result)
        return 1
    finally:
        try:
            app.close()
        except Exception:
            pass
        try:
            sandbox.close()
        except Exception:
            pass


def run_full(args) -> int:
    root = Path(args.root)
    shared = Path(args.shared)
    if root.exists():
        shutil.rmtree(root)
    shared.mkdir(parents=True, exist_ok=True)
    app, sandbox, cfg, repo = make_app(root, shared, args.dsn, args.lease_seconds)
    result: dict = {"mode": "full", "tag": args.tag, "pid": os.getpid()}
    client = BudgetedScriptedClient(
        b_turns("full3"),
        on_request=lambda index, messages: client.phase_counts.append({
            "turn": index + 1,
            "counts": table_counts(app.context_store),
        }),
    )
    app.workers.executor.chat_client = client
    try:
        created = app.engine.receive(event(
            "Update app.py across three verified steps while keeping the public API",
            f"t12-{args.tag}-{int(time.time() * 1000)}",
        ))
        task_id = created["task_id"]
        result["task_id"] = task_id
        claimed = app.engine.claim(worker_id=f"full-{args.tag}")
        if claimed is None or claimed.get("id") != task_id:
            raise RuntimeError("full claim returned no task")
        result.update({
            "assignment_id": claimed.get("assignment_id"),
            "worker_id": claimed.get("worker_id"),
            "attempt": claimed.get("attempt"),
            "context_backend": getattr(app.context_store, "backend", ""),
            "context_store_class": type(getattr(app.context_store, "store", None)).__name__,
            "main_store_backend": getattr(app.store, "backend", ""),
            "counts_before_execute": table_counts(app.context_store),
        })
        with DispatchCounter() as counter:
            app.workers.execute(claimed)
        result["dispatch_counts"] = dict(counter.counts)
        result["requests"] = len(client.requests)
        result["phase_counts"] = client.phase_counts
        result["working_states"] = working_states(client.requests)
        result["local_context_dbs"] = local_context_dbs(root / "state")
        details = app.store.task(task_id)
        result["task_status"] = details["task"]["status"]
        task_result = json.loads(details["task"]["result"] or "{}")
        report_path = Path(task_result.get("artifact") or "")
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
        result["final_gate"] = report.get("final_gate")
        result["verification_status"] = (report.get("verification") or {}).get("status")
        result["steps"] = report.get("steps")
        result["worktree"] = worktree_info(Path(report.get("worktree") or repo))
        result["evidence"] = store_evidence(app, task_id, shared=shared)
        if args.legacy_task:
            try:
                legacy = app.context_store.get_state(args.legacy_task)
                result["legacy_state_imported"] = legacy is not None
            except Exception:
                result["legacy_state_imported"] = False
        write_json(Path(args.out), result)
        return 0
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        write_json(Path(args.out), result)
        return 1
    finally:
        try:
            app.close()
        except Exception:
            pass
        try:
            sandbox.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("a", "b", "full"), required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--shared", required=True)
    parser.add_argument("--dsn", default="")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--evidence", default="")
    parser.add_argument("--crash-point", default="none")
    parser.add_argument("--crash-step", default="S3")
    parser.add_argument("--task-id", default="")
    parser.add_argument("--old-owner", default="")
    parser.add_argument("--turns-profile", default="blocked")
    parser.add_argument("--lease-seconds", type=float, default=3.0)
    parser.add_argument("--legacy-task", default="")
    args = parser.parse_args()
    if args.mode == "a":
        return run_a(args)
    if args.mode == "b":
        return run_b(args)
    return run_full(args)


if __name__ == "__main__":
    sys.exit(main())
