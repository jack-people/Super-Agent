"""P1-4 isolated subprocess drill worker.

Invoked by tests/test_p1_recovery.py as a separate OS process. Each mode owns
one breakpoint: it sets up its own temp state, signals readiness through
``ready.json`` and either waits to be killed by the parent or performs the
restart half of the drill and writes ``report.json``.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import test_direct_model_executor as dm  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.config import ContextSettings, settings_from_config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.storage import ContextStore  # noqa: E402
from super_agent.runtime.direct_model_executor import DirectModelExecutor  # noqa: E402
from super_agent.runtime.worker_budget import WorkerBudget  # noqa: E402

APP_CONTENT = "def run():\n    return 'v1'\n"
NEW_CONTENT = "def run():\n    return 'v2'\n"


def write_json_atomic(path: Path, payload) -> None:
    """Write a ready/report signal atomically so a polling parent never reads a half file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


class PersistentSandbox:
    """Directory-backed sandbox double whose roots survive process death."""

    def __init__(self, base: Path):
        self.base = base
        self.base.mkdir(parents=True, exist_ok=True)
        self.counter = base / "counter.txt"
        self.log = base / "ops.jsonl"

    def _next_id(self) -> str:
        value = int(self.counter.read_text()) if self.counter.exists() else 0
        value += 1
        self.counter.write_text(str(value))
        return f"sb-{value}"

    def _root(self, sandbox_id: str) -> Path:
        return self.base / sandbox_id

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        sid = self._next_id()
        self._root(sid).mkdir(parents=True, exist_ok=True)
        self._log({"op": "create", "id": sid})
        return sid

    def upload_files(self, sandbox_id, files):
        root = self._root(sandbox_id)
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        self._log({"op": "upload", "id": sandbox_id,
                   "files": {rel: len(content) for rel, content in files.items()}})

    def run_command(self, sandbox_id, argv, cwd, timeout):
        root = self._root(sandbox_id)
        argv = list(argv)
        if argv and argv[0] in ("python3", "python"):
            argv[0] = sys.executable
        try:
            proc = subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout, shell=False)
            return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        except FileNotFoundError as exc:
            return {"exit_code": 127, "stdout": "", "stderr": str(exc)}

    def download_changes(self, sandbox_id):
        root = self._root(sandbox_id)
        files = {}
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                files[path.relative_to(root).as_posix()] = base64.b64encode(path.read_bytes()).decode("ascii")
        return {"files": files, "deleted": []}

    def delete_sandbox(self, sandbox_id):
        self._log({"op": "delete", "id": sandbox_id})

    def close(self):
        pass

    def _log(self, entry):
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")


class BudgetChat:
    """Minimal scripted client that reserves/settles the real worker budget."""

    model = "fake-worker-model"

    def __init__(self, replies, ready_path: Path | None = None, ready_info: dict | None = None):
        self.replies = list(replies)
        self.ready_path = ready_path
        self.ready_info = ready_info or {}

    def complete(self, messages, tools=None, *, budget=None):
        reservation = budget.reserve(len(json.dumps(messages).encode("utf-8")), 4096) if budget else None
        if self.ready_path is not None and not self.ready_path.exists():
            write_json_atomic(self.ready_path, self.ready_info)
            time.sleep(60)
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages)
        if budget:
            budget.settle(reservation, {
                "prompt_tokens": reply.get("prompt_tokens", 0),
                "completion_tokens": reply.get("completion_tokens", 0),
            })
        return reply


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def _config(repo: Path, *, context: bool = False, takeover: bool = False) -> Config:
    return Config(
        repository="example/demo",
        allowed_actors=("local-user",),
        executor_mode="direct_model",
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
        context_management_enabled=context,
        context_takeover_enabled=takeover,
        workers=1,
    )


def _event(root: Path, text: str, external_id: str):
    return {
        "source": "manual", "external_id": external_id, "repository": "example/demo",
        "actor": "local-user", "kind": "issue", "text": text, "addressed": True,
        "thread_key": f"web:{external_id}",
    }


