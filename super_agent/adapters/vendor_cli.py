"""One isolated text turn, with structured tool requests handled by Super-Agent."""
import json
import time
import uuid

from . import cli_process, cli_registry
from .codex_cli import StructuredCliClient, _INSTRUCTIONS, _SCHEMA, _VERIFIER_INSTRUCTIONS, _VERIFIER_SCHEMA
from ..domain.errors import UserError
from ..infrastructure import capture


def launch(key, model, effort, body, schema, *, timeout, cancelled):
    argv = cli_registry.command(key)
    if not argv:
        raise UserError("未检测到所选 CLI，请在服务环境中安装。")
    if key == "acp":
        return cli_process.rpc(argv, model=model, prompt=body.decode(), timeout=timeout, cancelled=cancelled), {}
    argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    files = {}
    if key == "agy":
        policies = ["read_file", "write_file", "read_url", "execute_url", "command", "unsandboxed", "mcp"]
        settings = {"toolPermission": "strict", "permissions": {"deny": [k + "(*)" for k in policies]}}
        argv += ["--mode", "plan", "--sandbox", "--disable-slash-commands",
                 "--settings", json.dumps(settings), "--input-format", "stream-json",
                 "--output-format", "stream-json", "--json-schema", "reply.json"]
        files["reply.json"] = json.dumps(schema)
        body = (json.dumps({"event": "user", "message": {"content": body.decode()}},
                           ensure_ascii=False) + "\n").encode()
    elif key == "claude":
        argv += ["-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--disallowedTools", "mcp__*",
                 "--no-session-persistence", "--output-format", "json", "--json-schema", json.dumps(schema)]
    elif key == "copilot":
        argv += ["--no-ask-user", "--no-auto-update", "--disable-builtin-mcps",
                 "--available-tools=super_agent_no_native_tools", "--output-format=json"]
    elif key == "kimi":
        files["role.md"] = ("---\nname: super-agent-role\ndescription: External text model\ntools: []\n---\n"
                            "Reply with a single JSON object, using the supplied schema.")
        argv += ["--agent-file", "role.md", "-p", "--stdin", "--output-format", "stream-json"]
    elif key in ("qwen", "gemini"):
        argv += ["-p", "Return the requested JSON from stdin.", "--output-format", "json",
                 "--extensions", "none", "--allowed-mcp-server-names", "super_agent_no_mcp"]
        if key == "gemini":
            files["deny.toml"] = '[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n'
            argv += ["--policy", "deny.toml"]
        else:
            argv += ["--core-tools", "super_agent_no_native_tools"]
    else:
        raise UserError("不支持的 CLI。")
    code, out, err = cli_process.run(argv, body, timeout=timeout, cancelled=cancelled, files=files)
    if code:
        raise UserError(cli_registry.failure(err))
    return parse(key, out)


def parse(key, raw):
    """Extract only final replies. Never interpret a partial tool call or progress event."""
    if key in ("agy", "copilot", "kimi"):
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    else:
        decoded = json.loads(raw)
        events = decoded if key == "qwen" and isinstance(decoded, list) else [decoded]
    reply = None
    usage = {}
    for event in events:
        if key == "agy" and event.get("event") == "result":
            event = event["result"]
        kind = event.get("type", event.get("event", ""))
        if key == "agy" and event.get("step_update", {}).get("step_type") in (
                "tool_call", "command", "run_command", "read_file", "write_file", "mcp"):
            raise ValueError("unexpected native tool")
        if key == "qwen" and event.get("terminal_reason") not in (None, "completed"):
            raise ValueError("incomplete session")
        data = event.get("data") or event
        if (event.get("is_error") or event.get("error") or kind in ("session.error", "error")
                or event.get("status") in ("ERROR", "FAILED") or event.get("tool_calls")
                or kind.startswith(("tool.", "tool_")) or data.get("toolRequests")):
            raise ValueError("failed or native tool turn")
        if key == "copilot":
            if kind == "assistant.message":
                reply = data.get("content")
        elif key == "kimi":
            if event.get("role") == "assistant":
                reply = event.get("content")
        elif key == "agy":
            if (kind == "result" and not event.get("status")) or event.get("status") == "SUCCESS":
                reply = event.get("structured_output") or event.get("response") or event.get("result")
        elif key != "qwen" or kind in ("", "result"):
            reply = event.get("structured_output") or event.get("response") or event.get("result")
        tokens = event.get("usage") or data.get("usage") or data.get("tokenUsage") or {}
        stats = event.get("stats") or {}
        if stats.get("models"):
            values = [v["tokens"] for v in stats["models"].values()]
            tokens = dict(input_tokens=sum(v["prompt"] for v in values),
                          output_tokens=sum(v["candidates"] + v.get("thoughts", 0) for v in values))
        inputs = tokens.get("input_tokens", tokens.get("prompt_tokens", tokens.get("inputTokens")))
        outputs = tokens.get("output_tokens", tokens.get("completion_tokens", tokens.get("outputTokens")))
        if type(inputs) is int and type(outputs) is int and 0 < inputs < 2**53 and 0 <= outputs < 2**53:
            if key == "claude":
                inputs += tokens.get("cache_read_input_tokens", 0) + tokens.get("cache_creation_input_tokens", 0)
            usage = dict(prompt_tokens=inputs, completion_tokens=outputs)
    if not isinstance(reply, (dict, str)):
        raise ValueError("missing final reply")
    return reply, usage


