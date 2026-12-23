"""Durable session entries, protocol validation and deterministic rebuild (P2).

The live worker keeps using the existing context manager.  When the session log
is enabled, every visible interaction is appended with a task-local sequence
number in the same transaction that allocates the sequence.  Nothing in this
module calls a model, a tool, a budget or a user-channel API: ``rebuild`` is a
read-only projection over persisted state used for shadow comparisons and
controlled same-machine recovery.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any

from ...application.context_builder import redact_sensitive_text
from ...domain.clock import now
from .models import compact_json
from .storage import ContextStore, SessionLogConflict

__all__ = [
    "SessionLog", "SessionLogConflict", "visible_digest", "visible_digest_legacy",
    "compare_requests", "normalize_message", "normalize_tools",
    "encode_checkpoint_history", "decode_checkpoint_history", "history_provenance",
]

_SENSITIVE_PARTS = (
    "api_key", "apikey", "token", "secret", "password", "credential",
    "authorization", "private_key", "access_key", "cookie",
)
_PRIVATE_KEYS = frozenset({"reasoning_content", "private_reasoning", "chain_of_thought"})
_REPLAY_KINDS = {"assistant_message", "model_reply", "tool_result", "tool_confirmation",
                 "conversation_notice"}
_METADATA_KINDS = frozenset({
    "model_request", "request_meta", "request_base", "tool_schema", "model_truncated",
    "shadow_compare", "instruction_received", "visible_note", "assistant_note",
    "checkpoint_saved", "context_retention", "system_notice", "tool_intent",
    "step_committed",
})
_MISSING = object()
# Historical ``_sanitize`` hard-capped every list at 200 items.  That cap was
# applied before protocol validation, so a 201-call tool group used to be stored
# as 200 calls + 200 results and replayed as a complete protocol.  New entries
# are never trimmed; instead they carry an explicit completeness marker.  Records
# written before the marker that still show the 200-item signature are rejected
# conservatively (see ``_project``).
_LEGACY_LIST_CAP = 200
_COMPLETE_MARKER = "protocol_complete"
_COMPARE_IGNORED = ("reasoning_content",)
_HISTORY_KIND = "checkpoint_history"
_NORMALIZATION = (
    "ignore reasoning_content (private reasoning is never persisted)",
    "canonicalize JSON object key order and whitespace in tool call arguments",
    "ignore unknown non-protocol message keys",
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_PARTS)


def _legacy_truncated_group(messages: list[Any]) -> bool:
    """Old ``value[:200]`` left exactly 200 calls in an assistant group."""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if isinstance(calls, list) and len(calls) == _LEGACY_LIST_CAP:
            return True
    return False


def encode_checkpoint_history(messages: list[dict[str, Any]]) -> str:
    """Serialize checkpoint history as a bare list.

    Provenance is carried by the artifact reference prefix, not by the
    content shape or kind, so existing readers and tamper drills keep
    working.  Only callers that have validated completeness may store a
    v2-prefixed reference.  Byte integrity is checked in get_artifact.
    """
    return json.dumps(list(messages), ensure_ascii=False, sort_keys=True)


def history_provenance(ref: str, *, task_id: str = "", content: str | None = None) -> str:
    """Classify a checkpoint-history reference against its task and content.

    V2 provenance is granted only when the complete reference equals the
    canonical form written by ``JITContextManager._store_history_artifact``
    for the caller's task id and the loaded artifact content:
    ``<task_id>:checkpoint_history_v2:<sha256(content)[:24]>``.  This keeps a
    task id that happens to contain the version marker from being mistaken
    for a v2 reference, and rejects misplaced markers, wrong digests and
    foreign task prefixes.  Old-format references keep legacy semantics;
    anything else is unknown and never receives v2 identity.
    """
    ref_text = str(ref or "")
    task_text = str(task_id or "")
    if task_text and content is not None:
        digest = hashlib.sha256(str(content).encode("utf-8")).hexdigest()[:24]
        prefix = f"{task_text}:checkpoint_history_v2:"
        if ref_text == f"{prefix}{digest}":
            return "v2"
        suffix = ref_text[len(prefix):] if ref_text.startswith(prefix) else ""
        if len(suffix) == 24 and all(ch in "0123456789abcdef" for ch in suffix):
            # Well-formed v2 reference whose digest no longer matches the
            # loaded content: the artifact was modified after it was written.
            # It is reported for read-only comparison but never trusted for
            # restore, continued saves or pruning.
            return "v2_digest_mismatch"
    if task_text and ref_text.startswith(f"{task_text}:checkpoint_history:"):
        return "legacy"
    return "unknown"


def decode_checkpoint_history(content: str, *, provenance: str = "legacy"
                              ) -> tuple[list[dict[str, Any]], str, str]:
    """Decode history into (messages, error, provenance).

    A legacy reference has unknown provenance: an assistant group with exactly
    ``_LEGACY_LIST_CAP`` calls is the signature of the old silent truncation
    and is rejected instead of replayed as a complete protocol.  V2 references
    were written only by a validated projection and must pass pairing.
    """
    from .working_set import verify_tool_pairing

    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return [], "artifact_corrupt", provenance
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        return [], "artifact_corrupt", provenance
    if provenance == "v2":
        pass
    elif provenance == "v2_digest_mismatch":
        # A well-formed v2 reference whose digest does not match the loaded
        # content can still be projected for read-only shadow comparison, but
        # a legacy truncation signature is rejected conservatively and restore
        # / prune / continued-save gates refuse this provenance explicitly.
        if _legacy_truncated_group(parsed):
            return [], "legacy_truncation_suspected", provenance
    elif provenance == "legacy":
        if _legacy_truncated_group(parsed):
            return [], "legacy_truncation_suspected", "legacy"
    else:
        return [], "history_provenance_unknown", ""
    pairing = verify_tool_pairing(parsed)
    if not pairing["ok"]:
        return [], "history_protocol_broken", provenance
    return parsed, "", provenance


def visible_digest_legacy(messages: list[dict[str, Any]]) -> str:
    """S3 v2 digest over role + visible content only (kept for compatibility)."""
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


def normalize_message(message: Any) -> dict[str, Any] | None:
    """Protocol-normalized view: role, content, ordered tool calls and result link.

    Only non-semantic formatting is normalized (JSON key order/whitespace in
    tool arguments); private reasoning is dropped explicitly.
    """
    if not isinstance(message, dict):
        return None
    role = str(message.get("role") or "")
    if role not in {"assistant", "tool", "user", "system"}:
        return None
    content = message.get("content")
    if isinstance(content, (dict, list)):
        content = compact_json(content)
    out: dict[str, Any] = {"role": role, "content": str(content if content is not None else "")}
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        normalized_calls = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = function.get("name") if function.get("name") is not None else call.get("name")
            arguments = function.get("arguments") if "arguments" in function else call.get("arguments")
            if isinstance(arguments, dict):
                arguments = compact_json(arguments)
            arguments_text = str(arguments if arguments is not None else "{}")
            try:
                parsed = json.loads(arguments_text)
                arguments_text = compact_json(parsed)
            except (TypeError, ValueError):
                pass
            normalized_calls.append({
                "id": str(call.get("id") or call.get("call_id") or ""),
                "type": str(call.get("type") or "function"),
                "function": {"name": str(name or ""), "arguments": arguments_text},
            })
        out["tool_calls"] = normalized_calls
    if role == "tool":
        call_id = message.get("tool_call_id") or message.get("call_id")
        if call_id is not None:
            out["tool_call_id"] = str(call_id)
    if role == "tool" and message.get("name"):
        out["name"] = str(message.get("name"))
    return out


def normalize_tools(tools: Any) -> list[Any]:
    if not isinstance(tools, list):
        return []
    normalized = []
    for spec in tools:
        try:
            normalized.append(json.loads(json.dumps(spec, ensure_ascii=False, sort_keys=True)))
        except (TypeError, ValueError):
            normalized.append(str(spec))
    return normalized


def visible_digest(messages: list[dict[str, Any]], *, version: str = "v3") -> str:
    """Stable digest over the full visible protocol projection (v3) or legacy v2."""
    if version == "v2":
        return visible_digest_legacy(messages)
    visible = []
    for message in messages:
        normalized = normalize_message(message)
        if normalized is not None:
            visible.append(normalized)
    return hashlib.sha256(compact_json(visible).encode("utf-8")).hexdigest()


def _safe_summary(value: Any) -> str:
    text = str(value)
    return f"len={len(text)},sha256={hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"


def compare_requests(live_messages: list[dict[str, Any]], rebuilt_messages: list[dict[str, Any]],
                     live_tools: Any = None, rebuilt_tools: Any = None) -> dict[str, Any]:
    """Compare two request projections without exposing raw content in diffs."""
    differences: list[dict[str, Any]] = []
    live = [normalize_message(m) for m in live_messages if isinstance(m, dict)]
    rebuilt = [normalize_message(m) for m in rebuilt_messages if isinstance(m, dict)]
    live = [m for m in live if m is not None]
    rebuilt = [m for m in rebuilt if m is not None]
    if len(live) != len(rebuilt):
        differences.append({"path": "messages.length", "reason": "message_count_diff",
                            "live": len(live), "rebuilt": len(rebuilt)})
    for index in range(min(len(live), len(rebuilt))):
        left, right = live[index], rebuilt[index]
        if left == right:
            continue
        for key in sorted(set(left) | set(right)):
            if left.get(key) != right.get(key):
                differences.append({
                    "path": f"messages[{index}].{key}", "reason": "field_diff",
                    "live": _safe_summary(left.get(key)), "rebuilt": _safe_summary(right.get(key)),
                })
                if len(differences) >= 64:
                    break
        if len(differences) >= 64:
            break
    if live_tools is not None or rebuilt_tools is not None:
        lt = normalize_tools(live_tools)
        rt = normalize_tools(rebuilt_tools)
        if lt != rt:
            differences.append({"path": "tools", "reason": "tool_schema_diff",
                                "live": _safe_summary(compact_json(lt)),
                                "rebuilt": _safe_summary(compact_json(rt))})
            for index in range(min(len(lt), len(rt))):
                if lt[index] != rt[index]:
                    differences.append({
                        "path": f"tools[{index}]", "reason": "tool_spec_diff",
                        "live": _safe_summary(compact_json(lt[index])),
                        "rebuilt": _safe_summary(compact_json(rt[index])),
                    })
                    break
    return {
        "matches": not differences,
        "differences": differences,
        "message_count": {"live": len(live), "rebuilt": len(rebuilt)},
        "live_digest": visible_digest(live_messages),
        "rebuilt_digest": visible_digest(rebuilt_messages),
        "tools_digest": {
            "live": hashlib.sha256(compact_json(normalize_tools(live_tools or [])).encode()).hexdigest(),
            "rebuilt": hashlib.sha256(compact_json(normalize_tools(rebuilt_tools or [])).encode()).hexdigest(),
        },
        "comparison_version": "v3",
        "ignored_fields": list(_COMPARE_IGNORED),
        "normalization": list(_NORMALIZATION),
    }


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
        had_sensitive = bool(sensitive)

        def clean(value: Any, key: str = "") -> Any:
            nonlocal had_sensitive
            if isinstance(value, dict):
                result: dict[str, Any] = {}
                for name, item in value.items():
                    name_text = str(name)
                    if name_text in _PRIVATE_KEYS:
                        had_sensitive = True
                        continue
                    if _is_sensitive_key(name_text):
                        had_sensitive = True
                        result[name_text] = "[REDACTED]"
                    else:
                        result[name_text] = clean(item, name_text)
                return result
            if isinstance(value, list):
                # Never trim protocol data before validation.  Oversized groups
                # are either stored whole in a verifiable artifact (replayable)
                # or explicitly flagged as truncated (non-replayable).  The old
                # value[:200] silently produced complete-looking broken protos.
                return [clean(item, key) for item in value]
            if isinstance(value, str):
                redacted = redact_sensitive_text(value, max_chars=0)
                if redacted != value:
                    had_sensitive = True
                return redacted
            return value

        safe = clean(payload) if isinstance(payload, dict) else {"value": clean(payload)}
        if not isinstance(safe, dict):
            safe = {"value": safe}
        replayable = not had_sensitive
        if not replayable:
            safe["replayable"] = False
        return safe, digest, replayable

    def append(self, task_id: str, *, event_id: str = "", kind: str, payload: dict[str, Any],
               project: str = "", task_revision: int = 0, assignment: str = "",
               epoch: int = 0, round: int = 0, step_id: str = "",
               correlation_id: str = "", sensitive: bool = False) -> dict[str, Any]:
        safe, digest, replayable = self._sanitize(payload, sensitive=sensitive)
        stored_payload = safe
        serialized = compact_json(safe)
        if replayable and len(serialized) > self.max_payload_chars:
            # Full protocol content lives behind a scoped, verifiable artifact.
            artifact_id = f"{task_id}:{kind}:{digest[:24]}"
            saved = self.store.save_artifact(
                task_id, artifact_id=artifact_id, kind=kind, content=serialized,
                project=project, replayable=True)
            stored_payload = {
                "artifact_id": artifact_id, "artifact_sha256": saved["sha256"],
                "summary": serialized[:200],
            }
        elif not replayable and len(serialized) > self.max_payload_chars:
            def bound(value: Any) -> Any:
                if isinstance(value, str) and len(value) > self.max_payload_chars:
                    return value[:self.max_payload_chars] + "…[truncated]"
                if isinstance(value, dict):
                    return {k: bound(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [bound(v) for v in value[:50]]
                return value
            stored_payload = bound(safe)
        # Version stamp: entries written by this code preserve protocol lists
        # whole.  Older rows (version < 3) may have been silently truncated at
        # _LEGACY_LIST_CAP, so ``_project`` treats their 200-item groups as
        # unverifiable instead of accepting them as a complete protocol.
        stored_payload = dict(stored_payload)
        stored_payload["_protocol_v"] = 3
        if not event_id:
            event_id = f"session:{task_id}:{kind}:{correlation_id or self.store.last_session_seq(task_id) + 1}"
        return self.store.append_session_entry({
            "task_id": task_id,
            "event_id": event_id,
            "kind": kind,
            "payload": stored_payload,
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

    def resolve_payload(self, entry: dict[str, Any], *, task_id: str = "",
                        expected_project: str = "") -> tuple[dict[str, Any], str]:
        """Resolve inline or artifact-backed payload; returns (payload, error_reason)."""
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return {}, "corrupt_payload"
        artifact_id = payload.get("artifact_id")
        if artifact_id:
            loaded = self.store.get_artifact(
                str(artifact_id), task_id=task_id or str(entry.get("task_id") or ""),
                expected_project=expected_project or str(entry.get("project") or ""))
            if not loaded.get("ok"):
                return {}, str(loaded.get("reason") or "artifact_missing")
            if payload.get("artifact_sha256") and str(payload["artifact_sha256"]) != loaded["sha256"]:
                return {}, "artifact_corrupt"
            if not loaded.get("replayable"):
                return {}, "sensitive_payload_not_replayable"
            try:
                resolved = json.loads(loaded["content"])
            except ValueError:
                return {}, "artifact_corrupt"
            if not isinstance(resolved, dict):
                return {}, "artifact_corrupt"
            return resolved, ""
        return payload, ""

    def prune(self, task_id: str, *, before_seq: int) -> int:
        """Never prune entries at or after the active checkpoint's cursor."""
        checkpoint = self.store.get_checkpoint(task_id)
        boundary = int(before_seq)
        if checkpoint is not None:
            # Verify persisted history first, regardless of the cursor value:
            # an unverifiable legacy truncation must keep its evidence even
            # when metadata is anomalous (for example last_seq == 0).
            _, history_error, history_provenance = self._checkpoint_history(
                checkpoint, task_id, str(checkpoint.project or ""))
            if history_error or history_provenance == "v2_digest_mismatch":
                return 0
            if self.checkpoint_cursor_error(checkpoint, task_id, str(checkpoint.project or "")):
                return 0
            boundary = min(boundary, int(checkpoint.last_seq))
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=self.retention_seconds)).isoformat(timespec="milliseconds")
        return self.store.prune_session_entries(
            task_id, before_seq=boundary, older_than=cutoff,
        )

    def _failed(self, reason: str, **extra: Any) -> dict[str, Any]:
        return {"status": "needs_verification", "reason": reason, **extra}

    def _project(self, entries: list[dict[str, Any]], initial_messages: list[dict[str, Any]],
                 task_id: str, expected_project: str) -> dict[str, Any]:
        from .working_set import verify_tool_pairing

        messages: list[dict[str, Any]] = [dict(item) for item in initial_messages]
        history_count = len(messages)
        pending_calls: dict[str, dict[str, Any]] = {}
        answered_calls: set[str] = set()
        seen_call_ids: set[str] = set()
        confirmed_calls: set[str] = set()
        history_paired = 0
        if history_count:
            pairing = verify_tool_pairing(messages)
            if not pairing["ok"]:
                return self._failed("history_protocol_broken", pairing=pairing)
            for message in messages:
                if message.get("role") == "assistant":
                    for call in message.get("tool_calls") or []:
                        call_id = str(call.get("id") or "") if isinstance(call, dict) else ""
                        if not call_id or call_id in seen_call_ids:
                            return self._failed("duplicate_tool_call_id",
                                                detail="history_artifact")
                        seen_call_ids.add(call_id)
                elif message.get("role") == "tool":
                    history_paired += 1
        last_request_id = ""
        model_request_count = 0
        last_relevant = ""
        for entry in entries:
            if entry.get("payload_corrupt"):
                return self._failed("corrupt_payload", entry_seq=entry["seq"])
            payload, payload_error = self.resolve_payload(
                entry, task_id=task_id, expected_project=expected_project)
            if payload_error:
                return self._failed(payload_error, entry_seq=entry["seq"])
            kind = str(entry.get("kind") or "")
            correlation = str(entry.get("correlation_id") or "")
            if kind == "model_request":
                model_request_count += 1
                last_relevant = kind
                last_request_id = str(payload.get("request_id") or correlation or last_request_id)
                continue
            if kind in _METADATA_KINDS:
                continue
            last_relevant = kind
            if kind in ("assistant_message", "model_reply"):
                if not entry.get("replayable"):
                    return self._failed("sensitive_payload_not_replayable",
                                        entry_seq=entry["seq"])
                content = payload.get("visible_text")
                if content is None:
                    content = payload.get("content", payload.get("text", ""))
                content = str(content if content is not None else "")
                raw_calls = payload.get("tool_calls")
                calls: list[dict[str, Any]] = []
                if isinstance(raw_calls, list) and raw_calls:
                    # Conservative compatibility for pre-marker records: the old
                    # sanitizer capped lists at exactly 200, so a legacy 200-call
                    # assistant group may be a truncated 201+ group that only
                    # looked complete.  Reject it rather than replay a prefix as
                    # a valid protocol.  New entries carry ``_protocol_v >= 3``.
                    stored = entry.get("payload")
                    marker = int(stored.get("_protocol_v", 0)) if isinstance(stored, dict) else 0
                    if marker < 3 and len(raw_calls) == _LEGACY_LIST_CAP:
                        return self._failed("legacy_truncation_suspected",
                                            entry_seq=entry["seq"],
                                            call_count=len(raw_calls))
                    for call in raw_calls:
                        if not isinstance(call, dict):
                            return self._failed("invalid_tool_call", entry_seq=entry["seq"],
                                                detail="call_not_object")
                        function = call.get("function") if isinstance(call.get("function"), dict) else {}
                        call_id = str(call.get("id") or call.get("call_id") or "")
                        name = str(function.get("name") or call.get("name") or "")
                        arguments = function.get("arguments") if "arguments" in function else call.get("arguments")
                        if not call_id:
                            return self._failed("invalid_tool_call", entry_seq=entry["seq"],
                                                detail="missing_call_id")
                        if not name:
                            return self._failed("invalid_tool_call", entry_seq=entry["seq"],
                                                detail="missing_tool_name")
                        if arguments is None:
                            arguments = "{}"
                        if isinstance(arguments, dict):
                            arguments = compact_json(arguments)
                        if not isinstance(arguments, str):
                            return self._failed("invalid_tool_call", entry_seq=entry["seq"],
                                                detail="invalid_arguments")
                        if call_id in pending_calls or call_id in seen_call_ids:
                            return self._failed("duplicate_tool_call_id", entry_seq=entry["seq"],
                                                call_id=call_id)
                        calls.append({"id": call_id, "type": "function",
                                      "function": {"name": name, "arguments": arguments}})
                message: dict[str, Any] = {"role": "assistant", "content": content}
                if calls:
                    message["tool_calls"] = calls
                messages.append(message)
                for call in calls:
                    call_id = call["id"]
                    pending_calls[call_id] = {
                        "entry_seq": entry["seq"],
                        "replayable": bool(entry.get("replayable")),
                        "id": call_id,
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                        "request_id": last_request_id,
                    }
                    seen_call_ids.add(call_id)
            elif kind == "conversation_notice":
                if not entry.get("replayable"):
                    return self._failed("sensitive_payload_not_replayable",
                                        entry_seq=entry["seq"])
                role = str(payload.get("role") or "system")
                if role not in ("system", "user", "assistant"):
                    return self._failed("invalid_notice_role", entry_seq=entry["seq"])
                if pending_calls:
                    return self._failed("notice_inside_tool_group", entry_seq=entry["seq"])
                messages.append({"role": role, "content": str(payload.get("content") or "")})
            elif kind == "tool_confirmation":
                call_id = str(payload.get("call_id") or "")
                if call_id:
                    confirmed_calls.add(call_id)
                # A confirmation is evidence only; it never produces a second tool message.
                continue
            elif kind == "tool_result":
                if not entry.get("replayable"):
                    return self._failed("sensitive_payload_not_replayable",
                                        entry_seq=entry["seq"])
                call_id = str(payload.get("call_id") or correlation or "")
                if not call_id:
                    return self._failed("invalid_tool_result", entry_seq=entry["seq"],
                                        detail="missing_call_id")
                if call_id in answered_calls:
                    return self._failed("duplicate_tool_result", entry_seq=entry["seq"],
                                        call_id=call_id)
                matched = pending_calls.pop(call_id, None)
                if matched is None:
                    reason = ("duplicate_tool_result" if call_id in seen_call_ids
                              else "unpaired_tool_result")
                    return self._failed(reason, entry_seq=entry["seq"], call_id=call_id)
                content = payload.get("message_content")
                if content is None:
                    content = payload.get("preview")
                if content is None:
                    content = payload.get("result_preview")
                content = str(content if content is not None else "")
                tool_message: dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "call_id": call_id,
                    "content": content,
                }
                if payload.get("content_ref"):
                    tool_message["content_ref"] = str(payload.get("content_ref"))
                messages.append(tool_message)
                answered_calls.add(call_id)
            else:
                return self._failed("unknown_event_kind", entry_seq=entry["seq"], kind=kind)
        if pending_calls:
            side_effect_names = frozenset({
                "write_file", "edit_file", "apply_patch", "patch", "run_command", "delete_file",
            })
            side_effect_hints = ("write", "patch", "delete", "command", "edit", "replace", "move", "remove")

            def _risk(name: str) -> str:
                lowered = str(name or "").lower()
                if lowered in side_effect_names or any(h in lowered for h in side_effect_hints):
                    return "side_effect"
                return "read_only"

            missing = []
            for key in sorted(pending_calls):
                item = pending_calls[key]
                missing.append({
                    "id": item["id"], "name": item["name"], "risk": _risk(item["name"]),
                    "arguments": item["arguments"][:300],
                })
            return {
                "status": "needs_verification",
                "reason": "missing_tool_result",
                "call_ids": sorted(pending_calls),
                "pending_calls": [dict(pending_calls[key]) for key in sorted(pending_calls)],
                "missing_calls": missing,
                "messages": messages,
                "message_digest": visible_digest(messages),
                "legacy_digest": visible_digest_legacy(messages),
                "confirmed_calls": sorted(confirmed_calls),
                "entries_read": len(entries),
                "history_count": history_count,
                "protocol": {"ok": False, "reason": "missing_tool_result"},
                "unsettled_request": False,
            }
        unsettled = bool(model_request_count and not messages)
        if last_relevant == "model_request":
            # A trailing model_request with no persisted reply means the request was
            # sent (or about to be sent) and its reply is unknown; never fabricate one.
            unsettled = True
        return {
            "status": "rebuilt",
            "messages": messages,
            "message_digest": visible_digest(messages),
            "legacy_digest": visible_digest_legacy(messages),
            "entries_read": len(entries),
            "history_count": history_count,
            "unsettled_request": unsettled,
            "confirmed_calls": sorted(confirmed_calls),
            "protocol": {"ok": True, "reason": "", "paired_calls": history_paired + len(answered_calls),
                         "history_paired_calls": history_paired,
                         "unpaired_results": 0, "missing_results": 0,
                         "duplicate_results": 0, "sequence_gap": False},
        }

    def _checkpoint_history(self, checkpoint: Any, task_id: str, expected_project: str
                            ) -> tuple[list[dict[str, Any]], str, str]:
        ref = str(getattr(checkpoint, "history_ref", "") or "")
        if not ref:
            return [], "checkpoint_history_missing", ""
        loaded = self.store.get_artifact(ref, task_id=task_id, expected_project=expected_project)
        if not loaded.get("ok"):
            reason = str(loaded.get("reason") or "artifact_missing")
            if reason == "artifact_foreign_project":
                reason = "project_mismatch"
            return [], reason, ""
        if not loaded.get("replayable"):
            return [], "sensitive_payload_not_replayable", ""
        provenance = history_provenance(
            ref, task_id=task_id, content=loaded["content"])
        return decode_checkpoint_history(loaded["content"], provenance=provenance)

    def checkpoint_cursor_error(self, checkpoint: Any, task_id: str,
                                expected_project: str) -> str:
        """Verify that the checkpoint still has a persisted session anchor."""
        seq = int(checkpoint.last_seq)
        if seq <= 0:
            return "checkpoint_has_no_session_cursor"
        try:
            anchor = self.entries(task_id, after_seq=seq - 1, limit=1,
                                  expected_project=expected_project)
        except SessionLogConflict:
            return "project_mismatch"
        if not anchor or int(anchor[0]["seq"]) != seq:
            return "checkpoint_session_anchor_missing"
        return ""

    def history_since(self, task_id: str, *, after_seq: int, expected_project: str = "",
                      max_entries: int = 4000) -> dict[str, Any]:
        """Protocol projection of entries after an anchor (used to store checkpoint history)."""
        try:
            entries = self.entries(task_id, after_seq=int(after_seq),
                                   expected_project=expected_project, limit=max_entries + 1)
        except SessionLogConflict as exc:
            return {"status": "unauthorized", "reason": str(exc)}
        if len(entries) > max_entries:
            return self._failed("rebuild_bound_exceeded", limit=max_entries)
        expected_seq = int(after_seq) + 1
        for entry in entries:
            seq = int(entry.get("seq") or 0)
            if seq != expected_seq:
                return self._failed("sequence_gap", expected_seq=expected_seq, actual_seq=seq)
            expected_seq += 1
        projected = self._project(entries, [], task_id, expected_project)
        if projected.get("status") != "rebuilt":
            return projected
        return {"status": "ok", "messages": projected["messages"],
                "last_seq": int(max([item["seq"] for item in entries] or [after_seq]))}

    def rebuild(self, task_id: str, *, expected_project: str = "",
                after_seq: int | None = None, max_entries: int = 2000) -> dict[str, Any]:
        """Rebuild the visible protocol projection from the newest checkpoint."""
        checkpoint = self.store.get_checkpoint(task_id)
        if checkpoint is None:
            return {"status": "no_checkpoint"}
        project = expected_project or checkpoint.project or ""
        if checkpoint.project and expected_project and checkpoint.project != expected_project:
            return {"status": "unauthorized", "reason": "project_mismatch"}
        if after_seq is None:
            if not checkpoint.last_seq:
                # Old checkpoints have no replay cursor; never invent history.
                return {"status": "legacy", "reason": "checkpoint_has_no_session_cursor"}
            after_seq = int(checkpoint.last_seq)
        history_messages, history_error, history_provenance = self._checkpoint_history(
            checkpoint, task_id, project)
        if history_error:
            return self._failed(history_error, checkpoint_seq=int(checkpoint.last_seq),
                                history_provenance=history_provenance)
        cursor_error = self.checkpoint_cursor_error(checkpoint, task_id, project)
        if cursor_error:
            return self._failed(cursor_error, checkpoint_seq=int(checkpoint.last_seq),
                                history_provenance=history_provenance)
        try:
            entries = self.entries(task_id, after_seq=int(after_seq),
                                   expected_project=expected_project,
                                   limit=max_entries + 1)
        except SessionLogConflict as exc:
            return {"status": "unauthorized", "reason": str(exc)}
        if len(entries) > max_entries:
            return self._failed("rebuild_bound_exceeded", limit=max_entries,
                                checkpoint_seq=int(checkpoint.last_seq))
        # Cursor continuity: pruning is only allowed before the checkpoint boundary.
        expected_seq = int(after_seq) + 1
        for entry in entries:
            seq = int(entry.get("seq") or 0)
            if seq != expected_seq:
                return self._failed("sequence_gap", expected_seq=expected_seq, actual_seq=seq,
                                    checkpoint_seq=int(checkpoint.last_seq))
            expected_seq += 1
        unresolved = [item for item in self.store.intents(task_id)
                      if item.get("status") != "confirmed"]
        if unresolved:
            return {"status": "needs_verification", "reason": "unresolved_intents",
                    "intents": [item.get("intent_key") for item in unresolved],
                    "checkpoint_seq": int(checkpoint.last_seq)}
        projected = self._project(entries, history_messages, task_id, project)
        if projected.get("status") != "rebuilt":
            return {**projected, "checkpoint_seq": int(checkpoint.last_seq),
                    "last_seq": int(max([item["seq"] for item in entries] or [after_seq])),
                    "history_provenance": history_provenance}
        return {
            **projected,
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
            "project": checkpoint.project,
            "state_revision": int(checkpoint.state_revision),
            "workset_ref": checkpoint.workset_ref,
            "base_ref": checkpoint.base_ref,
            "tools_ref": checkpoint.tools_ref,
            "history_ref": checkpoint.history_ref,
            "history_provenance": history_provenance,
        }
