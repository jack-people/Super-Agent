"""One real concurrent worker process for T14.

Runs one full task through Workers.execute -> DirectModelExecutor -> run_tool_loop ->
JITContextManager with the main store in an isolated PostgreSQL database and a
shared SQLite budget ledger. Same filename (`same.py`), different content/marker
per process, real read/write/run_check/step_complete tool calls.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for entry in (str(ROOT), str(HERE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from common import ScriptedClient, config_for, event, reply_text, reply_tool  # noqa: E402
from round2_common import _write_fixture_repo  # noqa: E402
from super_agent.bootstrap.application import Application  # noqa: E402
from tests.test_direct_model_executor import LocalSandboxClient  # noqa: E402


class BudgetedScriptedClient(ScriptedClient):
    """Scripted model transport that charges the shared WorkerBudget ledger like the real client."""

    max_tokens = 2048

    def complete(self, messages, tools=None, *, budget=None, **kwargs):
        payload = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens}
        if tools:
            payload["tools"] = tools
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reservation = budget.reserve(len(body), self.max_tokens) if budget else None
        reply = super().complete(messages, tools, **kwargs)
        if budget:
            budget.settle(reservation, {
                "prompt_tokens": reply.get("prompt_tokens"),
                "completion_tokens": reply.get("completion_tokens"),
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


def saved_id(messages):
    found = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            envelope = json.loads(str(message.get("content") or ""))
            nested = json.loads(envelope.get("preview") or "{}")
        except Exception:
            continue
        if isinstance(nested, dict) and nested.get("id"):
            found.append(nested["id"])
    return found[-1] if found else ""


def main():
    shared = Path(sys.argv[1])
    tag = sys.argv[2]
    out_file = Path(sys.argv[3])
    dsn = sys.argv[4]
    root = shared / f"worker-{tag}"
    if root.exists():
        shutil.rmtree(root)
    repo = root / "repo"
    marker = f"SECRET_{tag}_MARKER"
    original = f"{marker} = True\nTAG = \"{tag}\"\nUPDATED = False\n"
    updated = f"{marker} = True\nTAG = \"{tag}\"\nUPDATED = True\n"
    _write_fixture_repo(repo, {"same.py": original, "app.py": "VALUE = 1\n"})
    cfg = config_for(repo, enabled=True, max_steps=24)
    cfg = dataclasses.replace(
        cfg,
        executor_task_tokens=200000,
        executor_daily_usd=1.0,
        executor_input_usd_per_million=0.14,
        executor_output_usd_per_million=0.28,
    )
    app = Application(root / "state", cfg, database_url=dsn)
    sandbox = LocalSandboxClient()
    old = app.workers.executor.client
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    app.workers.executor.set_budget_path(shared / "worker-budget.sqlite")
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "same.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": f"{marker}: task {tag} read its own same.py workspace",
            "source": "same.py", "scope": "S1", "confidence": "observation",
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "same.py", "content": updated}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["same.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text(f"T14 {tag} updated same.py and verified compile", turn=i),
    ]
    app.workers.executor.chat_client = BudgetedScriptedClient(turns)
    result: dict = {
        "tag": tag,
        "pid": __import__("os").getpid(),
        "secret_marker": marker,
        "same_filename": "same.py",
    }
    try:
        # Serialize receive+claim across processes so each worker claims its own task,
        # then all three tasks execute concurrently.
        import psycopg
        stamp = int(__import__("time").time() * 1000)
        lock_conn = psycopg.connect(dsn, autocommit=True)
        try:
            lock_conn.execute("SELECT pg_advisory_lock(74141)")
            created = app.engine.receive(event(
                f"Update same.py so UPDATED is True and verify compile ({tag})",
                f"r2-t14-{tag}-{stamp}",
            ))
            claimed = app.engine.claim(worker_id=f"t14-worker-{tag}")
        finally:
            try:
                lock_conn.execute("SELECT pg_advisory_unlock(74141)")
            except Exception:
                pass
            lock_conn.close()
        task_id = created["task_id"]
        result["task_id"] = task_id
        if claimed is None:
            raise RuntimeError("claim returned no task")
        result["claimed_task_id"] = claimed.get("id")
        result["worker_id"] = claimed.get("worker_id")
        app.workers.execute(claimed)
        details = app.store.task(task_id)
        result["worker_status"] = details["task"]["status"]
        task_result = json.loads(details["task"]["result"] or "{}")
        report_path = Path(task_result.get("artifact") or "")
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
        requests = app.workers.executor.chat_client.requests
        tool_messages = [
            str(message.get("content") or "")
            for request in requests for message in request["messages"]
            if message.get("role") == "tool"
        ]
        result.update({
            "final_gate": report.get("final_gate"),
            "verification_status": (report.get("verification") or {}).get("status"),
            "report_artifact": str(report_path),
            "budget": report.get("budget") or {},
            "read_own_marker": any(marker in text for text in tool_messages),
            "memory_save_id": saved_id(requests[-1]["messages"]) if requests else "",
            "turns": len(requests),
            "same_py_final": (Path(report.get("worktree") or repo) / "same.py").read_text(encoding="utf-8")
            if (Path(report.get("worktree") or repo) / "same.py").exists() else "",
        })
        # Info id for cross-task MemoryLoadTool denial check in run_t14.
        info_id = ""
        try:
            for info in app.context_store.list_info(task_id):
                if marker in str(info.content or ""):
                    info_id = info.object_id
                    break
        except Exception:
            info_id = ""
        result["info_id"] = info_id
        result["context_backend"] = getattr(app.context_store, "backend", "")
    except Exception as exc:  # keep partial evidence for the driver
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        app.close()
        sandbox.close()
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
