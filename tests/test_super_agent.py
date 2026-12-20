"""Offline regression tests for deterministic simulation and HTTP trust boundaries.

Run: python -m unittest discover -s tests -v
Every test owns temporary state; no external services or packages are required.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.core import Application, Config, UserError
from super_agent.server import make_server


class TemporaryApplicationCase(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="super-agent-test-")
        self.state = Path(self.temporary.name)
        self.app = Application(self.state, Config(step_delay=0, max_attempts=3))
        self.server = None
        self.server_thread = None

    def tearDown(self):
        try:
            if self.server is not None:
                self.server.shutdown()
                self.server.server_close()
                self.server_thread.join(timeout=5)
                self.assertFalse(self.server_thread.is_alive())
            if self.app is not None:
                self.app.close()
                self.assertTrue(all(not t.is_alive() for t in self.app.workers.threads))
        finally:
            self.temporary.cleanup()

    def event(self, **overrides):
        data = {
            "source": "manual", "external_id": "request-1",
            "repository": "example/demo", "actor": "local-user",
            "kind": "issue", "text": "Fix export failure\nAdd test evidence",
            "addressed": True,
        }
        data.update(overrides)
        return data

    def task(self, task_id):
        return self.app.store.task(task_id)["task"]

    def restart(self, config=None):
        self.app.close()
        self.app = None
        self.app = Application(self.state, config or Config(step_delay=0, max_attempts=3))
        self.app.engine.recover()


class ApplicationTests(TemporaryApplicationCase):
    def test_authorization_rejects_actor_and_repository(self):
        for index, override in enumerate((
            {"actor": "stranger"}, {"repository": "other/repository"},
        )):
            with self.subTest(override=override):
                result = self.app.engine.receive(self.event(external_id=str(index), **override))
                self.assertEqual(result["decision"], "rejected")
                self.assertIsNone(result["task_id"])
        self.assertEqual(self.app.store.tasks(), [])
        self.assertEqual(len(self.app.store.events()), 2)

    def test_observe_mode_ignores_unaddressed_request(self):
        result = self.app.engine.receive(self.event(addressed=False))
        self.assertEqual(result["decision"], "ignored")
        self.assertIsNone(result["task_id"])
        self.assertEqual(self.app.store.tasks(), [])

    def test_auto_accept_requires_matching_kind_and_authorized_actor(self):
        self.restart(Config(step_delay=0, auto_accept=True, proactive_kinds=("issue",)))
        accepted = self.app.engine.receive(self.event(addressed=False))
        ignored = self.app.engine.receive(self.event(external_id="comment", kind="comment", addressed=False))
        rejected = self.app.engine.receive(self.event(external_id="stranger", actor="stranger", addressed=False))
        self.assertEqual(accepted["decision"], "accepted")
        self.assertEqual(ignored["decision"], "ignored")
        self.assertEqual(rejected["decision"], "rejected")
        self.assertEqual(len(self.app.store.tasks()), 1)

    def test_duplicate_event_is_idempotent(self):
        first = self.app.engine.receive(self.event())
        second = self.app.engine.receive(self.event())
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["decision"], second["decision"])
        self.assertEqual(len(self.app.store.tasks()), 1)
        self.assertEqual(len(self.app.store.events()), 1)
        self.assertEqual(len(self.app.store.task(first["task_id"])["logs"]), 1)

    def test_different_payload_replay_is_refused(self):
        first = self.app.engine.receive(self.event())
        with self.assertRaisesRegex(UserError, "different payload"):
            self.app.engine.receive(self.event(text="Replacement malicious request"))
        self.assertEqual(self.task(first["task_id"])["text"], self.event()["text"])
        self.assertEqual(len(self.app.store.tasks()), 1)

    def test_concurrent_receive_creates_only_one_task(self):
        barrier = threading.Barrier(8)
        def receive(_):
            barrier.wait(timeout=5)
            return self.app.engine.receive(self.event())
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(receive, range(8)))
        self.assertEqual(sum(not r["duplicate"] for r in results), 1)
        self.assertEqual(len({r["task_id"] for r in results}), 1)
        self.assertEqual(len(self.app.store.tasks()), 1)

    def test_concurrent_claim_has_one_owner(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        barrier = threading.Barrier(8)
        def claim(_):
            barrier.wait(timeout=5)
            return self.app.engine.claim()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(8)))
        claimed = [result for result in results if result is not None]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["id"], task_id)
        self.assertEqual(self.task(task_id)["attempt"], 1)
        self.assertEqual(self.task(task_id)["status"], "running")

    def test_queued_cancellation_blocks_claim_and_retry(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.cancel(task_id)
        self.app.engine.cancel(task_id)  # Cancelling twice is harmless.
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.assertIsNone(self.app.engine.claim())
        with self.assertRaisesRegex(UserError, "cancelled tasks require a new request"):
            self.app.engine.retry(task_id)
        self.restart()
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.assertIsNone(self.app.engine.claim())

    def test_running_cancel_overrides_success_result(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.claim()
        self.app.engine.cancel(task_id)
        self.app.engine.finish_managed(task_id, "ready_for_review", result="must not be delivered")
        task = self.task(task_id)
        self.assertEqual(task["status"], "cancelled")
        self.assertIsNone(task["result"])
        with self.assertRaises(UserError):
            self.app.engine.retry(task_id)

    def test_failed_retry_is_bounded_and_clears_previous_result(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        for attempt in range(1, 4):
            claimed = self.app.engine.claim()
            self.assertEqual(claimed["attempt"], attempt)
            self.app.engine.finish_managed(task_id, "failed", result="old result", error="test failure", workspace="old workspace")
            if attempt < 3:
                self.app.engine.retry(task_id)
                queued = self.task(task_id)
                self.assertEqual(queued["status"], "queued")
                self.assertIsNone(queued["result"])
                self.assertIsNone(queued["error"])
                self.assertIsNone(queued["workspace"])
        with self.assertRaisesRegex(UserError, "maximum attempts"):
            self.app.engine.retry(task_id)
        self.assertEqual(self.task(task_id)["attempt"], 3)
        self.assertEqual(self.task(task_id)["status"], "failed")

    def test_retry_revalidates_authorization(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.claim()
        self.app.engine.finish_managed(task_id, "failed", error="test failure")
        self.restart(Config(step_delay=0, allowed_actors=("replacement-user",)))
        with self.assertRaisesRegex(UserError, "authorization no longer holds"):
            self.app.engine.retry(task_id)

    def test_restart_requeues_interrupted_attempt_and_preserves_dedup(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.claim()
        self.restart()
        recovered = self.task(task_id)
        self.assertEqual(recovered["status"], "queued")
        self.assertEqual(recovered["attempt"], 1)
        self.assertIsNone(recovered["result"])
        self.assertTrue(self.app.engine.receive(self.event())["duplicate"])
        self.assertEqual(self.app.engine.claim()["attempt"], 2)
        self.assertTrue(any("Startup recovery" in row["message"] for row in self.app.store.task(task_id)["logs"]))

    def test_restart_honors_pending_cancel(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.claim()
        self.app.engine.cancel(task_id)
        self.restart()
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.assertIsNone(self.app.engine.claim())

    def test_restart_fails_exhausted_or_unauthorized_work(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.engine.claim()
        self.restart(Config(step_delay=0, max_attempts=1))
        self.assertEqual(self.task(task_id)["status"], "failed")
        self.assertIn("maximum attempts", self.task(task_id)["error"])
        other_id = self.app.engine.receive(self.event(external_id="second"))["task_id"]
        self.restart(Config(step_delay=0, allowed_actors=("replacement-user",)))
        self.assertEqual(self.task(other_id)["status"], "failed")
        self.assertIn("authorization changed", self.task(other_id)["error"])

    def test_process_state_lock_and_release(self):
        code = (
            "import sys; from pathlib import Path; "
            "from super_agent.core import Application, UserError\n"
            "try:\n app = Application(Path(sys.argv[1]))\n"
            "except UserError:\n sys.exit(23)\n"
            "else:\n app.close(); sys.exit(0)\n"
        )
        def probe():
            return subprocess.run(
                [sys.executable, "-c", code, str(self.state)],
                cwd=Path(__file__).resolve().parent.parent,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, check=False,
            ).returncode
        self.assertEqual(probe(), 23, "another process must not own live state")
        self.app.close()
        self.app = None
        self.assertEqual(probe(), 0, "closing the host must release its OS lock")

    def test_simulation_artifact_digest_and_honest_status(self):
        task_id = self.app.engine.receive(self.event())["task_id"]
        claimed = self.app.engine.claim()
        self.app.workers.execute(claimed)
        task = self.task(task_id)
        self.assertEqual(task["status"], "ready_for_review")
        result = json.loads(task["result"])
        artifact = Path(result["artifact"])
        self.assertTrue(artifact.resolve().is_relative_to(self.state.resolve()))
        content = artifact.read_bytes()
        self.assertEqual(result["sha256"], hashlib.sha256(content).hexdigest())
        report = json.loads(content)
        self.assertEqual(result["mode"], "simulation")
        self.assertEqual(report["mode"], "simulation")
        self.assertEqual(report["task_id"], task_id)
        self.assertEqual(report["attempt"], 1)
        self.assertEqual(report["request"], self.event()["text"])
        self.assertIn("未创建 PR", report["notice"])
        self.assertFalse(artifact.with_suffix(".json.tmp").exists())
        self.assertEqual(len(report["checklist"]), 4)

    def test_worker_exception_records_failed_attempt(self):
        started = threading.Event()
        def execute(_task):
            started.set()
            raise RuntimeError("injected simulation failure")
        self.app.workers.execute = execute
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.start()
        self.assertTrue(started.wait(timeout=5))
        self.app.workers.close()  # Join guarantees the exception was persisted.
        task = self.task(task_id)
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["attempt"], 1)
        self.assertIn("RuntimeError: injected simulation failure", task["error"])
        self.assertIsNone(task["result"])

    def test_worker_thread_lifecycle_processes_and_stops(self):
        done = threading.Event()
        original = self.app.workers.execute
        def execute(task):
            try:
                original(task)
            finally:
                done.set()
        self.app.workers.execute = execute
        task_id = self.app.engine.receive(self.event())["task_id"]
        self.app.start()
        self.assertTrue(done.wait(timeout=5), "simulation worker did not finish")
        self.assertEqual(self.task(task_id)["status"], "ready_for_review")
        self.app.workers.close()
        self.assertTrue(all(not thread.is_alive() for thread in self.app.workers.threads))


class HTTPTests(TemporaryApplicationCase):
    # HTTP tests share the temporary-state fixture without rerunning core tests.
    def setUp(self):
        super().setUp()
        self.token = "test-local-token-0123456789"
        self.secret = "test-webhook-secret"
        self.server = make_server(self.app, port=0, token=self.token, webhook_secret=self.secret)
        self.port = self.server.server_port
        self.server_thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.server_thread.start()

    def request(self, path, data=None, headers=None, method="POST", raw=None):
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        body = raw if raw is not None else (json.dumps(data).encode() if data is not None else b"{}")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body if method == "POST" else None, headers=request_headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, json.loads(content)
        finally:
            connection.close()

    def github_payload(self, **sender):
        return {
            "action": "opened", "repository": {"full_name": "example/demo"},
            "sender": {"login": "local-user", "type": "User", **sender},
            "issue": {"title": "@super-agent Fix export bug", "body": "Export fails"},
        }

    def webhook(self, payload=None, signature=True, delivery="delivery-1", extra_headers=None):
        raw = json.dumps(payload if payload is not None else self.github_payload()).encode()
        headers = {"X-GitHub-Delivery": delivery, "X-GitHub-Event": "issues"}
        if signature:
            headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
        headers.update(extra_headers or {})
        return self.request("/api/github/webhook", headers=headers, raw=raw)

    def test_http_token_is_required_and_valid_token_accepts(self):
        for headers in ({}, {"X-Super-Agent-Token": "wrong"}):
            status, _ = self.request("/api/events", self.event(), headers)
            self.assertEqual(status, 401)
        self.assertEqual(self.app.store.events(), [])
        status, result = self.request("/api/events", self.event(), {"X-Super-Agent-Token": self.token})
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "accepted")

    def request_raw(self, path, data=None, headers=None, method="GET"):
        request_headers = dict(headers or {})
        body = json.dumps(data).encode() if data is not None else None
        if method == "POST" and "Content-Type" not in request_headers:
            request_headers["Content-Type"] = "application/json"
            if body is None:
                body = b"{}"
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body if method == "POST" else None, headers=request_headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, response.getheader("Location"), response.getheader("Set-Cookie"), content
        finally:
            connection.close()

    def test_launch_token_sets_httponly_cookie_and_authenticates_posts(self):
        # Unauthenticated status reports authenticated=False
        status, _, _, raw = self.request_raw("/api/status")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["authenticated"])

        # Wrong ?token= redirects to / without setting session cookie
        status, location, set_cookie, _ = self.request_raw("/?token=wrong-token")
        self.assertEqual(status, 302)
        self.assertEqual(location, "/")
        self.assertIsNone(set_cookie)

        # Valid ?token= redirects to / and issues HttpOnly SameSite=Strict session cookie
        status, location, set_cookie, _ = self.request_raw(f"/?token={self.token}")
        self.assertEqual(status, 302)
        self.assertEqual(location, "/")
        self.assertIsNotNone(set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # Authenticated status reflects cookie
        status, _, _, raw = self.request_raw("/api/status", headers={"Cookie": cookie_pair})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["authenticated"])

        # Cookie authenticates POST without X-Super-Agent-Token
        status, result = self.request("/api/events", self.event(), {"Cookie": cookie_pair})
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "accepted")

        # Cross-site Sec-Fetch-Site is rejected even with valid cookie
        status, _ = self.request("/api/events", self.event(external_id="cross-site"), {"Cookie": cookie_pair, "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

        # Logout clears cookie
        status, _, clear_cookie, raw = self.request_raw("/api/auth/logout", data={}, headers={"Cookie": cookie_pair}, method="POST")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["authenticated"])
        self.assertIn("Max-Age=0", clear_cookie)

    def test_auth_session_endpoint_validates_token(self):
        status, _, set_cookie, _ = self.request_raw("/api/auth/session", data={"token": "wrong"}, method="POST")
        self.assertEqual(status, 401)
        self.assertIsNone(set_cookie)

        status, _, set_cookie, raw = self.request_raw("/api/auth/session", data={"token": self.token}, method="POST")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["authenticated"])
        self.assertIsNotNone(set_cookie)
        self.assertIn("HttpOnly", set_cookie)

    def test_http_host_rejects_non_loopback_and_wrong_port(self):
        for host in ("evil.example", "127.0.0.1:1", "localhost", "127.0.0.1.evil.example:" + str(self.port)):
            with self.subTest(host=host):
                status, result = self.request("/api/status", headers={"Host": host}, method="GET")
                self.assertEqual(status, 403)
                self.assertIn("Host", result["error"])
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            status, _ = self.request("/api/status", headers={"Host": host}, method="GET")
            self.assertEqual(status, 200)

    def test_http_origin_rejects_foreign_null_and_wrong_scheme(self):
        for origin in ("https://evil.example", "null", f"https://127.0.0.1:{self.port}", "http://127.0.0.1:1"):
            with self.subTest(origin=origin):
                status, _ = self.request("/api/events", self.event(), {"Origin": origin, "X-Super-Agent-Token": self.token})
                self.assertEqual(status, 403)
        self.assertEqual(self.app.store.events(), [])
        status, _ = self.request("/api/events", self.event(), {"Origin": f"http://localhost:{self.port}", "X-Super-Agent-Token": self.token})
        self.assertEqual(status, 200)

    def test_webhook_requires_correct_body_signature(self):
        status, _ = self.webhook(signature=False)
        self.assertEqual(status, 401)
        status, _ = self.webhook(extra_headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
        self.assertEqual(status, 401)
        self.assertEqual(self.app.store.events(), [])
        status, result = self.webhook()
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(self.app.store.events()[0]["source"], "github")

    def test_webhook_duplicate_and_changed_payload_replay(self):
        status, first = self.webhook()
        self.assertEqual(status, 200)
        status, duplicate = self.webhook()
        self.assertEqual(status, 200)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["task_id"], first["task_id"])
        changed = self.github_payload()
        changed["issue"]["body"] = "Different work"
        status, result = self.webhook(changed)
        self.assertEqual(status, 400)
        self.assertIn("different payload", result["error"])
        self.assertEqual(len(self.app.store.tasks()), 1)

    def test_webhook_bot_ignored_even_when_login_is_allowed(self):
        status, result = self.webhook(self.github_payload(type="Bot"))
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "ignored")
        self.assertEqual(self.app.store.tasks(), [])
        self.assertEqual(self.app.store.events(), [])

    def test_manual_endpoint_cannot_impersonate_signed_github(self):
        status, result = self.request("/api/events", self.event(source="github"), {"X-Super-Agent-Token": self.token})
        self.assertEqual(status, 400)
        self.assertIn("signed webhook", result["error"])
        self.assertEqual(self.app.store.events(), [])

    def test_webhook_unsupported_action_and_missing_delivery(self):
        payload = self.github_payload()
        payload["action"] = "closed"
        status, result = self.webhook(payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["decision"], "ignored")
        status, _ = self.webhook(delivery="")
        self.assertEqual(status, 400)
        self.assertEqual(self.app.store.events(), [])

    def test_http_malformed_json_and_payload_return_400(self):
        headers = {"X-Super-Agent-Token": self.token}
        for raw in (b"{", b"[]", b"null"):
            with self.subTest(raw=raw):
                status, _ = self.request("/api/events", headers=headers, raw=raw)
                self.assertEqual(status, 400)
        payload = self.github_payload()
        payload["repository"] = None
        status, _ = self.webhook(payload)
        self.assertEqual(status, 400)
        self.assertEqual(self.app.store.events(), [])


if __name__ == "__main__":
    unittest.main()
