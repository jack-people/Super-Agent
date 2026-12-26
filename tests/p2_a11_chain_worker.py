"""P2 A11 continuous-chain worker: HTTP submit -> compress -> supplement -> crash -> restore -> deliver.

Runs through the real loopback HTTP server and the real direct-model executor with
a scripted model, a persistent workspace sandbox and a small context window so
compression happens.  ``pre`` submits over HTTP, injects a user supplement over
HTTP mid-run, and crashes at the checkpoint after round 34.  ``post`` starts a
clean process on the same state, restores and delivers the final result.  No real
service, model, database or notification channel is touched.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import p2_interrupt_worker as base  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402
import p2_long_task_worker as long_worker  # noqa: E402
from super_agent.infrastructure import capture  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.server import make_server  # noqa: E402

TOKEN = "p2-a11-chain-test-token-0123456789"
SUPPLEMENT_TEXT = "补充：记录来源与证据，确保验收可追溯"
BREAKPOINT = "long_round_35"
CRASH_AFTER_ROUND = 34
THREAD_KEY = "p2-a11-chain"


class _Http:
    def __init__(self, port: int):
        self.port = port

    def request(self, method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            headers = {"X-Super-Agent-Token": TOKEN}
            if body is not None:
                headers["Content-Type"] = "application/json"
                conn.request(method, path, json.dumps(body), headers)
            else:
                conn.request(method, path, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            conn.close()


def _event(external_id: str, text: str, thread_key: str, kind: str = "issue"):
    return {"source": "manual", "external_id": external_id,
            "repository": "example/demo", "actor": "local-user",
            "kind": kind, "text": text, "addressed": True, "thread_key": thread_key}


def _submit(http: _Http, external_id: str, text: str, thread_key: str):
    status, result = http.request("POST", "/api/events", _event(external_id, text, thread_key))
    assert status == 200, result
    if result["decision"] == "clarify":
        approval = result["clarification_prompt"].split("「")[-1].split("」")[0]
        status, result = http.request("POST", "/api/events",
                                      _event(f"{external_id}-approve", approval, thread_key))
        assert status == 200, result
    assert result["decision"] == "accepted", result
    return result


def _open(root: Path, restore: bool):
    repo = long_worker.ensure_repo(root, line_ending="lf")
    config = long_worker.long_config(repo, restore=restore)
    app = Application(root / "state", config)
    sandbox = base.PersistentWorkspaceSandbox(root / "sandbox")
    old = getattr(app.workers.executor, "client", None)
    app.workers.executor.client = sandbox
    if hasattr(old, "close"):
        old.close()
    return app, sandbox, config


def _start_server(app):
    server = make_server(app, 0, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, _Http(server.server_port)


def _stop_server(server, thread):
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def _outbox(app, task_id: str):
    with app.store.tx(write=False) as db:
        rows = db.execute(
            "SELECT payload FROM outbox WHERE topic='ticket.status_changed' "
            "AND aggregate_id=? ORDER BY created_at,id", (task_id,)).fetchall()
    return [json.loads(row["payload"])["status"] for row in rows]


def _claim(app, task_id, *, restore):
    if restore:
        with app.context_store.tx() as db:
            for table in ("ctx_task_states", "ctx_checkpoints"):
                db.execute(f"UPDATE {table} SET lease_until='2000-01-01T00:00:00.000+00:00' "
                           "WHERE task_id=?", (task_id,))
        app.engine.recover()
    claimed = app.engine.claim("w-a11-post" if restore else "w-a11-pre")
    assert claimed is not None, "task not claimable"
    return claimed


def _execute(app, claimed):
    app.workers.execute(claimed)


def _before_crash(app, task_id, info):
    """Optional P3 fault injection after durable progress and before termination."""


@capture.transport
def _scripted_verifier(client, system_prompt, user_prompt, *, max_tokens=384):
    with capture.send(client, {"system": system_prompt, "user": user_prompt, "max_tokens": max_tokens}) as reply:
        reply.usage = {"prompt_tokens": 100, "completion_tokens": 20}
        reply.data = dm._verdict(dm._judgment(ref="file:app.py"))
        return reply.data


def mode_pre(root: Path, args):
    app, sandbox, config = _open(root, restore=False)
    server = thread = http = None
    analysis_patch = patch("super_agent.application.requirements.analyze",
                           return_value=dm._draft())
    analysis_patch.start()
    try:
        server, thread, http = _start_server(app)
        created = _submit(http, "p2-a11-submit",
                          "Update app.py so run() returns v2 and verify it", THREAD_KEY)
        task_id = str(created["task_id"])
        claimed = _claim(app, task_id, restore=False)
        ready = root / "ready.json"
        info = {"task_id": task_id, "breakpoint": BREAKPOINT}
        original = JITContextManager.save_progress_checkpoint
        chat = long_worker.LongScriptChat()

        def hooked(self, **kwargs):
            result = original(self, **kwargs)
            if result.get("ok") and not ready.exists():
                count = int(getattr(self, "_a11_ckpt", 0)) + 1
                self._a11_ckpt = count
                # Send once between completed turns. Review runs asynchronously
                # and can overlap the next executor request. Injecting in the
                # shared model client races both calls and invalidates a reply.
                if count == 10:
                    status, response = http.request(
                        "POST", "/api/events",
                        _event("p2-a11-supplement", SUPPLEMENT_TEXT, THREAD_KEY, kind="comment"))
                    info["supplement_result"] = {"status": status, "decision": response.get("decision")}
                if count == CRASH_AFTER_ROUND:
                    info["main_requests"] = len(chat.main_requests)
                    info["review_calls"] = chat.review_calls
                    _before_crash(app, task_id, info)
                    base.write_json_atomic(ready, info)
                    time.sleep(60)
            return result

        with patch.object(JITContextManager, "save_progress_checkpoint", hooked), \
                patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", _scripted_verifier):
            app.workers.executor.chat_client = chat
            _execute(app, claimed)
    finally:
        analysis_patch.stop()
        if server is not None:
            _stop_server(server, thread)
        app.close()


def mode_post(root: Path, args):
    app, sandbox, config = _open(root, restore=True)
    try:
        with app.store.tx(write=False) as db:
            task_id = str(db.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"])
        claimed = _claim(app, task_id, restore=True)
        chat = long_worker.LongScriptChat()
        app.workers.executor.chat_client = chat
        error = ""
        try:
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", _scripted_verifier):
                _execute(app, claimed)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        state = app.context_store.get_state(task_id)
        task = app.store.task(task_id)["task"]
        result = json.loads(task.get("result") or "{}") if task.get("result") else {}
        worktree_app = ""
        if result.get("worktree") or (config.cross_node_enabled and task.get("workspace")):
            candidate = (Path(task["workspace"]) / "repo" if config.cross_node_enabled
                         else Path(result["worktree"])) / "app.py"
            if candidate.exists():
                worktree_app = candidate.read_text(encoding="utf-8")
        report = {
            "task_id": task_id,
            "task_status": task.get("status"),
            "task_error": task.get("error") or "",
            "execute_error": error,
            "outbox_statuses": _outbox(app, task_id),
            "worktree_app": worktree_app,
            "worktree_app_sha256": hashlib.sha256(
                worktree_app.encode("utf-8")).hexdigest() if worktree_app else "",
            "instruction_version": int(getattr(state, "instruction_version", 0)),
            "readonly": bool(getattr(state, "readonly", False)),
            "main_requests": len(chat.main_requests),
            "request_digests": chat.request_digests,
            "review_calls": chat.review_calls,
            "compress_calls": chat.compress_calls,
            "mode": "post",
        }
        artifact = result.get("artifact")
        if artifact and (artifact.startswith("report:") or Path(artifact).exists()):
            if artifact.startswith("report:"):
                from super_agent.runtime.shared_storage import read_report
                full = read_report(Path(config.artifact_store_dir), config.shared_storage_id,
                                   artifact, result["sha256"], task_id)
            else:
                full = json.loads(Path(artifact).read_text(encoding="utf-8"))
            report["restore"] = full.get("context_restore") or {}
            report["shadow"] = full.get("context_shadow_compare") or {}
        (root / "post_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        app.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mode", required=True, choices=("pre", "post"))
    args = parser.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    globals()[f"mode_{args.mode}"](args.root, args)


if __name__ == "__main__":
    main()
