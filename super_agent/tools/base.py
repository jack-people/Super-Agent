"""Tool interface declarations and argument schema validation."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Protocol

from .context import ToolContext
from .result import INVALID_ARGUMENTS, ToolResult

TOOL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")
_ALLOWED_JSON_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
_WRITE_PERMISSIONS = frozenset({"workspace.write", "workspace.delete", "commands.run"})


class BaseTool(Protocol):
    name: str
    description: str
    parameters: dict
    required_permissions: frozenset[str]
    timeout_seconds: float
    max_output_chars: int
    read_only: bool

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult: ...
    def get_schema(self) -> dict: ...


class ToolBase:
    """Convenience base class implementing OpenAI-compatible schema generation."""

    name: str = ""
    description: str = ""
    parameters: dict = {}
    required_permissions: frozenset[str] = frozenset()
    timeout_seconds: float = 30.0
    max_output_chars: int = 6000
    read_only: bool = True
    # Capability declarations (S2). None means "unclassified": callers must
    # conservatively wait for the main sandbox and keep the original
    # authorization checks.
    requires_sandbox: bool | None = None
    has_side_effects: bool | None = None

    def execute(self, context: ToolContext, arguments: dict) -> ToolResult:  # pragma: no cover - abstract
        raise NotImplementedError

    def get_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _validate_schema_node(node, path: str) -> str | None:
    if not isinstance(node, dict):
        return f"{path} must be an object"
    node_type = node.get("type")
    if node_type not in _ALLOWED_JSON_TYPES:
        return f"{path} has invalid or missing type"
    if node_type == "string":
        for key in ("minLength", "maxLength"):
            value = node.get(key)
            if value is not None and (type(value) is not int or value < 0):
                return f"{path}.{key} must be a nonnegative integer"
        if "minLength" in node and "maxLength" in node and node["minLength"] > node["maxLength"]:
            return f"{path} minLength exceeds maxLength"
    if node_type in ("integer", "number"):
        for key in ("minimum", "maximum"):
            value = node.get(key)
            if value is not None and (type(value) is bool or not isinstance(value, (int, float)) or math.isnan(value)):
                return f"{path}.{key} must be a finite number"
        if "minimum" in node and "maximum" in node and node["minimum"] > node["maximum"]:
            return f"{path} minimum exceeds maximum"
    if node_type == "array":
        for key in ("minItems", "maxItems"):
            value = node.get(key)
            if value is not None and (type(value) is not int or value < 0):
                return f"{path}.{key} must be a nonnegative integer"
        if "items" in node:
            error = _validate_schema_node(node["items"], f"{path}.items")
            if error:
                return error
    if "enum" in node:
        enum = node["enum"]
        if not isinstance(enum, list) or not enum:
            return f"{path}.enum must be a non-empty list"
    return None


def validate_parameters_schema(parameters: dict) -> str | None:
    if not isinstance(parameters, dict):
        return "parameters must be an object"
    if parameters.get("type") != "object":
        return "parameters.type must be 'object'"
    properties = parameters.get("properties")
    if not isinstance(properties, dict):
        return "parameters.properties must be an object"
    required = parameters.get("required", [])
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        return "parameters.required must be a list of strings"
    for name in required:
        if name not in properties:
            return f"required parameter {name!r} is not declared in properties"
    for name, schema in properties.items():
        if not isinstance(name, str) or not name:
            return "parameter names must be non-empty strings"
        error = _validate_schema_node(schema, f"parameters.properties.{name}")
        if error:
            return error
    return None


def validate_tool_declaration(tool: object) -> str | None:
    name = getattr(tool, "name", None)
    if not isinstance(name, str) or not TOOL_NAME_RE.match(name):
        return "tool name must match ^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$"
    description = getattr(tool, "description", None)
    if not isinstance(description, str) or not description.strip():
        return "tool description must be a non-empty string"
    required_permissions = getattr(tool, "required_permissions", None)
    if not isinstance(required_permissions, frozenset):
        return "required_permissions must be declared as a frozenset"
    from ..domain.mandates import KNOWN_PERMISSIONS

    if not required_permissions:
        return "tool must declare at least one required permission"
    unknown = sorted(p for p in required_permissions if p not in KNOWN_PERMISSIONS)
    if unknown:
        return f"tool declares unknown permissions: {', '.join(unknown)}"
    timeout = getattr(tool, "timeout_seconds", None)
    if type(timeout) is bool or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        return "timeout_seconds must be a positive finite number"
    max_output = getattr(tool, "max_output_chars", None)
    if type(max_output) is not int or max_output <= 0:
        return "max_output_chars must be a positive integer"
    read_only = getattr(tool, "read_only", None)
    if type(read_only) is not bool:
        return "read_only must be boolean"
    if read_only and (required_permissions & _WRITE_PERMISSIONS):
        return "read_only tool must not require write permissions"
    schema_error = validate_parameters_schema(getattr(tool, "parameters", None))
    if schema_error:
        return schema_error
    if not callable(getattr(tool, "execute", None)):
        return "tool must implement execute(context, arguments)"
    if not callable(getattr(tool, "get_schema", None)):
        return "tool must implement get_schema()"
    return None


def validate_arguments(parameters: dict, arguments: object) -> str | None:
    """Validate tool arguments against the declared JSON schema.

    Unknown properties are ignored for forward compatibility; declared types,
    required fields, bounds, enums and array items are enforced.
    """
    if not isinstance(arguments, dict):
        return "arguments must be a JSON object"
    properties = parameters.get("properties", {})
    required = parameters.get("required", [])
    for name in required:
        if name not in arguments:
            return f"missing required argument: {name}"
    for name, value in arguments.items():
        if name not in properties:
            continue
        error = _validate_value(properties[name], value, name)
        if error:
            return error
    return None


def _validate_value(schema: dict, value, name: str) -> str | None:
    node_type = schema.get("type")
    if node_type == "string":
        if not isinstance(value, str):
            return f"argument {name} must be a string"
        if "minLength" in schema and len(value) < schema["minLength"]:
            return f"argument {name} is shorter than {schema['minLength']} characters"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"argument {name} is longer than {schema['maxLength']} characters"
    elif node_type == "integer":
        if type(value) is not int:
            return f"argument {name} must be an integer"
        if "minimum" in schema and value < schema["minimum"]:
            return f"argument {name} must be >= {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"argument {name} must be <= {schema['maximum']}"
    elif node_type == "number":
        if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value):
            return f"argument {name} must be a finite number"
        if "minimum" in schema and value < schema["minimum"]:
            return f"argument {name} must be >= {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"argument {name} must be <= {schema['maximum']}"
    elif node_type == "boolean":
        if type(value) is not bool:
            return f"argument {name} must be a boolean"
    elif node_type == "array":
        if not isinstance(value, list):
            return f"argument {name} must be an array"
        if "minItems" in schema and len(value) < schema["minItems"]:
            return f"argument {name} must have at least {schema['minItems']} items"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"argument {name} must have at most {schema['maxItems']} items"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                error = _validate_value(item_schema, item, f"{name}[{index}]")
                if error:
                    return error
    elif node_type == "object":
        if not isinstance(value, dict):
            return f"argument {name} must be an object"
    elif node_type == "null":
        if value is not None:
            return f"argument {name} must be null"
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return f"argument {name} must be one of {enum}"
    return None


def invalid_arguments(message: str) -> ToolResult:
    return ToolResult.failure(INVALID_ARGUMENTS, message)


@dataclass(frozen=True)
class ToolCapabilities:
    requires_sandbox: bool
    has_side_effects: bool
    classified: bool


def tool_capabilities(tool: object) -> ToolCapabilities:
    """Resolve a tool's declared sandbox/side-effect capabilities.

    Tools that do not declare both flags are treated conservatively: they wait
    for the main sandbox before dispatch and keep the original authorization
    check. Missing tools are treated the same way.
    """
    if tool is None:
        return ToolCapabilities(requires_sandbox=True, has_side_effects=True, classified=False)
    requires = getattr(tool, "requires_sandbox", None)
    side_effects = getattr(tool, "has_side_effects", None)
    requires_ok = type(requires) is bool
    side_ok = type(side_effects) is bool
    return ToolCapabilities(
        requires_sandbox=requires if requires_ok else True,
        has_side_effects=side_effects if side_ok else True,
        classified=requires_ok and side_ok,
    )
