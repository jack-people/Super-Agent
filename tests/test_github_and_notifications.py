"""End-to-end integration tests for GitHub Inbound Poller and External Notification Channels
(GitHub Issue/PR/Commit writeback, Feishu HMAC signing & error-code detection, Webhook, and HTTP control APIs).
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent import __version__
from super_agent.adapters.channels import (
    FeishuNotificationChannel,
    GitHubNotificationChannel,
    compute_feishu_sign,
)
from super_agent.core import Application, Config
from super_agent.server import make_server


class _MockExternalServer:
    """Local HTTP server emulating GitHub REST API + Feishu Webhook."""

    def __init__(self):
        self.received_posts: list[dict] = []
        self.get_counts: dict[str, int] = {}
        self.feishu_fail_next = False
        self.issues_etag = '"etag-issues-v1"'
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send_json(self, code: int, obj, extra_headers=None):
                body = json.dumps(obj).encode("utf-8") if obj is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                outer.get_counts[self.path] = outer.get_counts.get(self.path, 0) + 1
                if self.path.startswith("/repos/jack-people/Agent/issues?"):
                    if self.headers.get("If-None-Match") == outer.issues_etag:
                        self._send_json(304, None, {"ETag": outer.issues_etag})
                        return
                    self._send_json(200, [
                        {
                            "id": 1001,
                            "number": 101,
                            "title": "@super-agent Fix login crash",
                            "body": "Null pointer when email is empty",
                            "user": {"login": "jack-people", "type": "User"},
                        },
                        {
                            "id": 1002,
                            "number": 102,
                            "title": "@super-agent Bot issue",
                            "body": "Should be ignored",
                            "user": {"login": "jack-people", "type": "Bot"},
                        },
                        {
                            "id": 1003,
                            "number": 103,
                            "title": "PR item in issues list",
                            "body": "Skipped here",
                            "pull_request": {"url": "..."},
                            "user": {"login": "jack-people", "type": "User"},
                        },
                    ], {"ETag": outer.issues_etag})
                elif self.path.startswith("/repos/jack-people/Agent/issues/comments"):
                    self._send_json(200, [
                        {
                            "id": 2001,
                            "issue_url": "https://api.github.com/repos/jack-people/Agent/issues/101",
                            "body": "### [待人工验收] Fix login crash\n\n<!-- super-agent:dedupe:github:ticket:abc -->",
                            "user": {"login": "jack-people", "type": "User"},
                        },
                    ])
                elif self.path.startswith("/repos/jack-people/Agent/actions/runs"):
                    self._send_json(200, {
                        "workflow_runs": [
                            {
                                "id": 3001,
                                "name": "Unit Tests",
                                "conclusion": "failure",
                                "head_branch": "main",
                                "head_sha": "abcdef1234567890",
                                "html_url": "https://github.com/jack-people/Agent/actions/runs/3001",
                                "actor": {"login": "jack-people", "type": "User"},
                                "head_repository": {"full_name": "jack-people/Agent"},
                                "pull_requests": [],
                            },
                            {
                                "id": 3002,
                                "name": "Fork CI",
                                "conclusion": "failure",
                                "head_branch": "evil-patch",
                                "head_sha": "deadbeef12345678",
                                "actor": {"login": "jack-people", "type": "User"},
                                "head_repository": {"full_name": "attacker/Agent"},
                                "pull_requests": [],
                            },
                        ]
                    })
                else:
                    self._send_json(404, {"message": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                outer.received_posts.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": payload,
                })
                if self.path.startswith("/feishu/hook"):
                    if outer.feishu_fail_next:
                        outer.feishu_fail_next = False
                        self._send_json(200, {"code": 19021, "msg": "sign match fail"})
                    else:
                        self._send_json(200, {"code": 0, "msg": "ok"})
                else:
                    self._send_json(201, {"id": 9000 + len(outer.received_posts)})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class GitHubAndNotificationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.mock = _MockExternalServer()
        self.temp = TemporaryDirectory(prefix="sa-gh-int-")
        self.old_env = {
            k: os.environ.get(k)
            for k in (
                "SUPER_AGENT_GITHUB_TOKEN",
                "SUPER_AGENT_FEISHU_WEBHOOK_URL",
                "SUPER_AGENT_FEISHU_WEBHOOK_SECRET",
            )
        }
        os.environ["SUPER_AGENT_GITHUB_TOKEN"] = "ghp_integration_test_token_123"
        os.environ["SUPER_AGENT_FEISHU_WEBHOOK_URL"] = f"{self.mock.base_url}/feishu/hook"
        os.environ["SUPER_AGENT_FEISHU_WEBHOOK_SECRET"] = "feishu-secret-key"

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.mock.close()
        self.temp.cleanup()

    def test_end_to_end_github_poller_router_worker_and_github_comment_writeback(self):
        cfg = Config(
            repository="jack-people/Agent",
            allowed_actors=("jack-people",),
            auto_accept=True,
            proactive_kinds=("ci",),
            step_delay=0,
            github_polling_enabled=False,
            github_api_base=self.mock.base_url,
            github_poll_events=("issues", "comments", "ci"),
            outbound_channels=("local_sink", "github"),
        )
        app = Application(Path(self.temp.name) / "state1", cfg)
        try:
            # 1. First poll ingests Issue #101 (accepted), CI run #3001 (accepted), Fork CI #3002 (rejected),
            #    while ignoring Bot Issue #102 and self-comment #2001 (preventing self-trigger loop).
            res1 = app.github_poller.poll_once()
            self.assertEqual(res1["accepted"], 2)
            self.assertEqual(res1["rejected"], 1)
            self.assertEqual(res1["errors"], [])

            # 2. Second poll hits ETag 304 on issues and deduplicates CI runs cleanly.
            res2 = app.github_poller.poll_once()
            self.assertEqual(res2["accepted"], 0)
            self.assertGreaterEqual(res2["duplicates"], 1)

            # 3. Execute both accepted tasks and dispatch outbound notifications to real local mock GitHub HTTP API.
            for _ in range(2):
                claimed = app.engine.claim(worker_id="w-gh")
                self.assertIsNotNone(claimed)
                app.workers.execute(claimed)

            app.outbox.dispatch_once()

            gh_posts = [p for p in self.mock.received_posts if p["path"].startswith("/repos/jack-people/Agent/")]
            self.assertEqual(len(gh_posts), 2)

            paths = {p["path"] for p in gh_posts}
            self.assertIn("/repos/jack-people/Agent/issues/101/comments", paths)
            self.assertIn("/repos/jack-people/Agent/commits/abcdef123456/comments", paths)

            for post in gh_posts:
                self.assertEqual(post["headers"].get("authorization"), "Bearer ghp_integration_test_token_123")
                self.assertEqual(post["headers"].get("user-agent"), f"Super-Agent/{__version__}")
                self.assertIn("[待人工验收]", post["body"]["body"])
                self.assertIn("<!-- super-agent:dedupe:", post["body"]["body"])
        finally:
            app.close()

    def test_feishu_hmac_signing_error_code_detection_and_api_retry_requeue(self):
        self.mock.feishu_fail_next = True
        cfg = Config(
            repository="jack-people/Agent",
            allowed_actors=("jack-people",),
            step_delay=0,
            github_api_base=self.mock.base_url,
            outbound_channels=("feishu",),
            outbox_max_attempts=1,
            outbox_retry_base_seconds=0.1,
        )
        app = Application(Path(self.temp.name) / "state2", cfg)
        token = "test-gh-api-token-0123456789"
        server = make_server(app, 0, token=token)
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        srv_thread.start()
        try:
            def post_api(path: str, payload: dict):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        path,
                        body=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Super-Agent-Token": token},
                    )
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read())
                finally:
                    conn.close()

            # Trigger on-demand GitHub poll via HTTP API
            code, poll_res = post_api("/api/github/poll", {})
            self.assertEqual(code, 200)
            self.assertEqual(poll_res["accepted"], 1)

            claimed = app.engine.claim(worker_id="w-fs")
            app.workers.execute(claimed)

            # First dispatch fails with Feishu JSON error code 19021 -> dead_letter (max_attempts=1)
            code, disp1 = post_api("/api/notifications/dispatch", {})
            self.assertEqual(code, 200)
            self.assertEqual(disp1["dead_letter_count"], 1)
            dead_notes = app.store.notifications(status="dead_letter")
            self.assertEqual(len(dead_notes), 1)
            self.assertIn("19021", dead_notes[0]["last_error"])

            # Verify Feishu HMAC-SHA256 signature was attached
            feishu_post1 = [p for p in self.mock.received_posts if p["path"] == "/feishu/hook"][0]
            ts = feishu_post1["body"]["timestamp"]
            self.assertEqual(feishu_post1["body"]["sign"], compute_feishu_sign(ts, "feishu-secret-key"))

            # Operator manually retries the dead_letter notification via HTTP API -> now succeeds
            code, retry_res = post_api(f"/api/notifications/{dead_notes[0]['id']}/retry", {})
            self.assertEqual(code, 200)
            self.assertTrue(retry_res["ok"])
            self.assertEqual(len(app.store.notifications(status="delivered")), 1)
            self.assertEqual(len(app.store.notifications(status="dead_letter")), 0)
        finally:
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=5)
            app.close()


if __name__ == "__main__":
    unittest.main()
