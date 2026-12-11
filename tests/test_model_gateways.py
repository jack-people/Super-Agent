"""Real-HTTP integration tests for multi-vendor Slow Path LLM gateways
(openai_compatible / anthropic / gemini), reasoning-model 400 auto-retry,
<think> tag stripping, base-URL auto-completion, and POST /api/evaluator/test dry-run.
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

from super_agent.core import Application, Config
from super_agent.server import make_server


class _MockVendorServer:
    def __init__(self):
        self.requests: list[dict] = []
        self.reject_response_format_once = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code: int, obj: dict):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                size = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(size).decode("utf-8")
                payload = json.loads(raw)
                outer.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": payload,
                })

                # 1. OpenAI / DeepSeek compatible endpoint
                if self.path == "/v1/chat/completions":
                    if outer.reject_response_format_once and "response_format" in payload:
                        outer.reject_response_format_once = False
                        self._send(400, {"error": {"message": "response_format json_object is unsupported on deepseek-reasoner"}})
                        return
                    content = (
                        "<think>Let me analyze this issue carefully...</think>\n"
                        + json.dumps({
                            "decision": "accepted",
                            "reason": "Actionable bug report verified by DeepSeek",
                            "confidence": 0.94,
                            "requested_permissions": ["workspace.read", "workspace.write"],
                            "structured_plan": "1. Reproduce bug\n2. Patch and test",
                        }, ensure_ascii=False)
                    )
                    self._send(200, {"choices": [{"message": {"role": "assistant", "content": content}}]})
                    return

                # 2. Anthropic Messages API
                if self.path == "/v1/messages":
                    self._send(200, {
                        "id": "msg_123",
                        "content": [{
                            "type": "text",
                            "text": "Sure, here is the decision:\n" + json.dumps({
                                "decision": "clarify",
                                "reason": "Target environment unclear",
                                "confidence": 0.88,
                                "clarification_prompt": "请确认是 Windows 还是 Linux 环境复现？",
                            }, ensure_ascii=False),
                        }],
                    })
                    return

                # 3. Google Gemini generateContent API
                if self.path == "/v1beta/models/gemini-2.5-flash:generateContent":
                    self._send(200, {
                        "candidates": [{
                            "content": {
                                "parts": [{
                                    "text": json.dumps({
                                        "decision": "ignored",
                                        "reason": "Casual discussion, no engineering work requested",
                                        "confidence": 0.97,
                                    }),
                                }],
                            },
                        }],
                    })
                    return

                self._send(404, {"error": f"unexpected path {self.path}"})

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


class MultiVendorModelGatewayTests(unittest.TestCase):
    def setUp(self):
        self.mock = _MockVendorServer()
        self.temp = TemporaryDirectory(prefix="sa-llm-vendors-")
        self.old_key = os.environ.get("SUPER_AGENT_LLM_API_KEY")
        os.environ["SUPER_AGENT_LLM_API_KEY"] = "sk-test-vendor-key-999"

    def tearDown(self):
        if self.old_key is None:
            os.environ.pop("SUPER_AGENT_LLM_API_KEY", None)
        else:
            os.environ["SUPER_AGENT_LLM_API_KEY"] = self.old_key
        self.mock.close()
        self.temp.cleanup()

    def test_openai_compatible_base_url_auto_complete_reasoning_400_retry_and_think_strip(self):
        self.mock.reject_response_format_once = True
        cfg = Config(
            step_delay=0,
            evaluator_mode="model_gateway",
            evaluator_provider="openai_compatible",
            # Provide base /v1 URL without /chat/completions to test auto-completion
            evaluator_endpoint=f"{self.mock.base_url}/v1",
            evaluator_model="deepseek-reasoner",
            evaluator_fallback_to_rules=False,
        )
        app = Application(Path(self.temp.name) / "openai", cfg)
        try:
            res = app.engine.receive({
                "source": "manual",
                "external_id": "llm-oa-1",
                "repository": "example/demo",
                "actor": "local-user",
                "kind": "issue",
                "text": "Export fails on empty CSV",
                "addressed": False,
            })
            self.assertEqual(res["decision"], "accepted")
            self.assertIn("DeepSeek", res["reason"])
            # First request hit 400 on response_format; second retried without it and succeeded
            self.assertEqual(len(self.mock.requests), 2)
            self.assertIn("response_format", self.mock.requests[0]["body"])
            self.assertNotIn("response_format", self.mock.requests[1]["body"])
            self.assertEqual(self.mock.requests[1]["headers"]["authorization"], "Bearer sk-test-vendor-key-999")
        finally:
            app.close()

    def test_anthropic_messages_api_and_dry_run_endpoint(self):
        cfg = Config(
            step_delay=0,
            evaluator_mode="model_gateway",
            evaluator_provider="anthropic",
            evaluator_endpoint=self.mock.base_url,
            evaluator_model="claude-sonnet-4-5",
            evaluator_fallback_to_rules=False,
        )
        app = Application(Path(self.temp.name) / "anthropic", cfg)
        token = "test-eval-probe-token-0123456"
        server = make_server(app, 0, token=token)
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        srv_thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/evaluator/test",
                    body=json.dumps({"text": "App crashes on startup", "addressed": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Super-Agent-Token": token},
                )
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read())
            finally:
                conn.close()

            self.assertTrue(body["dry_run"])
            self.assertEqual(body["decision"], "clarify")
            self.assertIn("Windows", body["clarification_prompt"])
            # Dry-run probe must NOT write events or tasks to DB
            self.assertEqual(app.store.events(), [])
            self.assertEqual(app.store.tasks(), [])

            req = self.mock.requests[-1]
            self.assertEqual(req["path"], "/v1/messages")
            self.assertEqual(req["headers"]["x-api-key"], "sk-test-vendor-key-999")
            self.assertEqual(req["headers"]["anthropic-version"], "2023-06-01")
        finally:
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=5)
            app.close()

    def test_gemini_generate_content_api(self):
        cfg = Config(
            step_delay=0,
            evaluator_mode="model_gateway",
            evaluator_provider="gemini",
            evaluator_endpoint=self.mock.base_url,
            evaluator_model="gemini-2.5-flash",
            evaluator_fallback_to_rules=False,
        )
        app = Application(Path(self.temp.name) / "gemini", cfg)
        try:
            res = app.engine.receive({
                "source": "manual",
                "external_id": "llm-gem-1",
                "repository": "example/demo",
                "actor": "local-user",
                "kind": "comment",
                "text": "Good morning everyone!",
                "addressed": False,
            })
            self.assertEqual(res["decision"], "ignored")
            self.assertIsNone(res["task_id"])
            req = self.mock.requests[-1]
            self.assertEqual(req["path"], "/v1beta/models/gemini-2.5-flash:generateContent")
            self.assertEqual(req["headers"]["x-goog-api-key"], "sk-test-vendor-key-999")
            self.assertEqual(req["body"]["generationConfig"]["responseMimeType"], "application/json")
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