def _ensure_repo(root: Path) -> Path:
    repo = root / "repo"
    if not repo.exists():
        # _init_git_repo already commits README.md and app.py (v1); do not
        # re-commit identical bytes (git commit would fail on LF platforms).
        dm._init_git_repo(repo)
    return repo


def _open(root: Path, *, context: bool = False, takeover: bool = False):
    repo = _ensure_repo(root)
    config = _config(repo, context=context, takeover=takeover)
    app = Application(root / "state", config)
    sandbox = PersistentSandbox(root / "sandbox")
    old = getattr(app.workers.executor, "client", None)
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    return app, sandbox, config


def _task_snapshot(app, task_id: str):
    details = app.store.task(task_id)
    task = details["task"]
    assignments = app.store.assignments(task_id)
    with app.store.tx(write=False) as db:
        outbox = [dict(row) for row in db.execute(
            "SELECT topic,status,payload FROM outbox WHERE aggregate_id=? OR aggregate_id IN "
            "(SELECT id FROM assignments WHERE ticket_id=?) ORDER BY created_at,id",
            (task_id, task_id),
        ).fetchall()]
        events = [json.loads(row["payload"])["status"] for row in db.execute(
            "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? ORDER BY created_at,id",
            (task_id,),
        ).fetchall()]
    return {
        "task": {key: task.get(key) for key in (
            "id", "status", "attempt", "result", "error", "workspace", "cancel_requested",
            "current_assignment_id")},
        "assignments": [
            {key: row.get(key) for key in ("id", "status", "attempt_no", "error")}
            for row in assignments
        ],
        "outbox_statuses": events,
        "outbox_topics": [(row["topic"], row["status"]) for row in outbox],
    }


# -- mode: claim_gate -------------------------------------------------------
def mode_claim_gate(root: Path, args):
    app, sandbox, config = _open(root)
    try:
        repo = _ensure_repo(root)
        created = app.engine.receive(_event(repo, "Update app.py so run() returns v2 and verify it", "p1-claim"))
        claimed = app.engine.claim("w-1")
        ready = root / "ready.json"
        chat = BudgetChat(
            [dm._reply_tool(("write_file", {"path": "app.py", "content": NEW_CONTENT})), dm._reply_text("done")],
            ready_path=ready,
            ready_info={"task_id": claimed["id"], "assignment_id": claimed["assignment_id"],
                        "attempt": claimed["attempt"], "phase": "claimed_before_first_model_call"},
        )
        app.workers.executor.chat_client = chat
        app.workers.execute(claimed)
    finally:
        app.close()


def mode_claim_finish(root: Path, args):
    app, sandbox, config = _open(root)
    try:
        repo = _ensure_repo(root)
        report = {}
        with app.store.tx(write=False) as db:
            task = db.execute("SELECT id FROM tasks LIMIT 1").fetchone()
        report["before_recover"] = _task_snapshot(app, task["id"])
        app.engine.recover()
        report["after_recover"] = _task_snapshot(app, task["id"])
        claimed = app.engine.claim("w-2")
        report["claimed"] = {"id": claimed["id"], "attempt": claimed["attempt"],
                             "assignment_id": claimed["assignment_id"]} if claimed else None
        app.workers.executor.chat_client = BudgetChat(
            [dm._reply_tool(("write_file", {"path": "app.py", "content": NEW_CONTENT})), dm._reply_text("done")])
        app.workers.execute(claimed)
        report["after_finish"] = _task_snapshot(app, claimed["id"])
        result = json.loads(report["after_finish"]["task"]["result"])
        report["worktree_app"] = (Path(result["worktree"]) / "app.py").read_text(encoding="utf-8")
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


# -- modes: ctx_claim_gate / ctx_default_block / ctx_takeover_resume --------
READONLY_TEXT = "Fix app.py bug by first checking P1READ status (read-only, do not modify)"


