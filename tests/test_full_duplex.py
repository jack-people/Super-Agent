"""Tests for Section 4.1 Full-Duplex Interaction: live mid-run follow-up, SSE stream, and non-blocking background jobs."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from super_agent.config import Config
from super_agent.adapters.models import CallableModelGateway
from super_agent.core import Application
from super_agent.server import make_server
from tests.p1_test_paths import git_temporary_directory


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


class FullDuplexTests(unittest.TestCase):
    def test_simulation_resumes_at_next_stage_after_restart(self):
        with TemporaryDirectory(prefix="sa-checkpoint-") as tmp:
            cfg = Config(step_delay=0, max_attempts=1)
            app = Application(Path(tmp), cfg)
            try:
                item = app.engine.receive(dict(source="manual", external_id="pause-sim", thread_key="web:sim",
                    repository="example/demo", actor="local-user", kind="issue", text="Fix export", addressed=True))
                task_id = item["task_id"]
                original = app.engine.heartbeat

                def first_stage(*args, **kwargs):
                    original(*args, **kwargs)
                    app.engine.control(task_id, "pause")

                with patch.object(app.engine, "heartbeat", side_effect=first_stage):
                    app.workers.execute(app.engine.claim())
                self.assertEqual(app.store.task(task_id)["task"]["status"], "paused")
            finally:
                app.close()
            app = Application(Path(tmp), cfg)
            try:
                app.engine.recover()
                self.assertIsNone(app.engine.claim())
                app.engine.control(task_id, "resume")
                task = app.engine.claim()
                self.assertEqual(task["checkpoint_stage"], 1)
                with patch.object(app.engine, "heartbeat", wraps=app.engine.heartbeat) as heartbeats:
                    app.workers.execute(task)
                    self.assertEqual(heartbeats.call_count, 2)
                self.assertEqual(app.store.task(task_id)["task"]["status"], "ready_for_review")
            finally:
                app.close()

    def test_simulated_worker_absorbs_live_followup_mid_execution_and_emits_bus_events(self):
        with TemporaryDirectory(prefix="sa-fd-live-") as tmp:
            root = Path(tmp)
            cfg = Config(step_delay=0, workers=1, watchdog_interval=60.0, evaluator_fallback_to_rules=False)
            model_events = []

            def route(_prompt, slow_input):
                model_events.append(slow_input.event["external_id"])
                if len(model_events) > 1:
                    raise AssertionError("subscribed follow-up must bypass the Router model")
                return {"decision": "accepted", "reason": "initial task requires a Worker"}

            app = Application(root / "state", cfg, model_gateway=CallableModelGateway(route))
            q = app.event_bus.subscribe("*")
            executor_polling = threading.Event()
            followup_sent = threading.Event()
            execute = app.workers.executor.execute

            def execute_with_poll_gate(*args, poll_inbox, **kwargs):
                def gated_poll():
                    executor_polling.set()
                    if not followup_sent.wait(timeout=10):
                        raise TimeoutError("test did not send the follow-up")
                    return poll_inbox()

                return execute(*args, poll_inbox=gated_poll, **kwargs)

            executor_patch = patch.object(app.workers.executor, "execute", execute_with_poll_gate)
            executor_patch.start()
            self.addCleanup(executor_patch.stop)
            app.start()
            try:
                first = app.engine.receive({
                    "source": "manual",
                    "external_id": "fd-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "web:fd-1",
                    "text": "@super-agent Fix export hang",
                    "addressed": True,
                })
                task_id = first["task_id"]

                # A running task may still be in Worker setup. Wait for the executor itself.
                self.assertTrue(executor_polling.wait(timeout=5), "executor did not reach its live inbox poll")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "running")

                # Inject follow-up while Worker is mid-execution
                followup = app.engine.receive({
                    "source": "manual",
                    "external_id": "fd-2",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "comment",
                    "thread_key": "web:fd-1",
                    "text": "Additional trace: only happens for CSV > 50MB",
                    "addressed": True,
                })
                self.assertEqual(followup["decision"], "continued")
                self.assertEqual(followup["task_id"], task_id)
                followup_sent.set()

                # Wait for task to reach ready_for_review
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    st = app.store.task(task_id)["task"]["status"]
                    if st == "ready_for_review":
                        break
                    time.sleep(0.05)

                bundle = app.store.task(task_id)
                self.assertEqual(bundle["task"]["status"], "ready_for_review")
                self.assertEqual(len(bundle["thread_events"]), 2)
                res_meta = json.loads(bundle["task"]["result"])
                report = json.loads(Path(res_meta["artifact"]).read_text(encoding="utf-8"))
                self.assertTrue(report.get("live_followups"), "report should record live mid-execution follow-ups")
                self.assertIn("CSV > 50MB", report["live_followups"][0]["excerpt"])
                self.assertEqual(model_events, ["fd-1"])

                seen_types = set()
                while not q.empty():
                    ev = q.get_nowait()
                    if isinstance(ev, dict):
                        seen_types.add(ev["type"])
                self.assertIn("thread.event", seen_types)
                self.assertIn("followup.injected", seen_types)
                self.assertIn("task.status", seen_types)
            finally:
                followup_sent.set()
                app.event_bus.unsubscribe("*", q)
                app.close()

    def test_sse_stream_delivers_snapshot_and_live_thread_events(self):
        with TemporaryDirectory(prefix="sa-fd-sse-") as tmp:
            root = Path(tmp)
            cfg = Config(step_delay=0.2, workers=1, watchdog_interval=60.0)
            app = Application(root / "state", cfg)
            token = "sse-test-token-123456"
            server = make_server(app, 0, token=token)
            srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()
            try:
                res = app.engine.receive({
                    "source": "manual",
                    "external_id": "sse-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "web:sse-1",
                    "text": "@super-agent Check SSE stream",
                    "addressed": True,
                })
                thread_id = res["thread_id"]

                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", f"/api/threads/{thread_id}/stream?max_events=2",
                             headers={"X-Super-Agent-Token": token})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.getheader("Content-Type"))

                def _emit():
                    time.sleep(0.1)
                    app.engine.receive({
                        "source": "manual",
                        "external_id": "sse-2",
                        "repository": "example/demo",
                        "actor": "local-user",
                        "kind": "comment",
                        "thread_key": "web:sse-1",
                        "text": "Live comment #2",
                        "addressed": True,
                    })
                    app.event_bus.publish(thread_id, "followup.injected", {"task_id": res["task_id"], "count": 1})

                emitter = threading.Thread(target=_emit, daemon=True)
                emitter.start()
                raw = resp.read().decode("utf-8")
                conn.close()
                emitter.join(timeout=2)

                self.assertIn("event: snapshot\n", raw)
                self.assertIn("event: thread.event\n", raw)
                self.assertIn("event: followup.injected\n", raw)
            finally:
                app.event_bus.close()
                server.shutdown()
                server.server_close()
                app.close()

    def test_non_blocking_background_job_lifecycle_and_async_thread_callback(self):
        with git_temporary_directory(prefix="sa-fd-jobs-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, "-c", "print('noop')"],
                workspace_root=str(repo),
                step_delay=0.1,
                watchdog_interval=60.0,
            )
            app = Application(root / "state", cfg)
            token = "job-test-token-123456"
            server = make_server(app, 0, token=token)
            srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()

            def _req(method, path, body=None):
                c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    headers = {"X-Super-Agent-Token": token}
                    payload = None
                    if body is not None:
                        headers["Content-Type"] = "application/json"
                        payload = json.dumps(body).encode("utf-8")
                    c.request(method, path, body=payload, headers=headers)
                    r = c.getresponse()
                    return r.status, json.loads(r.read().decode("utf-8"))
                finally:
                    c.close()

            try:
                created = app.engine.receive({
                    "source": "manual",
                    "external_id": "job-root",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "web:job-root",
                    "text": "@super-agent Run async tests",
                    "addressed": True,
                })
                thread_id = created["thread_id"]

                # 1. Start fast non-blocking process job (returns 202 immediately)
                code, started = _req("POST", f"/api/threads/{thread_id}/jobs", {
                    "label": "unit-probe",
                    "command": [sys.executable, "-c", "print('job line 1'); print('job line 2')"],
                })
                self.assertEqual(code, 202)
                self.assertEqual(started["status"], "running")
                job_id = started["id"]

                # Wait for async completion & callback event to hit Thread
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    j = app.jobs.get_job(job_id)
                    th = app.thread_manager.get(thread_id)
                    if j["status"] == "completed" and len(th["events"]) >= 2:
                        break
                    time.sleep(0.05)

                job_done = app.jobs.get_job(job_id)
                self.assertEqual(job_done["status"], "completed")
                self.assertEqual(job_done["exit_code"], 0)
                self.assertIn("job line 2", job_done["output_lines"])
                code, listed = _req("GET", f"/api/threads/{thread_id}/jobs")
                self.assertEqual(code, 200)
                self.assertEqual(len(listed["jobs"]), 1)

                th_after = app.thread_manager.get(thread_id)
                self.assertEqual(len(th_after["events"]), 2)
                self.assertEqual(th_after["events"][-1]["kind"], "ci")

                # 2. Start long-running job and cancel via HTTP API immediately
                code, slow_job = _req("POST", f"/api/threads/{thread_id}/jobs", {
                    "label": "long-sleep",
                    "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                    "notify_thread": False,
                })
                self.assertEqual(code, 202)
                code, cancelled = _req("POST", f"/api/jobs/{slow_job['id']}/cancel", {})
                self.assertEqual(code, 200)
                self.assertTrue(cancelled["cancel_requested"])
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and app.jobs.get_job(slow_job["id"])["status"] == "running":
                    time.sleep(0.05)
                self.assertEqual(app.jobs.get_job(slow_job["id"])["status"], "cancelled")
            finally:
                app.event_bus.close()
                server.shutdown()
                server.server_close()
                app.close()

    def test_legacy_thread_without_external_key_accepts_thread_id_followup(self):
        with TemporaryDirectory(prefix="sa-fd-legacy-") as tmp:
            root = Path(tmp)
            app = Application(root / "state", Config(step_delay=0.05))
            try:
                first = app.engine.receive({
                    "source": "manual",
                    "external_id": "legacy-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "text": "@super-agent Fix legacy task handling without thread_key",
                    "addressed": True,
                })
                thread_id = first["thread_id"]
                self.assertTrue(thread_id)

                follow = app.engine.receive({
                    "source": "manual",
                    "external_id": "legacy-2",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "comment",
                    "thread_key": f"thread:{thread_id}",
                    "text": "补充：记录 thread:<id> 的续接",
                    "addressed": True,
                })
                self.assertEqual(follow["decision"], "continued")
                self.assertEqual(follow["thread_id"], thread_id)
                self.assertEqual(follow["task_id"], first["task_id"])
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
