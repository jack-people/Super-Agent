"""Trusted, local MCP bindings. Do not accept server definitions from tasks."""
from pathlib import Path
import re

from ...domain.errors import UserError
from ...domain.mandates import KNOWN_PERMISSIONS
from ..base import validate_parameters_schema


def validate_servers(enabled, servers):
    if type(enabled) is not bool or not isinstance(servers, dict) or len(servers) > 16:
        raise UserError("Invalid mcp_enabled or mcp_servers")
    for name, spec in servers.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,19}", name) or not isinstance(spec, dict):
            raise UserError("Invalid MCP server name or definition")
        if set(spec) - {"enabled", "transport", "command", "args", "allowed_tools", "tools",
                        "timeout_seconds", "env_names"}:
            raise UserError("Unknown MCP server setting")
        if type(spec.get("enabled", False)) is not bool or spec.get("transport", "stdio") != "stdio":
            raise UserError("Only explicitly enabled stdio MCP servers are supported")
        if not spec.get("enabled"):
            continue
        command = spec.get("command")
        if not isinstance(command, str) or not Path(command).is_absolute():
            raise UserError("MCP requires an absolute trusted executable path")
        timeout = spec.get("timeout_seconds", 15)
        if type(timeout) is not int or not 1 <= timeout <= 60:
            raise UserError("Invalid MCP timeout")
        for key in ("args", "env_names", "allowed_tools"):
            values = spec.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) and v and "\x00" not in v for v in values):
                raise UserError("Invalid MCP list")
        if any(not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", v) for v in spec.get("env_names", [])):
            raise UserError("Only environment variable names are allowed")
        allowed = spec.get("allowed_tools", [])
        tools = spec.get("tools")
        if not allowed or len(set(allowed)) != len(allowed) or not isinstance(tools, dict) or set(tools) != set(allowed):
            raise UserError("Each allowed MCP tool requires one local policy")
        for remote, policy in tools.items():
            if not re.fullmatch("[A-Za-z_][A-Za-z0-9_-]{0,36}", remote) or not isinstance(policy, dict):
                raise UserError("Invalid MCP tool")
            grants = policy.get("permissions")
            if not isinstance(grants, list) or not grants or not all(p in KNOWN_PERMISSIONS for p in grants):
                raise UserError("Missing or invalid MCP tool permissions")
            if validate_parameters_schema(policy.get("parameters")):
                raise UserError("Invalid MCP parameter schema")
            if not isinstance(policy.get("description"), str) or not policy["description"].strip():
                raise UserError("MCP description required")
