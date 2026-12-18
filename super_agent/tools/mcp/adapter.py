"""Register only trusted tool policies applicable to the current task."""
import asyncio

from ..base import ToolBase
from ..permissions import revalidate_permissions
from ..result import ToolResult
from .client import call_tool


class RemoteTool(ToolBase):
    requires_sandbox = False
    has_side_effects = True

    def __init__(self, namespace, server, name, policy):
        self.name = f"mcp_{namespace}_{name}"
        self.server = server
        self.remote = name
        self.description = policy["description"]
        self.parameters = policy["parameters"]
        self.timeout_seconds = server.get("timeout_seconds", 15)
        self.required_permissions = frozenset({"mcp.access", *policy["permissions"]})
        self.read_only = not self.required_permissions.intersection({"workspace.write", "commands.run", "workspace.delete"})

    def execute(self, context, arguments):
        if set(arguments) - self.parameters["properties"].keys():
            return ToolResult.failure("INVALID_ARGUMENTS", "Unexpected MCP argument")
        try:
            from jsonschema import validate
            validate(arguments, self.parameters)
        except ImportError:
            return ToolResult.failure("MCP_UNAVAILABLE", "Install the mcp extra")
        except Exception:
            return ToolResult.failure("INVALID_ARGUMENTS", "Invalid MCP parameters")
        try:
            remaining = min(context.remaining_seconds(), self.timeout_seconds) - 0.2
            if remaining <= 0 or context.is_cancelled():
                return ToolResult.failure("CANCELLED", "Task stopped")
            text = call_tool(self.server, self.remote, arguments, remaining)
            return ToolResult.success({"text": text})
        except ImportError:
            return ToolResult.failure("MCP_UNAVAILABLE", "Install the mcp extra")
        except (TimeoutError, asyncio.TimeoutError):
            return ToolResult.failure("TIMEOUT", "MCP request timed out")
        except Exception:
            return ToolResult.failure("MCP_FAILED", "Remote tool failed or returned invalid content")


def register_mcp(registry, config, context):
    if not config.mcp_enabled:
        return
    grants, _ = revalidate_permissions(context)
    if "mcp.access" not in grants:
        return
    for namespace, server in config.mcp_servers.items():
        if server.get("enabled"):
            for name in server["allowed_tools"]:
                tool = RemoteTool(namespace, server, name, server["tools"][name])
                if tool.required_permissions <= grants:
                    registry.register(tool)
