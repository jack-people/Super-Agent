"""Local mock OpenAI-compatible endpoint for verifying aider inside OpenSandbox.

It returns an aider *diff*-format edit that creates/overwrites a target file,
so we can prove the full mechanism (aider -> OpenAI-compatible API -> real file
edit -> download_changes) without a real model API key.

This is a verification utility only. It is NOT part of the production runtime.

Usage:
    python scripts/mock_openai_server.py --port 8099

The mock serves POST /v1/chat/completions and GET /health. It ignores auth.
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The edit aider is asked to apply: overwrite an existing file that was
# explicitly added to the chat. This mirrors a real task (modify source code).
TARGET_FILE = "seed.txt"
TARGET_CONTENT = "aider wrote this file inside the sandbox"

# aider 0.86.2 'diff' format uses a standard unified-diff patch.
DIFF_REPLY = (
    "*** Begin Patch\n"
    f"*** Update File: {TARGET_FILE}\n"
    "@@\n"
    "-aider should create aider_proof.txt\n"
    f"+{TARGET_CONTENT}\n"
    "*** End Patch\n"
)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence access logs
        pass

    def _send(self, code: int, obj: dict):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", ""):
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}
        # Diagnostics: log request shape (stream flag and model) to stderr.
        import sys as _sys
        print(
            f"[mock] model={payload.get('model')!r} stream={payload.get('stream')!r} "
            f"n_msg={len(payload.get('messages', []))}",
            file=_sys.stderr, flush=True,
        )
        model = payload.get("model", "mock")
        if payload.get("stream"):
            # aider/litellm requests streaming: emit OpenAI SSE chunks.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def chunk(obj):
                line = f"data: {json.dumps(obj)}\n\n".encode("utf-8")
                self.wfile.write(line)
                self.wfile.flush()

            base = {
                "id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": 0,
                "model": model,
            }
            chunk({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            # Emit the whole diff as one delta: splitting can break aider's
            # line-oriented diff parser at chunk boundaries.
            chunk({**base, "choices": [{"index": 0, "delta": {"content": DIFF_REPLY}, "finish_reason": None}]})
            chunk({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        # Non-streaming response shape.
        self._send(200, {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": DIFF_REPLY},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"mock OpenAI endpoint on http://{args.host}:{args.port}/v1", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