class VendorClient(StructuredCliClient):
    endpoint = ""

    def __init__(self, key, model, *, max_tokens, timeout, effort="", cancelled=None, deadline=None, observe=None):
        self.provider = key
        self.model = self.model_name = model
        self.max_tokens = max_tokens
        self.timeout = timeout or 600
        self.effort = effort
        self.cancelled = cancelled
        self.deadline = deadline
        self.observe = observe

    def request_body(self, messages, tools, max_tokens=None, response_schema=None, verification=False):
        instructions = _VERIFIER_INSTRUCTIONS if verification else _INSTRUCTIONS
        if response_schema is not None:
            instructions = "Return exactly one JSON object matching the supplied schema. No local actions.\n"
        request = dict(messages=messages, output_token_budget=max_tokens or self.max_tokens,
                       schema=response_schema or (_VERIFIER_SCHEMA if verification else _SCHEMA))
        if not verification:
            request["tools"] = tools or []
        return (instructions + json.dumps(request, ensure_ascii=False, separators=(",", ":"))).encode()

    @capture.transport
    def complete(self, messages, tools=None, *, budget=None, retry=False, max_tokens=None, response_schema=None,
                 verification=False):
        from ..runtime.model_worker import InvalidToolArguments, ModelWorkerError
        if (verification and (tools or response_schema)) or (response_schema and tools):
            raise ValueError("conflicting role protocols")
        body = self.request_body(messages, tools, max_tokens, response_schema, verification)
        schema = response_schema or (_VERIFIER_SCHEMA if verification else _SCHEMA)
        manifest = dict(messages=messages, tools=tools or [], response_schema=schema, internal_prompt="unknown")
        timeout = min(self.timeout, self.deadline - time.monotonic() if self.deadline else self.timeout)
        if timeout <= 0 or self.cancelled and self.cancelled():
            raise ModelWorkerError("CLI 请求已取消或超时。")
        with capture.send(self, manifest, budget, request_bytes=len(body)) as attempt:
            reservation = attempt.reservation
            if budget and not reservation:
                reservation = budget.reserve(len(body), self.max_tokens)
            try:
                raw, usage = launch(self.provider, self.model, self.effort, body, schema,
                                    timeout=timeout, cancelled=self.cancelled)
                attempt.usage = usage
                if budget and usage:
                    budget.settle(reservation, usage)
                elif not budget and self.observe:
                    self.observe(usage)
                data = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(data, dict):
                    raise ValueError
                if response_schema is not None:
                    if not set(response_schema.get("required", [])).issubset(data):
                        raise ValueError
                    data = {"content": json.dumps(data, ensure_ascii=False), "tool_calls": []}
                if not isinstance(data.get("content"), str):
                    raise ValueError
                calls = data.get("tool_calls", []) if verification else data["tool_calls"]
                if not isinstance(calls, list) or len(calls) > 64 or (verification and calls):
                    raise ValueError
                allowed = {tool["function"]["name"] for tool in tools or []}
                for call in calls:
                    if not isinstance(call, dict) or call.get("name") not in allowed:
                        raise ModelWorkerError("CLI 请求了未提供的工具，整组操作均未执行。")
                    try:
                        arguments = json.loads(call["arguments"])
                        if not isinstance(arguments, dict):
                            raise ValueError
                    except (TypeError, ValueError, KeyError, RecursionError) as exc:
                        raise InvalidToolArguments(usage) from exc
                    call["id"] = "call_" + uuid.uuid4().hex
                attempt.data = data
                return dict(content=data["content"], tool_calls=calls, reasoning_content=None,
                            finish_reason="tool_calls" if calls else "stop", **usage)
            except UserError as exc:
                if self.cancelled and self.cancelled():
                    attempt.status = "cancelled"
                raise ModelWorkerError(str(exc)) from None
            except cli_registry._ERRORS:
                raise ModelWorkerError("CLI 回复不完整或格式不符，请检查版本及模型能力。") from None
