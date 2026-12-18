"""Durable session entries and shadow rebuild (S3).

The live worker keeps using the existing context manager.  When the session log
is enabled, every visible interaction is appended with a task-local sequence
number in the same transaction that allocates the sequence.  Nothing in this
module calls a model, a tool, or a user-channel API: ``rebuild`` is a read-only
shadow projection used by offline comparisons and later takeover stages.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any

from ...domain.clock import now
from .models import compact_json
from .storage import ContextStore, SessionLogConflict

__all__ = ["SessionLog", "SessionLogConflict", "visible_digest"]

_SENSITIVE_PARTS = (
    "api_key", "apikey", "token", "secret", "password", "credential",
    "authorization", "private_key", "access_key",
)
_REPLAY_KINDS = {"assistant_message", "model_reply", "tool_result", "tool_confirmation"}
_MISSING = object()


def visible_digest(messages: list[dict[str, Any]]) -> str:
    """Stable digest over the visible message projection only."""
    visible = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        if role not in {"assistant", "tool", "user", "system"}:
            continue
        content = message.get("content")
        if isinstance(content, (dict, list)):
            content = compact_json(content)
        visible.append({"role": role, "content": str(content or "")})
    return hashlib.sha256(compact_json(visible).encode("utf-8")).hexdigest()


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_PARTS)


class SessionLog:
    """Append-only, deduplicated session journal over ``ContextStore``."""

    def __init__(self, store: ContextStore, *, retention_seconds: float = 86400.0,
                 max_payload_chars: int = 8000) -> None:
        self.store = store
        self.retention_seconds = float(retention_seconds)
        self.max_payload_chars = int(max_payload_chars)

    def _sanitize(self, payload: dict[str, Any], *, sensitive: bool) -> tuple[dict[str, Any], str, bool]:
        original = compact_json(payload)
        digest = hashlib.sha256(original.encode("utf-8")).hexdigest()

        def clean(value: Any, key: str = "") -> Any:
            if isinstance(value, dict):
                return {
                    str(name): ("[REDACTED]" if _is_sensitive_key(str(name)) else clean(item, str(name)))
                    for name, item in value.items()
                }
            if isinstance(value, list):
                return [clean(item, key) for item in value[:200]]
            if isinstance(value, str) and len(value) > self.max_payload_chars:
                return value[:self.max_payload_chars] + "…[truncated]"
            return value

        safe = clean(payload) if isinstance(payload, dict) else {"value": clean(payload)}
        has_ref = bool(safe.get("content_ref")) if isinstance(safe, dict) else False
        replayable = not sensitive or has_ref
        if sensitive and not has_ref:
            safe["replayable"] = False
        return safe, digest, replayable

    def append(self, task_id: str, *, event_id: str, kind: str, payload: dict[str, Any],
               project: str = "", task_revision: int = 0, assignment: str = "",
               epoch: int = 0, round: int = 0, step_id: str = "",
               correlation_id: str = "", sensitive: bool = False) -> dict[str, Any]:
        safe, digest, replayable = self._sanitize(payload, sensitive=sensitive)
        return self.store.append_session_entry({
            "task_id": task_id,
            "event_id": event_id,
            "kind": kind,
            "payload": safe,
            "payload_sha256": digest,
            "project": project,
            "task_revision": int(task_revision or 0),
            "assignment": assignment,
            "epoch": int(epoch or 0),
            "round": int(round or 0),
            "step_id": step_id,
            "correlation_id": correlation_id,
            "replayable": replayable,
            "created_at": now(),
        })

    def last_seq(self, task_id: str) -> int:
        return self.store.last_session_seq(task_id)

    def entries(self, task_id: str, *, after_seq: int = 0, limit: int = 0,
                expected_project: str = "") -> list[dict[str, Any]]:
        return self.store.session_entries(
            task_id, after_seq=after_seq, limit=limit,
            expected_project=expected_project,
        )

    def prune(self, task_id: str, *, before_seq: int) -> int:
        """Never prune entries at or after the active checkpoint's cursor."""
        checkpoint = self.store.get_checkpoint(task_id)
        boundary = int(before_seq)
        if checkpoint is not None and checkpoint.last_seq:
            boundary = min(boundary, int(checkpoint.last_seq))
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=self.retention_seconds)).isoformat(timespec="milliseconds")
        return self.store.prune_session_entries(
            task_id, before_seq=boundary, older_than=cutoff,
        )

    def rebuild(self, task_id: str, *, expected_project: str = "",
                after_seq: int | None = None) -> dict[str, Any]:
        """Rebuild the next-round visible projection from the newest checkpoint."""
        checkpoint = self.store.get_checkpoint(task_id)
        if checkpoint is None:
            return {"status": "no_checkpoint"}
        if after_seq is None:
            if not checkpoint.last_seq:
                # Old checkpoints have no replay cursor; never invent history.
                return {"status": "legacy", "reason": "checkpoint_has_no_session_cursor"}
            after_seq = int(checkpoint.last_seq)
        try:
            entries = self.entries(task_id, after_seq=int(after_seq),
                                   expected_project=expected_project)
        except SessionLogConflict as exc:
            return {"status": "unauthorized", "reason": str(exc)}
        unresolved = [item for item in self.store.intents(task_id)
                      if item.get("status") != "confirmed"]
        if unresolved:
            return {"status": "needs_verification", "reason": "unresolved_intents",
                    "intents": [item.get("intent_key") for item in unresolved]}

        messages: list[dict[str, Any]] = []
        pending_calls: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if entry.get("payload_corrupt"):
                return {"status": "needs_verification", "reason": "corrupt_payload",
                        "entry_seq": entry["seq"]}
            payload = entry.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            kind = str(entry.get("kind") or "")
            correlation = str(entry.get("correlation_id") or "")
            if kind in ("assistant_message", "model_reply"):
                content = str(payload.get("visible_text") or payload.get("text") or "")
                message: dict[str, Any] = {"role": "assistant", "content": content}
                calls = payload.get("tool_calls")
                if isinstance(calls, list) and calls:
                    message["tool_calls"] = [dict(item) for item in calls if isinstance(item, dict)]
                    for call in message["tool_calls"]:
                        call_id = str(call.get("id") or call.get("call_id") or correlation)
                        pending_calls[call_id] = {"entry_seq": entry["seq"],
                                                 "replayable": bool(entry.get("replayable"))}
                messages.append(message)
            elif kind in ("tool_result", "tool_confirmation"):
                if not entry.get("replayable"):
                    return {"status": "needs_verification", "reason": "sensitive_payload_not_replayable",
                            "entry_seq": entry["seq"]}
                call_id = correlation or str(payload.get("call_id") or "")
                matched = pending_calls.pop(call_id, None)
                if not matched and calls_pending(pending_calls):
                    return {"status": "needs_verification", "reason": "unpaired_tool_result",
                            "entry_seq": entry["seq"], "call_id": call_id}
                content_ref = str(payload.get("content_ref") or "")
                content = str(payload.get("preview") or payload.get("result_preview") or "")
                tool_message: dict[str, Any] = {
                    "role": "tool",
                    "content": content,
                    "call_id": call_id,
                }
                if content_ref:
                    tool_message["content_ref"] = content_ref
                if not matched:
                    # A standalone confirmed result is still visible history; it is
                    # kept but never promoted into an assistant/tool pair.
                    tool_message["unpaired"] = True
                messages.append(tool_message)
        if pending_calls:
            return {"status": "needs_verification", "reason": "missing_tool_result",
                    "call_ids": sorted(pending_calls)}
        return {
            "status": "rebuilt",
            "messages": messages,
            "message_digest": visible_digest(messages),
            "instruction_cursor": int(checkpoint.cursor),
            "last_seq": int(max([item["seq"] for item in entries] or [after_seq])),
            "checkpoint_seq": int(checkpoint.last_seq),
            "step_id": str(checkpoint.next_action or ""),
            "budget_ref": checkpoint.budget_ref,
            "assignment": checkpoint.assignment,
            "epoch": int(checkpoint.epoch),
            "tools_version": checkpoint.tools_version,
            "prompt_version": checkpoint.prompt_version,
            "entry_count": len(entries),
        }


def calls_pending(pending_calls: dict[str, dict[str, Any]]) -> bool:
    """Whether there is still an unmatched assistant tool call."""
    return bool(pending_calls)
