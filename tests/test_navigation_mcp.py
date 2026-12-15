"""Navigation and opt-in MCP tests without external model calls."""
from dataclasses import replace
from importlib.util import find_spec
import sys
import unittest
from unittest.mock import patch

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.tools import create_tool_registry, serialize_for_model
from super_agent.tools.mcp.adapter import register_mcp
from tests.tool_test_support import context_for, setup_sandbox


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.client, self.sid, files = setup_sandbox({
            "src/a.py": "class Alpha:\n    def hello(self, x: int): pass\n",
            "src/b.py": "async def start(): pass\n", "bad.py": "def !",
            "node_modules/skip.py": "def hello(): pass", "script.ts": "function greet() {}"})
        self.addCleanup(self.client.close)
        self.ctx = context_for(self.client, self.sid, baseline=files)
        self.registry = create_tool_registry()

    def invoke(self, tool, **args):
        return self.registry.execute(tool, args, self.ctx)

    def test_symbol_changes_and_skips(self):
        data = self.invoke("find_symbol", name="hello").data
        self.assertEqual([(x["path"], x["line"]) for x in data["symbols"]], [("src/a.py", 2)])
        self.assertIn("Alpha.hello", data["symbols"][0]["signature"])
        self.assertIn(["bad.py", "SyntaxError"], data["skipped"])
        self.assertTrue(self.invoke("find_symbol", name="hello").data["symbols"])
        self.client.upload_files(self.sid, {"src/a.py": b"def changed(): pass"})
        self.assertFalse(self.invoke("find_symbol", name="hello").data["symbols"])
        self.assertEqual(self.invoke("list_symbols", path="src/a.py").data["symbols"][0]["name"], "changed")
        self.assertFalse(self.invoke("list_symbols", path="../x").ok)

    def test_rank_budget_and_permissions(self):
        result = self.invoke("repo_map", query="start", max_tokens=512)
        self.assertEqual(result.data["symbols"][0]["name"], "start")
        self.assertLessEqual(len(serialize_for_model(result).encode()), 512)
        self.assertFalse(self.registry.execute("repo_map", {}, replace(self.ctx, permissions=frozenset())).ok)

    def test_optional_type_script(self):
        data = self.invoke("list_symbols", path="script.ts").data
        if data["skipped"]:
            self.assertIn("unavailable", data["skipped"][0][1])
        else:
            self.assertEqual(data["symbols"][0]["name"], "greet")

    def test_search_parity(self):
        from super_agent.tools.builtin.search import _SEARCH_SCRIPT
        for script in (_SEARCH_SCRIPT, _SEARCH_SCRIPT.replace('shutil.which("rg")', 'None')):
            with patch("super_agent.tools.builtin.search._SEARCH_SCRIPT", script):
                self.ctx.invalidate()
                found = self.invoke("search_text", query="HELLO", path="src", file_pattern="*.py")
                self.assertEqual([row["line"] for row in found.data["matches"]], [2])


def settings():
    return {"docs": {"enabled": True, "command": sys.executable, "timeout_seconds": 10,
            "allowed_tools": ["lookup"], "tools": {"lookup": {
                "permissions": ["workspace.read"], "description": "Lookup a test value",
                "parameters": {"type": "object", "properties": {"value": {"type": "string"}},
                               "required": ["value"]}}}}}


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.ctx = context_for(None, "mock", permissions=("mcp.access", "workspace.read"))
        self.registry = create_tool_registry()
        self.config = Config(mcp_enabled=True, mcp_servers=settings())

    def test_opt_in_and_scope(self):
        register_mcp(self.registry, Config(), self.ctx)
        register_mcp(self.registry, self.config, replace(self.ctx, permissions=frozenset({"workspace.read"})))
        self.assertIsNone(self.registry.get_tool("mcp_docs_lookup"))
        servers = settings()
        servers["docs"]["allowed_tools"].append("unknown")
        with self.assertRaises(UserError):
            Config(mcp_enabled=True, mcp_servers=servers)

    @unittest.skipUnless(find_spec("jsonschema"), "optional MCP schema validator")
    def test_failure_isolation_and_revocation(self):
        register_mcp(self.registry, self.config, self.ctx)
        with patch("super_agent.tools.mcp.adapter.call_tool", side_effect=[TimeoutError(), RuntimeError("private"), "ok"]) as fn:
            for code in ("TIMEOUT", "MCP_FAILED", "OK"):
                out = self.registry.execute("mcp_docs_lookup", {"value": "a"}, self.ctx)
                self.assertEqual(out.code, code)
                self.assertNotIn("private", serialize_for_model(out))
            denied = replace(self.ctx, permissions=frozenset({"workspace.read"}))
            self.assertFalse(self.registry.execute("mcp_docs_lookup", {"value":"x"}, denied).ok)
            self.assertFalse(self.registry.execute("mcp_docs_lookup", {"value":"x", "extra":1}, self.ctx).ok)
            self.assertEqual(fn.call_count, 3)

    @unittest.skipUnless(find_spec("mcp") and find_spec("jsonschema"), "optional MCP SDK")
    def test_local_stdio(self):
        servers = settings()
        servers["docs"]["args"] = ["-B", "-c", """from mcp.server.fastmcp import FastMCP
server = FastMCP('demo')
@server.tool()
def lookup(value: str) -> str:
    return 'reply:' + value
server.run(transport='stdio')
"""]
        servers["docs"]["timeout_seconds"] = 30
        register_mcp(self.registry, Config(mcp_enabled=True, mcp_servers=servers), self.ctx)
        result = self.registry.execute("mcp_docs_lookup", {"value":"hello"}, self.ctx)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.data["text"], "reply:hello")
