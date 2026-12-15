"""Batch 01: Tool interface, registry validation, dispatcher and loop integration."""
from __future__ import annotations

import io
import json
import logging
import time
import unittest

from super_agent.runtime.model_worker import run_tool_loop
from super_agent.tools import (
    BaseTool,
    ToolBase,
    ToolDispatcher,
    ToolRegistry,
    ToolResult,
    create_tool_registry,
    serialize_for_model,
)
from super_agent.tools.base import validate_parameters_schema
from super_agent.tools.registry import ToolRegistrationError
from super_agent.tools.result import (
    CANCELLED,
    INTERNAL_ERROR,
    INVALID_ARGUMENTS,
    PERMISSION_DENIED,
    TIMEOUT,
    TOOL_NOT_FOUND,
)
from tests.tool_test_support import LocalSandboxClient, context_for, setup_sandbox


class EchoTool(ToolBase):
    name = "echo_test"
    description = "Echo text back (test-only tool)."
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "minLength": 1, "maxLength": 20},
            "count": {"type": "integer", "minimum": 1, "maximum": 3},
            "flag": {"type": "boolean"},
            "items": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
        },
        "required": ["text"],
    }
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 5.0
    max_output_chars = 2_000
    read_only = True

    def execute(self, context, arguments):
        return ToolResult.success({"echo": arguments["text"], "count": arguments.get("count", 1)})


class SleepTool(ToolBase):
    name = "sleep_test"
    description = "Sleep for a while."
    parameters = {"type": "object", "properties": {}, "required": []}
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 0.05
    max_output_chars = 1_000
    read_only = True

    def execute(self, context, arguments):
        time.sleep(0.5)
        return ToolResult.success({"done": True})


class HugeTool(ToolBase):
    name = "huge_test"
    description = "Return an oversized payload."
    parameters = {"type": "object", "properties": {}, "required": []}
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 5.0
    max_output_chars = 300
    read_only = True

    def execute(self, context, arguments):
        return ToolResult.success({"content": "x" * 5_000, "lines": ["y" * 100] * 20})


