"""P1-5: isolated user flow over the real HTTP server and SQLite store.

Uses a loopback ephemeral port, a fresh temporary state directory and the
simulation executor. No real service, configuration, database or notification
channel is referenced.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.server import make_server

TOKEN = "p1-http-flow-test-token-0123456789"


class IsolatedHttpFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-p1-http-", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = Config(
            repository="example/demo",
            allowed_actors=("local-user",),
            executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
            step_delay=0.5,
            workers=1,
            max_attempts=2,
            task_timeout=60,
        )
        self.app = Application(self.root / "state", self.config)
        self.addCleanup(self.app.close)
        self.server = make_server(self.app, 0, TOKEN)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        # Cleanups run LIFO: shutdown -> join -> server_close -> app.close.
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def request(self, method: str, path: str, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            headers = {"X-Super-Agent-Token": TOKEN}
            if body is None:
                conn.request(method, path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request(method, path, json.dumps(body), headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            conn.close()

    def event(self, external_id: str, text: str, thread_key: str, kind: str = "issue"):
        return {
            "source": "manual", "external_id": external_id, "repository": "example/demo",
            "actor": "local-user", "kind": kind, "text": text, "addressed": True,
            "thread_key": thread_key,
        }

    def submit(self, external_id: str, text: str, thread_key: str, kind: str = "issue"):
        status, result = self.request("POST", "/api/events", self.event(external_id, text, thread_key, kind))
        self.assertEqual(status, 200, result)
        self.assertEqual(result["decision"], "accepted", result)
        self.assertTrue(result["task_id"], result)
        return result

    def task(self, task_id: str):
        status, bundle = self.request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200, bundle)
        return bundle["task"]

    def db_task(self, task_id: str):
        return self.app.store.task(task_id)["task"]

    def wait_progress(self, task_id: str, minimum: int = 64, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.app.store.tx(write=False) as db:
                rows = db.execute(
                    "SELECT last_output_bytes FROM assignments WHERE ticket_id=? ORDER BY attempt_no DESC",
                    (task_id,),
                ).fetchall()
            if rows and int(rows[0]["last_output_bytes"] or 0) >= minimum:
                return
            time.sleep(0.01)
        self.fail(f"simulation progress did not reach {minimum} bytes for {task_id}")

    def outbox_statuses(self, task_id: str):
        with self.app.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=? ORDER BY created_at,id",
                (task_id,),
            ).fetchall()
        return [json.loads(row["payload"])["status"] for row in rows]

    def artifact_report(self, task_id: str):
        task = self.db_task(task_id)
        result = json.loads(task["result"])
        path = Path(result["artifact"])
        raw = path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["sha256"])
        return result, json.loads(raw.decode("utf-8"))

    def test_isolated_http_user_flow(self):
        # 1. Two tasks submitted through the real HTTP endpoint.
        first = self.submit("http-a1", "Fix export failure\nAdd test evidence", "web:http-a")
        second = self.submit("http-b1", "Fix export failure\nAdd test evidence", "web:http-b")
        t_a, t_b = first["task_id"], second["task_id"]
        self.assertNotEqual(t_a, t_b)

        # 2. Task A: claim -> pause mid-run -> amendment -> resume -> finish.
        claimed_a = self.app.engine.claim("w-http-a")
        self.assertEqual(claimed_a["id"], t_a)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.app.workers.execute, claimed_a)
            self.wait_progress(t_a, 64)
            status, paused = self.request("POST", f"/api/tasks/{t_a}/pause", {})
            self.assertEqual(status, 200, paused)
            self.assertEqual(paused["status"], "pausing")
            running.result(timeout=30)
        task_a = self.db_task(t_a)
        self.assertEqual(task_a["status"], "paused", task_a.get("error"))
        with self.app.store.tx(write=False) as db:
            hold = db.execute("SELECT outcome,stage,cursor_seq FROM task_pauses WHERE ticket_id=?", (t_a,)).fetchone()
        self.assertEqual(hold["outcome"], "queued")
        self.assertGreaterEqual(hold["stage"], 1, "pause must land after at least one simulated stage")

        # Amendment while paused is clarified by the product rule, not queued.
        status, blocked_amendment = self.request(
            "POST", "/api/events",
            self.event("http-a2", "补充：增加导出失败的边界测试", "web:http-a", kind="comment"),
        )
        self.assertEqual(status, 200, blocked_amendment)
        self.assertEqual(blocked_amendment["decision"], "clarify", blocked_amendment)
        self.assertIsNone(blocked_amendment["task_id"])
        self.assertIn("恢复", blocked_amendment.get("clarification_prompt", ""))

        status, resumed = self.request("POST", f"/api/tasks/{t_a}/resume", {})
        self.assertEqual(status, 200, resumed)
        self.assertEqual(resumed["status"], "queued")
        self.assertEqual(self.task(t_a)["status"], "queued")

        # Amendment arrives after resume; it is persisted as continued for the thread.
        status, amendment = self.request(
            "POST", "/api/events",
            self.event("http-a3", "补充：增加导出失败的边界测试", "web:http-a", kind="comment"),
        )
        self.assertEqual(status, 200, amendment)
        self.assertEqual(amendment["decision"], "continued", amendment)
        self.assertEqual(amendment["task_id"], t_a)

        claimed_a2 = self.app.engine.claim("w-http-a2")
        self.assertIsNotNone(claimed_a2)
        self.assertEqual(claimed_a2["id"], t_a)
        self.assertEqual(claimed_a2["attempt"], 1)
        self.assertTrue(claimed_a2.get("follow_up_events"), "amendment must be consumed by cursor")
        self.app.workers.execute(claimed_a2)
        self.assertEqual(self.task(t_a)["status"], "ready_for_review", self.db_task(t_a).get("error"))
        result_a, report_a = self.artifact_report(t_a)
        self.assertEqual(report_a["mode"], "simulation")
        self.assertGreaterEqual(report_a.get("follow_up_count", 0), 1)
        self.assertEqual(self.outbox_statuses(t_a), ["paused", "ready_for_review"])
        assignments_a = self.app.store.assignments(t_a)
        self.assertEqual(len(assignments_a), 2)
        self.assertEqual(sorted(row["status"] for row in assignments_a), ["paused", "succeeded"])

        # 3. Task B: claim -> cancel while running -> no delivery and no claimable work.
        claimed_b = self.app.engine.claim("w-http-b")
        self.assertEqual(claimed_b["id"], t_b)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.app.workers.execute, claimed_b)
            self.wait_progress(t_b, 64)
            status, cancelled = self.request("POST", f"/api/tasks/{t_b}/cancel", {})
            self.assertEqual(status, 200, cancelled)
            self.assertTrue(cancelled["ok"])
            running.result(timeout=30)
        task_b = self.task(t_b)
        self.assertEqual(task_b["status"], "cancelled")
        self.assertIsNone(task_b["result"])
        self.assertEqual(self.outbox_statuses(t_b), ["cancelled"])
        self.assertEqual(self.app.store.task(t_b)["artifacts"], [])
        self.assertEqual(self.db_task(t_b)["cancel_requested"], 1)
        self.assertIsNone(self.app.engine.claim("w-http-none"))

        # 4. Task C: submit -> claim -> failure -> HTTP retry -> success on attempt 2.
        third = self.submit("http-c1", "Fix export failure\nAdd test evidence", "web:http-c")
        t_c = third["task_id"]
        claimed_c = self.app.engine.claim("w-http-c")
        self.assertEqual(claimed_c["id"], t_c)
        self.assertEqual(self.app.engine.finish(
            t_c, "failed", error="simulated executor failure",
            assignment_id=claimed_c["assignment_id"]), "failed")
        self.assertEqual(self.task(t_c)["status"], "failed")
        self.assertEqual(self.outbox_statuses(t_c), ["failed"])
        status, retried = self.request("POST", f"/api/tasks/{t_c}/retry", {})
        self.assertEqual(status, 200, retried)
        self.assertTrue(retried["ok"])
        self.assertEqual(self.task(t_c)["status"], "queued")
        claimed_c2 = self.app.engine.claim("w-http-c2")
        self.assertIsNotNone(claimed_c2)
        self.assertEqual(claimed_c2["id"], t_c)
        self.assertEqual(claimed_c2["attempt"], 2)
        self.assertNotEqual(claimed_c2["assignment_id"], claimed_c["assignment_id"])
        self.app.workers.execute(claimed_c2)
        self.assertEqual(self.task(t_c)["status"], "ready_for_review", self.db_task(t_c).get("error"))
        result_c, report_c = self.artifact_report(t_c)
        self.assertEqual(report_c["attempt"], 2)
        self.assertEqual(self.outbox_statuses(t_c), ["failed", "ready_for_review"])
        statuses = {row["id"]: row["status"] for row in self.app.store.assignments(t_c)}
        self.assertEqual(statuses[claimed_c["assignment_id"]], "failed")
        self.assertEqual(statuses[claimed_c2["assignment_id"]], "succeeded")

        # 5. User query results, persisted rows and received events agree.
        self.assertEqual(self.task(t_a)["status"], self.db_task(t_a)["status"])
        self.assertEqual(self.task(t_b)["status"], self.db_task(t_b)["status"])
        self.assertEqual(self.task(t_c)["status"], self.db_task(t_c)["status"])
        with self.app.store.tx(write=False) as db:
            decisions = [dict(row) for row in db.execute(
                "SELECT external_id,decision,task_id FROM events WHERE external_id IN "
                "('http-a1','http-a2','http-a3','http-b1','http-c1') ORDER BY created_at,id").fetchall()]
            status_rows = [dict(row) for row in db.execute(
                "SELECT aggregate_id,status FROM outbox WHERE topic='ticket.status_changed' "
                "ORDER BY created_at,id").fetchall()]
        by_external = {row["external_id"]: row for row in decisions}
        self.assertEqual(by_external["http-a1"]["decision"], "accepted")
        self.assertEqual(by_external["http-a2"]["decision"], "clarify")
        self.assertEqual(by_external["http-a3"]["decision"], "continued")
        self.assertEqual(by_external["http-a3"]["task_id"], t_a)
        self.assertEqual(by_external["http-b1"]["decision"], "accepted")
        self.assertEqual(by_external["http-c1"]["decision"], "accepted")
        # Outbox events per task are exactly the expected status transitions.
        counts = {}
        for row in status_rows:
            counts[row["aggregate_id"]] = counts.get(row["aggregate_id"], 0) + 1
        self.assertEqual(counts.get(t_a), 2)
        self.assertEqual(counts.get(t_b), 1)
        self.assertEqual(counts.get(t_c), 2)
        # The state directory is the temporary test directory, never the live service state.
        # Resolve both sides: Windows temp dirs may use an 8.3 short path.
        self.assertTrue(Path(self.app.state_dir).resolve().is_relative_to(self.root.resolve()))
        self.assertNotEqual(self.app.state_dir, (Path.cwd() / "log").resolve())


if __name__ == "__main__":
    unittest.main()
