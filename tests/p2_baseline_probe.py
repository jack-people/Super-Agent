"""P2-0 baseline probe: reproduce known S3/context issues on the current tree.

Run: python -B tests/p2_baseline_probe.py
Prints machine-readable JSON lines only (no secrets, synthetic data).
"""
from __future__ import annotations
import json, os, sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.session_log import SessionLog, visible_digest
from super_agent.runtime.context.storage import ContextStore


def out(name, payload):
    print(json.dumps({"probe": name, **payload}, ensure_ascii=False, sort_keys=True))


def main():
    out("env", {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "import_root": str(ROOT),
        "flags": {k: getattr(ContextSettings(), k) for k in (
            "enabled", "session_log_enabled", "shadow_rebuild_enabled")},
    })
    # Probe 1: visible digest ignores tool arguments / call ids / result mapping.
    a = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"a.py\"}"}}]},
         {"role": "tool", "tool_call_id": "call-1", "content": "ok"}]
    b = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "call-2", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"b.py\"}"}}]},
         {"role": "tool", "tool_call_id": "call-2", "content": "ok"}]
    out("visible_digest_discriminates_protocol", {
        "digest_a": visible_digest(a), "digest_b": visible_digest(b),
        "same_digest_when_only_call_id_and_args_differ": visible_digest(a) == visible_digest(b),
        "expected": False,
    })
    # Probe 2: explicit projection from seq 0 with three orphan results reports rebuilt.
    with TemporaryDirectory(prefix="sa-p2-base-") as tmp:
        store = ContextStore.sqlite(Path(tmp) / "ctx.sqlite")
        try:
            mgr = JITContextManager(store, ContextSettings(session_log_enabled=True),
                                    task_id="T-base", project="repo", owner="w1")
            mgr.start_task(task_id="T-base", goal="baseline", constraints=[], acceptance=[],
                           user_prompt="inspect", instruction_event_id="e-base",
                           first_step={"id": "S1", "objective": "inspect", "checks": []})
            mgr.save_checkpoint(snapshot_sha256="sha", snapshot_ref="ref")
            log = SessionLog(store)
            for i in range(3):
                log.append("T-base", event_id=f"orphan-{i}", kind="tool_result",
                           payload={"name": "read_file", "preview": f"orphan {i}"},
                           correlation_id=f"missing-call-{i}", project="repo")
            rebuilt = log.rebuild("T-base", expected_project="repo", after_seq=0)
            orphans = sum(1 for m in rebuilt.get("messages", []) if m.get("unpaired"))
            out("orphan_projection_from_seq_zero", {
                "status": rebuilt.get("status"), "reason": rebuilt.get("reason", ""),
                "unpaired_results": orphans, "expected_status": "needs_verification",
            })
        finally:
            store.close()
    # Probe 3: automatic shadow comparison is not wired in the real direct_model path.
    import test_direct_model_executor as dm
    from super_agent.bootstrap.application import Application
    with TemporaryDirectory(prefix="sa-p2-base-dm-") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        dm._init_git_repo(repo)
        cfg = dm.DirectModelExecutorTests()._config(
            repo, context_management_enabled=True,
            context_session_log_enabled=True, context_shadow_rebuild_enabled=True)
        chat = dm.FakeChatClient([
            dm._reply_tool(("read_file", {"path": "app.py"})),
            dm._reply_tool(("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"})),
            dm._reply_text("done"),
        ])
        app = Application(root / "state", cfg)
        sandbox = dm.LocalSandboxClient()
        old = getattr(app.workers.executor, "client", None)
        app.workers.executor.client = sandbox
        app.workers.executor.chat_client = chat
        if hasattr(old, "close"):
            old.close()
        try:
            created = app.engine.receive({
                "source": "manual", "external_id": "p2-base", "repository": "example/demo",
                "actor": "local-user", "kind": "issue", "addressed": True,
                "text": "Update app.py so run() returns v2 and verify it",
                "thread_key": "test:p2-base",
            })
            claimed = app.engine.claim(worker_id="w-base")
            app.workers.execute(claimed)
            details = app.store.task(created["task_id"])
            report = json.loads(Path(json.loads(details["task"]["result"])["artifact"]).read_text(encoding="utf-8"))
            ctx_store = app.context_store
            entries = ctx_store.session_entries(created["task_id"])
            out("direct_model_two_rounds_shadow", {
                "client_requests": len(chat.requests),
                "task_status": details["task"]["status"],
                "task_error": details["task"].get("error"),
                "session_entries": len(entries),
                "kinds": sorted({e["kind"] for e in entries}),
                "checkpoint_present": ctx_store.get_checkpoint(created["task_id"]) is not None,
                "automatic_shadow_comparisons": int(report.get("context_shadow_compare_count", 0)),
                "expected_shadow_comparisons_gt": 0,
            })
        finally:
            app.close()
            sandbox.close()


if __name__ == "__main__":
    main()