def _readonly_replies():
    return [
        dm._reply_tool(("read_file", {"path": "app.py", "limit": 50})),
        lambda m: dm._reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m), "artifact_refs": [], "pending_checks": []})),
        dm._reply_text("Read-only analysis complete."),
    ]


def mode_ctx_claim_gate(root: Path, args):
    app, sandbox, config = _open(root, context=True, takeover=False)
    try:
        repo = _ensure_repo(root)
        app.engine.receive(_event(repo, READONLY_TEXT, "p1-ctx-claim"))
        claimed = app.engine.claim("w-ctx-1")
        ready = root / "ready.json"
        chat = BudgetChat(
            _readonly_replies(),
            ready_path=ready,
            ready_info={"task_id": claimed["id"], "assignment_id": claimed["assignment_id"],
                        "attempt": claimed["attempt"], "phase": "context_started_before_first_model_call"},
        )
        app.workers.executor.chat_client = chat
        app.workers.execute(claimed)
    finally:
        app.close()


def mode_ctx_default_block(root: Path, args):
    app, sandbox, config = _open(root, context=True, takeover=False)
    try:
        report = {}
        with app.store.tx(write=False) as db:
            task_id = db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]
        app.engine.recover()
        report["after_recover"] = _task_snapshot(app, task_id)
        claimed = app.engine.claim("w-ctx-2")
        report["claimed"] = {"id": claimed["id"], "attempt": claimed["attempt"],
                             "assignment_id": claimed["assignment_id"]} if claimed else None
        app.workers.executor.chat_client = BudgetChat(_readonly_replies())
        error = ""
        try:
            app.workers.execute(claimed)
        except Exception as exc:  # noqa: BLE001 - the block is the expected outcome
            error = f"{type(exc).__name__}: {exc}"
        report["execute_error"] = error
        report["after_execute"] = _task_snapshot(app, task_id)
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


def mode_ctx_takeover_resume(root: Path, args):
    app, sandbox, config = _open(root, context=True, takeover=True)
    try:
        report = {}
        with app.store.tx(write=False) as db:
            task_id = db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]
        # Lease expiry after a crash, then the explicitly allowed takeover path.
        with app.context_store.tx() as db:
            db.execute(
                "UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' WHERE task_id=?",
                (task_id,),
            )
        app.engine.recover()
        report["after_recover"] = _task_snapshot(app, task_id)
        claimed = app.engine.claim("w-ctx-3")
        report["claimed"] = {"id": claimed["id"], "attempt": claimed["attempt"],
                             "assignment_id": claimed["assignment_id"]} if claimed else None
        app.workers.executor.chat_client = BudgetChat(_readonly_replies())
        app.workers.execute(claimed)
        report["after_finish"] = _task_snapshot(app, task_id)
        report["ctx_epoch"] = app.context_store.get_state(task_id).epoch
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


# -- modes: budget_reserve_kill / budget_after -------------------------------
BUDGET_CFG = Config(executor_task_tokens=10000, executor_input_usd_per_million=1,
                    executor_output_usd_per_million=1)


def mode_budget_reserve_kill(root: Path, args):
    ledger = root / "budget.sqlite"
    budget = WorkerBudget(ledger, "task-budget", BUDGET_CFG)
    reservation = budget.reserve(300, 100)
    write_json_atomic(root / "ready.json", {
        "reservation": reservation, "snapshot": budget.snapshot()})
    time.sleep(60)


