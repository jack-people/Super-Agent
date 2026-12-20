"""P2-6: isolated HTTP entry to pause, supplement and final delivery.

The task is submitted through the real loopback HTTP server and executed by
the real direct-model worker with a scripted model and a persistence-backed
sandbox replacement. The supplement is submitted over HTTP while the worker is
running; pause/resume uses the ordinary task control endpoints. No real
service, model, database or notification channel is used.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import p2_interrupt_worker as worker  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.server import make_server  # noqa: E402

TOKEN = "p2-http-flow-test-token-0123456789"


class _Http:
    def __init__(self, server):
        self.port = server.server_port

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


class _HookedChat(worker.ScriptChat):
    def __init__(self, replies, hook=None):
        super().__init__(replies)
        self.hook = hook

    def complete(self, messages, tools=None, *, budget=None):
        if self.hook is not None:
            self.hook(len(self.requests) + 1)
        return super().complete(messages, tools, budget=budget)


class IsolatedP2HttpFlowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = short_temporary_directory("sa-p2-http-")
        self.addCleanup(cleanup_temporary_directory, self._tmp)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        dm._init_git_repo(self.repo)
        self.config = worker._config(self.repo, restore=False)
        draft_patch = patch("super_agent.application.requirements.analyze",
                            return_value=dm._draft())
        draft_patch.start()
        self.addCleanup(draft_patch.stop)
        self.app = Application(self.root / "state", self.config)
        self.addCleanup(self.app.close)
        sandbox = worker.PersistentWorkspaceSandbox(self.root / "sandbox")
        old = getattr(self.app.workers.executor, "client", None)
        self.app.workers.executor.client = sandbox
        if hasattr(old, "close"):
            old.close()
        self.sandbox = sandbox
        self.server = make_server(self.app, 0, TOKEN)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.http = _Http(self.server)

    def event(self, external_id: str, text: str, thread_key: str, kind: str = "issue"):
        return {"source": "manual", "external_id": external_id,
                "repository": "example/demo", "actor": "local-user",
                "kind": kind, "text": text, "addressed": True,
                "thread_key": thread_key}

    def submit(self, external_id: str, text: str, thread_key: str, kind: str = "issue"):
        status, result = self.http.request(
            "POST", "/api/events", self.event(external_id, text, thread_key, kind))
        self.assertEqual(status, 200, result)
        if result["decision"] == "clarify":
            approval = result["clarification_prompt"].split("「")[-1].split("」")[0]
            status, result = self.http.request(
                "POST", "/api/events",
                self.event(f"{external_id}-approve", approval, thread_key))
            self.assertEqual(status, 200, result)
        self.assertEqual(result["decision"], "accepted", result)
        return result

    def task(self, task_id: str):
        status, result = self.http.request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200, result)
        return result["task"]

    def outbox(self, task_id: str):
        with self.app.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' "
                "AND aggregate_id=? ORDER BY created_at,id", (task_id,)).fetchall()
        return [json.loads(row["payload"])["status"] for row in rows]

    def test_http_submission_tools_and_final_delivery(self):
        created = self.submit("p2-http-start", "Update app.py so run() returns v2",
                              "web:p2-http")
        task_id = created["task_id"]
        claimed = self.app.engine.claim("w-p2-http")
        self.assertIsNotNone(claimed)
        self.app.workers.executor.chat_client = worker.ScriptChat(
            worker._replies_write_then_text())
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            self.app.workers.execute(claimed)
        self.assertEqual(self.task(task_id)["status"], "ready_for_review",
                         self.task(task_id).get("error"))
        self.assertEqual(self.outbox(task_id), ["ready_for_review"])
        with self.app.store.tx(write=False) as db:
            result = json.loads(db.execute(
                "SELECT result FROM tasks WHERE id=?", (task_id,)).fetchone()["result"])
        report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
        self.assertEqual(report.get("context_shadow_compare", {}).get("diff"), 0)
        self.assertGreaterEqual(report.get("tool_calls", 0), 1)

    def test_http_supplement_during_run_is_applied_before_new_write(self):
        created = self.submit("p2-http-supplement", "Update app.py so run() returns v2",
                              "web:p2-supplement")
        task_id = created["task_id"]
        applied = {}

        def hook(index: int):
            if index == 1 and not applied:
                status, result = self.http.request(
                    "POST", "/api/events",
                    self.event("p2-http-readonly", "补充：改为只读，只分析，不再修改",
                               "web:p2-supplement", kind="comment"))
                applied.update(status=status, result=result)

        claimed = self.app.engine.claim("w-p2-supplement")
        self.assertIsNotNone(claimed)
        chat = _HookedChat(worker._replies_write_then_text(), hook=hook)
        self.app.workers.executor.chat_client = chat
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            self.app.workers.execute(claimed)
        self.assertEqual(applied["status"], 200)
        self.assertIn(applied["result"]["decision"], ("continued", "clarify"), applied)
        state = self.app.context_store.get_state(task_id)
        self.assertTrue(state.readonly, "HTTP supplement must reach the live worker")
        with self.app.context_store.tx(write=False) as db:
            intents = [dict(row) for row in db.execute(
                "SELECT task_id FROM ctx_intents WHERE task_id=?", (task_id,))]
        self.assertEqual(intents, [], "the in-flight write must not be executed after readonly")

    def test_pause_and_resume_through_http_endpoints(self):
        created = self.submit("p2-http-pause", "Update app.py so run() returns v2",
                              "web:p2-pause")
        task_id = created["task_id"]
        claimed = self.app.engine.claim("w-p2-pause")
        self.assertIsNotNone(claimed)
        status, paused = self.http.request("POST", f"/api/tasks/{task_id}/pause", {})
        self.assertEqual(status, 200, paused)
        self.assertEqual(paused["status"], "pausing")
        self.app.workers.executor.chat_client = worker.ScriptChat(
            worker._replies_write_then_text())
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            self.app.workers.execute(claimed)
        self.assertEqual(self.task(task_id)["status"], "paused")
        self.assertEqual(self.outbox(task_id), ["paused"])
        status, resumed = self.http.request("POST", f"/api/tasks/{task_id}/resume", {})
        self.assertEqual(status, 200, resumed)
        self.assertEqual(resumed["status"], "queued")
        second = self.app.engine.claim("w-p2-pause-resume")
        self.assertIsNotNone(second)
        self.app.workers.executor.chat_client = worker.ScriptChat(
            [worker._reply_tool("call_w2", "write_file",
                                {"path": "app.py", "content": worker.NEW_CONTENT}),
             dm._reply_text("done"), dm._reply_text("done")])
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            self.app.workers.execute(second)
        self.assertEqual(self.task(task_id)["status"], "ready_for_review",
                         self.task(task_id).get("error"))
        self.assertEqual(self.outbox(task_id), ["paused", "ready_for_review"])

    def test_blocked_task_has_no_model_request_or_delivery(self):
        created = self.submit("p2-http-blocked",
                              "Update app.py so run() returns v2 and verify it",
                              "web:p2-blocked")
        task_id = created["task_id"]
        claimed = self.app.engine.claim("w-p2-blocked")
        self.assertIsNotNone(claimed)
        chat = worker.ScriptChat([dm._reply_text("done")] * 4)
        self.app.workers.executor.chat_client = chat
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
            self.app.workers.execute(claimed)
        self.assertEqual(self.task(task_id)["status"], "blocked")
        self.assertEqual(self.outbox(task_id), ["blocked"])
        self.assertNotIn("ready_for_review", self.outbox(task_id))


if __name__ == "__main__":
    unittest.main()
