"""Unified tool result model and model-facing serialization.

Internal tools always return :class:`ToolResult`.  Only at the Agent Loop
boundary is a result flattened to a JSON string for the model.  The flattened
form keeps the keys ``ok`` / ``code`` / ``error`` so failure detection in the
loop does not depend on tool names.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

# Suggested error codes (shared across builtin tools and the dispatcher).
INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
PERMISSION_DENIED = "PERMISSION_DENIED"
PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
FILE_NOT_FOUND = "FILE_NOT_FOUND"
CONTENT_MISMATCH = "CONTENT_MISMATCH"
MULTIPLE_MATCHES = "MULTIPLE_MATCHES"
VERSION_CONFLICT = "VERSION_CONFLICT"
COMMAND_FAILED = "COMMAND_FAILED"
TIMEOUT = "TIMEOUT"
CANCELLED = "CANCELLED"
TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
INTERNAL_ERROR = "INTERNAL_ERROR"
# Tool-specific codes that still use the same envelope.
NOT_TEXT_FILE = "NOT_TEXT_FILE"
DIFF_TOO_LARGE = "DIFF_TOO_LARGE"

RESERVED_KEYS = frozenset({"ok", "code", "error", "message", "truncated", "artifact_id"})


@dataclass
class ToolResult:
    ok: bool
    code: str = "OK"
    data: object = None
    message: str = ""
    truncated: bool = False
    artifact_id: str | None = None
    duration_ms: int = 0

    @classmethod
    def success(
        cls,
        data: object = None,
        *,
        message: str = "",
        truncated: bool = False,
        artifact_id: str | None = None,
    ) -> "ToolResult":
        return cls(
            ok=True,
            code="OK",
            data=data,
            message=message,
            truncated=truncated,
            artifact_id=artifact_id,
        )

    @classmethod
    def failure(
        cls,
        code: str,
        message: str = "",
        *,
        data: object = None,
        truncated: bool = False,
        artifact_id: str | None = None,
    ) -> "ToolResult":
        return cls(
            ok=False,
            code=code or INTERNAL_ERROR,
            data=data,
            message=message,
            truncated=truncated,
            artifact_id=artifact_id,
        )


def _to_payload(result: ToolResult) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": bool(result.ok)}
    if result.code and result.code != "OK":
        payload["code"] = result.code
    if isinstance(result.data, dict):
        for key, value in result.data.items():
            if key not in RESERVED_KEYS:
                payload[key] = value
    elif result.data is not None:
        payload["data"] = result.data
    if result.message:
        payload["error" if not result.ok else "message"] = result.message
    if result.truncated:
        payload["truncated"] = True
    if result.artifact_id:
        payload["artifact_id"] = result.artifact_id
    return payload


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _string_refs(obj: Any, skip_keys: frozenset[str] = frozenset()):
    """Yield (container, key, value) for every mutable string slot in a JSON structure."""
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if key in skip_keys:
                continue
            if isinstance(value, str):
                yield obj, key, value
            else:
                yield from _string_refs(value, skip_keys)
    elif isinstance(obj, list):
        for index, value in enumerate(list(obj)):
            if isinstance(value, str):
                yield obj, index, value
            else:
                yield from _string_refs(value, skip_keys)


def _list_refs(obj: Any, skip_keys: frozenset[str] = frozenset()):
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if key in skip_keys:
                continue
            if isinstance(value, list) and value:
                yield obj, key, value
            else:
                yield from _list_refs(value, skip_keys)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, list) and value:
                yield obj, None, value
            else:
                yield from _list_refs(value, skip_keys)


def _bound_payload(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Shrink a payload in place until its JSON form fits ``max_chars``.

    Long strings are shortened first, then trailing list items are dropped.
    The JSON structure stays valid so the Agent Loop can still parse ``ok``.
    """
    if max_chars <= 0 or len(_dump(payload)) <= max_chars:
        return payload
    payload["truncated"] = True
    # Bounded loop: every iteration strictly shrinks the payload.
    for _ in range(2000):
        size = len(_dump(payload))
        if size <= max_chars:
            break
        overflow = size - max_chars
        candidates = sorted(_string_refs(payload, frozenset({"ok", "code", "error", "message", "truncated"})),
                            key=lambda item: len(item[2]), reverse=True)
        shrunk = False
        for container, key, value in candidates:
            if len(value) <= 24:
                continue
            keep = max(0, len(value) - overflow - 16)
            suffix = "...[truncated]"
            if keep < 1:
                keep = max(0, len(value) // 2)
            new_value = value[:keep] + suffix
            if len(new_value) >= len(value):
                continue
            container[key] = new_value
            shrunk = True
            break
        if shrunk:
            continue
        lists = [item for item in _list_refs(payload) if item[2]]
        if lists:
            lists.sort(key=lambda item: len(item[2]), reverse=True)
            container, key, value = lists[0]
            if key is None:
                container.remove(value)
            else:
                value.pop()
            continue
        # Last resort: shorten message/error text.
        for field in ("message", "error"):
            value = payload.get(field)
            if isinstance(value, str) and len(value) > 16:
                keep = max(0, len(value) - overflow - 16)
                payload[field] = value[:keep] + "...[truncated]"
                shrunk = True
                break
        if not shrunk:
            break
    return payload


def serialize_for_model(result: ToolResult, *, max_chars: int | None = None) -> str:
    """Flatten a ToolResult into the JSON string handed back to the model."""
    payload = _to_payload(result)
    if max_chars is not None:
        _bound_payload(payload, max_chars)
    return _dump(payload)


def bound_result(result: ToolResult, max_chars: int) -> ToolResult:
    """Return a copy of ``result`` whose serialized form fits ``max_chars``."""
    payload = _to_payload(result)
    before = _dump(payload)
    _bound_payload(payload, max_chars)
    if _dump(payload) == before:
        return result
    if isinstance(result.data, dict):
        data = dict(result.data)
        for key, value in payload.items():
            if key not in RESERVED_KEYS:
                data[key] = value
    else:
        data = {
            key: value
            for key, value in payload.items()
            if key not in RESERVED_KEYS
        }
    message = str(payload.get("error") or payload.get("message") or result.message or "")
    return ToolResult(
        ok=bool(payload.get("ok", result.ok)),
        code=str(payload.get("code") or ("OK" if result.ok else result.code)),
        data=data if data else None,
        message=message,
        truncated=True,
        artifact_id=payload.get("artifact_id") or result.artifact_id,
        duration_ms=result.duration_ms,
    )