def mode_budget_after(root: Path, args):
    ledger = root / "budget.sqlite"
    ready = json.loads((root / "ready.json").read_text(encoding="utf-8"))
    reservation = ready["reservation"]
    budget = WorkerBudget(ledger, "task-budget", BUDGET_CFG)
    report = {"after_restart": budget.snapshot()}
    budget.settle(reservation, {"prompt_tokens": 120, "completion_tokens": 30})
    report["after_settle"] = budget.snapshot()
    # Duplicate settlement callback for the same reservation must be a no-op.
    budget.settle(reservation, {"prompt_tokens": 999, "completion_tokens": 999})
    report["after_duplicate_settle"] = budget.snapshot()
    # Unknown usage keeps its reservation pending and counted.
    unknown = budget.reserve(200, 100)
    budget.settle(unknown, {})
    report["after_unknown_usage"] = budget.snapshot()
    # A genuinely independent new request is still billed separately.
    other = WorkerBudget(ledger, "task-other", BUDGET_CFG)
    other_reservation = other.reserve(100, 50)
    other.settle(other_reservation, {"prompt_tokens": 10, "completion_tokens": 5})
    report["other_task"] = other.snapshot()
    report["shared_daily"] = budget.snapshot()["daily_estimated_usd"]
    (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


# -- modes: result_commit / result_restart -----------------------------------
def mode_result_commit(root: Path, args):
    app, sandbox, config = _open(root)
    try:
        repo = _ensure_repo(root)
        # Delivery is disabled to model a crash between the durable result commit
        # and any delivery/outbox confirmation.
        app.engine.delivery = None
        app.engine.receive(_event(repo, "Update app.py so run() returns v2 and verify it", "p1-result"))
        claimed = app.engine.claim("w-res-1")
        app.workers.executor.chat_client = BudgetChat(
            [dm._reply_tool(("write_file", {"path": "app.py", "content": NEW_CONTENT})), dm._reply_text("done")])
        app.workers.execute(claimed)
        report = _task_snapshot(app, claimed["id"])
        result = json.loads(report["task"]["result"] or "{}")
        report["result_keys"] = sorted(result)
        report["snapshot_id"] = result.get("snapshot_id")
        report["snapshot_sha256"] = result.get("snapshot_sha256")
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


def mode_result_restart(root: Path, args):
    app, sandbox, config = _open(root)
    try:
        with app.store.tx(write=False) as db:
            task_id = db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]
        report = {"before_recover": _task_snapshot(app, task_id)}
        app.engine.recover()
        report["after_recover"] = _task_snapshot(app, task_id)
        report["claim_after_restart"] = app.engine.claim("w-res-2")
        first = app.outbox.dispatch_once()
        second = app.outbox.dispatch_once()
        report["outbox_dispatch"] = [first, second]
        with app.store.tx(write=False) as db:
            outbox_rows = [dict(row) for row in db.execute(
                "SELECT topic,status FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? "
                "ORDER BY created_at,id", (task_id,))]
        report["outbox_rows"] = outbox_rows
        # Recover the unconfirmed local export from the review panel path.
        app.delivery.publish_ready(task_id)
        out_dir = app.outputs.root if hasattr(app.outputs, "root") else None
        if out_dir is None:
            from super_agent.bootstrap.storage import prepare_storage
            out_dir = prepare_storage(app.state_dir)
        exported = sorted(str(p.relative_to(out_dir)) for p in Path(out_dir).rglob("*") if p.is_file())
        report["exported_files"] = exported[:20]
        report["after_restart"] = _task_snapshot(app, task_id)
        (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


# -- modes: intent_seed_write ------------------------------------------------
def mode_intent_seed_write(root: Path, args):
    store = ContextStore.sqlite(root / "context.sqlite")
    try:
        manager = JITContextManager(store, ContextSettings(), task_id="T-intent", owner="A1")
        manager.start_task(
            task_id="T-intent", goal="update app.py", constraints=[], acceptance=[],
            user_prompt="Update app.py", instruction_event_id="instr-1",
            first_step={"id": "S1", "objective": "step one", "checks": []},
            budget_ref="",
        )
        intent = manager.begin_side_effect(step_id="S1", tool="write_file",
                                           args={"path": "app.py", "content": NEW_CONTENT})
        files = root / "sandbox-files"
        files.mkdir(parents=True, exist_ok=True)
        (files / "app.py").write_text(NEW_CONTENT, encoding="utf-8")
        write_json_atomic(root / "ready.json", {
            "intent_key": intent["intent_key"], "task_id": "T-intent"})
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mode", required=True)
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    globals()[f"mode_{args.mode}"](args.root, args)


if __name__ == "__main__":
    main()