class BoomTool(ToolBase):
    name = "boom_test"
    description = "Raise an exception."
    parameters = {"type": "object", "properties": {}, "required": []}
    required_permissions = frozenset({"workspace.read"})
    timeout_seconds = 5.0
    max_output_chars = 1_000
    read_only = True

    def execute(self, context, arguments):
        raise RuntimeError("sensitive detail should not leak as traceback")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.client, self.sid, self.baseline = setup_sandbox({"app.py": "x = 1\n"})
        self.addCleanup(self.client.close)
        self.ctx = context_for(self.client, self.sid, baseline=self.baseline)
        from super_agent.tools.builtin.artifacts import close_artifacts
        self.addCleanup(close_artifacts, self.ctx)

    def test_register_get_list_unregister(self):
        registry = ToolRegistry()
        tool = EchoTool()
        registry.register(tool)
        self.assertIs(registry.get_tool("echo_test"), tool)
        self.assertEqual([t.name for t in registry.list_tools()], ["echo_test"])
        self.assertEqual(registry.get_tool_schemas(self.ctx)[0]["function"]["name"], "echo_test")
        registry.unregister("echo_test")
        self.assertIsNone(registry.get_tool("echo_test"))
        with self.assertRaises(KeyError):
            registry.unregister("echo_test")

    def test_duplicate_registration_is_rejected(self):
        registry = ToolRegistry()
        registry.register(EchoTool())
        with self.assertRaises(ToolRegistrationError):
            registry.register(EchoTool())

    def test_invalid_declarations_are_rejected(self):
        cases = []
        bad_name = EchoTool()
        bad_name.name = "bad name!"
        cases.append(bad_name)
        no_perms = EchoTool()
        no_perms.name = "no_perms"
        no_perms.required_permissions = None  # type: ignore[assignment]
        cases.append(no_perms)
        empty_perms = EchoTool()
        empty_perms.name = "empty_perms"
        empty_perms.required_permissions = frozenset()
        cases.append(empty_perms)
        unknown_perm = EchoTool()
        unknown_perm.name = "unknown_perm"
        unknown_perm.required_permissions = frozenset({"admin.root"})
        cases.append(unknown_perm)
        bad_schema = EchoTool()
        bad_schema.name = "bad_schema"
        bad_schema.parameters = {"type": "array", "properties": {}}
        cases.append(bad_schema)
        missing_required = EchoTool()
        missing_required.name = "missing_required"
        missing_required.parameters = {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["b"],
        }
        cases.append(missing_required)
        bad_prop_type = EchoTool()
        bad_prop_type.name = "bad_prop_type"
        bad_prop_type.parameters = {"type": "object", "properties": {"a": {"type": "blob"}}, "required": []}
        cases.append(bad_prop_type)
        read_only_write = EchoTool()
        read_only_write.name = "read_only_write"
        read_only_write.required_permissions = frozenset({"workspace.write"})
        read_only_write.read_only = True
        cases.append(read_only_write)
        bad_timeout = EchoTool()
        bad_timeout.name = "bad_timeout"
        bad_timeout.timeout_seconds = 0
        cases.append(bad_timeout)
        for tool in cases:
            with self.subTest(tool=getattr(tool, "name", "?")), self.assertRaises(ToolRegistrationError):
                ToolRegistry().register(tool)

    def test_parameter_schema_validation_helpers(self):
        self.assertIsNone(validate_parameters_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": []}))
        self.assertIsNotNone(validate_parameters_schema({"type": "object", "properties": {"a": {"type": "string", "minLength": 5, "maxLength": 2}}}))
        self.assertIsNotNone(validate_parameters_schema({"type": "object", "properties": {"a": {"type": "integer", "minimum": 5, "maximum": 2}}}))

    def test_unknown_tool_and_argument_validation(self):
        registry = create_tool_registry()
        res = registry.execute("does_not_exist", {}, self.ctx)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, TOOL_NOT_FOUND)
        missing = registry.execute("read_file", {}, self.ctx)
        self.assertEqual(missing.code, INVALID_ARGUMENTS)
        self.assertIn("path", missing.message)
        wrong_type = registry.execute("read_file", {"path": "app.py", "offset": "zero"}, self.ctx)
        self.assertEqual(wrong_type.code, INVALID_ARGUMENTS)
        bool_as_int = registry.execute("read_file", {"path": "app.py", "limit": True}, self.ctx)
        self.assertEqual(bool_as_int.code, INVALID_ARGUMENTS)
        out_of_range = registry.execute("read_file", {"path": "app.py", "limit": 401}, self.ctx)
        self.assertEqual(out_of_range.code, INVALID_ARGUMENTS)
        negative = registry.execute("read_file", {"path": "app.py", "offset": -1}, self.ctx)
        self.assertEqual(negative.code, INVALID_ARGUMENTS)
        not_object = registry.execute("read_file", ["app.py"], self.ctx)  # type: ignore[arg-type]
        self.assertEqual(not_object.code, INVALID_ARGUMENTS)

    def test_custom_tool_registers_without_changing_agent_loop(self):
        registry = ToolRegistry()
        registry.register(EchoTool())
        tools = registry.get_tool_schemas(self.ctx)
        self.assertEqual(len(tools), 1)

        class FakeChat:
            model = "fake"

            def __init__(self):
                self.replies = [
                    {
                        "content": "",
                        "tool_calls": [{"id": "call_1", "name": "echo_test", "arguments": json.dumps({"text": "hi"})}],
                        "finish_reason": "tool_calls",
                        "prompt_tokens": 5,
                        "completion_tokens": 2,
                    },
                    {"content": "done", "tool_calls": [], "finish_reason": "stop", "prompt_tokens": 5, "completion_tokens": 2},
                ]
                self.requests = []

            def complete(self, messages, tools=None):
                self.requests.append({"messages": json.loads(json.dumps(messages)), "tools": json.loads(json.dumps(tools))})
                return self.replies.pop(0)

        chat = FakeChat()
        result = run_tool_loop(
            client=chat,
            system_prompt="sys",
            user_prompt="use echo",
            tools=tools,
            execute_tool=lambda name, args: serialize_for_model(registry.execute(name, args, self.ctx)),
            max_steps=4,
            deadline=time.monotonic() + 30,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["tool_calls"], 1)
        self.assertEqual(result["final_text"], "done")
        self.assertEqual(chat.requests[0]["tools"][0]["function"]["name"], "echo_test")
        tool_messages = [m for m in chat.requests[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_1")
        self.assertEqual(json.loads(tool_messages[0]["content"]), {"ok": True, "echo": "hi", "count": 1})

    def test_dynamic_schema_filtering_by_permissions(self):
        registry = create_tool_registry()
        readonly = context_for(self.client, self.sid, permissions=("workspace.read",), baseline=self.baseline)
        readonly_names = [s["function"]["name"] for s in registry.get_tool_schemas(readonly)]
        self.assertEqual(readonly_names, ["list_files", "read_file", "search_text", "get_diff", "read_artifact", "find_symbol", "list_symbols", "repo_map"])
        writer = context_for(self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline)
        writer_names = [s["function"]["name"] for s in registry.get_tool_schemas(writer)]
        self.assertEqual(writer_names, ["list_files", "read_file", "search_text", "write_file", "edit_file", "get_diff", "apply_patch", "read_artifact", "find_symbol", "list_symbols", "repo_map"])
        full = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write", "commands.run"), baseline=self.baseline
        )
        full_names = [s["function"]["name"] for s in registry.get_tool_schemas(full)]
        self.assertIn("run_command", full_names)
        # commands.run without workspace.write is not enough to expose run_command
        odd = context_for(self.client, self.sid, permissions=("workspace.read", "commands.run"), baseline=self.baseline)
        self.assertNotIn("run_command", [s["function"]["name"] for s in registry.get_tool_schemas(odd)])
        self.assertEqual(registry.execute("run_command", {"argv": ["python3", "-c", "print(1)"]}, odd).code, PERMISSION_DENIED)

    def test_dispatcher_timeout_cancellation_exception_and_output_bound(self):
        registry = ToolRegistry()
        registry.register(SleepTool())
        registry.register(HugeTool())
        registry.register(BoomTool())
        res = registry.execute("sleep_test", {}, self.ctx)
        self.assertEqual(res.code, TIMEOUT)
        self.assertFalse(res.ok)

        cancelled_ctx = context_for(self.client, self.sid, baseline=self.baseline, cancelled=lambda: True)
        self.assertEqual(registry.execute("huge_test", {}, cancelled_ctx).code, CANCELLED)

        boom = registry.execute("boom_test", {}, self.ctx)
        self.assertEqual(boom.code, INTERNAL_ERROR)
        self.assertIn("RuntimeError", boom.message)

        huge = registry.execute("huge_test", {}, self.ctx)
        self.assertTrue(huge.ok)
        self.assertTrue(huge.truncated)
        serialized = serialize_for_model(huge)
        self.assertLessEqual(len(serialized), 300)
        parsed = json.loads(serialized)
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["truncated"])

    def test_dispatcher_timeout_is_limited_by_remaining_task_time(self):
        class LongTool(ToolBase):
            name = "long_test"
            description = "Long timeout tool."
            parameters = {"type": "object", "properties": {}, "required": []}
            required_permissions = frozenset({"workspace.read"})
            timeout_seconds = 30.0
            max_output_chars = 100
            read_only = True

            def execute(self, context, arguments):
                time.sleep(0.4)
                return ToolResult.success({"done": True})

        registry = ToolRegistry()
        registry.register(LongTool())
        short = context_for(self.client, self.sid, baseline=self.baseline, deadline_in=0.05)
        result = registry.execute("long_test", {}, short)
        self.assertEqual(result.code, TIMEOUT)
        expired = context_for(self.client, self.sid, baseline=self.baseline, deadline_in=-1.0)
        self.assertEqual(registry.execute("long_test", {}, expired).code, TIMEOUT)

    def test_dispatcher_logs_only_metadata(self):
        stream = io.StringIO()
        logger = logging.getLogger("sa.test.dispatcher.audit")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            dispatcher = ToolDispatcher(logger=logger)
            registry = ToolRegistry(dispatcher=dispatcher)
            registry.register(EchoTool())
            res = registry.execute("echo_test", {"text": "SECRET-CONTENT"}, self.ctx)
            self.assertTrue(res.ok)
        finally:
            logger.removeHandler(handler)
        log_text = stream.getvalue()
        self.assertIn("tool=echo_test", log_text)
        self.assertIn("task=task-tools", log_text)
        self.assertIn("code=OK", log_text)
        self.assertIn("output_chars=", log_text)
        self.assertNotIn("SECRET-CONTENT", log_text)
        self.assertEqual(dispatcher.audit[-1]["tool"], "echo_test")
        self.assertEqual(dispatcher.audit[-1]["task_id"], "task-tools")
        self.assertNotIn("SECRET-CONTENT", json.dumps(dispatcher.audit))


if __name__ == "__main__":
    unittest.main()
