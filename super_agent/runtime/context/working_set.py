"""Work-set selection, budget accounting and explicit degradation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

from ...application.context_builder import estimate_tokens, redact_sensitive_text
from .config import ContextSettings
from .models import TaskState
from .storage import ContextStore

MAX_BRIEF_TOKENS = 1200


class ContextBudgetError(RuntimeError):
    """Raised instead of sending a request known to exceed the input window."""

    def __init__(self, message: str, *, metrics: dict[str, Any]):
        super().__init__(message)
        self.metrics = metrics


@dataclass
class Assembly:
    messages: list[dict[str, Any]]
    metrics: dict[str, Any] = field(default_factory=dict)
    released: list[str] = field(default_factory=list)
    loaded: list[str] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    blocked: bool = False


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def verify_tool_pairing(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """One call ID per result; no dangling or orphan tool replies."""
    declared: list[str] = []
    replied: list[str] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    declared.append(call["id"])
        elif role == "tool" and isinstance(message.get("tool_call_id"), str):
            replied.append(message["tool_call_id"])
    missing = [item for item in dict.fromkeys(declared) if item not in replied]
    dangling = [item for item in dict.fromkeys(replied) if item not in declared]
    duplicate = [item for item in dict.fromkeys(replied) if replied.count(item) > 1]
    return {"ok": not (missing or dangling or duplicate),
            "missing": missing, "dangling": dangling, "duplicate": duplicate}


def protocol_tail(messages: list[dict[str, Any]], recent_turns: int) -> list[dict[str, Any]]:
    """Keep the live tool chain intact while dropping older conversation turns."""
    if len(messages) <= 2:
        return list(messages)
    head, body = messages[:2], messages[2:]
    kept: list[dict[str, Any]] = []
    assistants = 0
    for index in range(len(body) - 1, -1, -1):
        message = body[index]
        role = message.get("role")
        if role == "assistant":
            assistants += 1
            kept.append(message)
            if assistants >= max(1, recent_turns):
                # Include the user message that prompted this assistant turn when present.
                for earlier in range(index - 1, -1, -1):
                    if body[earlier].get("role") == "user":
                        kept.append(body[earlier])
                        break
                break
        elif role in ("tool", "system"):
            # Reference/index blocks are program-owned; keep them during trimming.
            kept.append(message)
    kept.reverse()
    # Any assistant message with tool_calls must be followed by all of its results.
    for index, message in enumerate(list(kept)):
        if message.get("role") != "assistant":
            continue
        ids = {call.get("id") for call in message.get("tool_calls") or [] if isinstance(call, dict)}
        if not ids:
            continue
        for reply in body:
            if reply.get("role") == "tool" and reply.get("tool_call_id") in ids and reply not in kept:
                kept.append(reply)
    return [*head, *kept]


class WorkingSetBuilder:
    def __init__(self, store: ContextStore, settings: ContextSettings):
        self.store = store
        self.settings = settings

    def assemble(self, *, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 state: TaskState, turn: int, step_id: str) -> Assembly:
        target = self.settings.effective_target()
        fixed_messages: list[dict[str, Any]] = [
            dict(messages[0]) if messages else {"role": "system", "content": ""},
            {"role": "system", "content": "WORKING STATE (program-owned, authoritative):\n"
             + redact_sensitive_text(_dump(state.projection()), max_chars=8000)},
        ]
        if len(messages) > 1:
            fixed_messages.append({"role": "user", "content": redact_sensitive_text(
                str(messages[1].get("content") or ""), max_chars=12000)})
        fixed_tokens = estimate_tokens(_dump(fixed_messages)) + estimate_tokens(_dump(tools))
        if fixed_tokens > target:
            raise ContextBudgetError(
                f"fixed constraints + tool protocol ({fixed_tokens} tokens) exceed input target {target}; "
                "no request was sent",
                metrics={"fixed_tokens": fixed_tokens, "target_tokens": target,
                         "gap_tokens": fixed_tokens - target, "blocked": True},
            )

        tail = protocol_tail(messages, self.settings.recent_turns)
        result_messages = [*fixed_messages, *tail[2:]]
        loaded: list[str] = []
        released: list[str] = []
        degraded: list[str] = []

        items = self.store.workset(state.task_id, step_id)
        # Pinned items and hard dependencies load first; everything else starts at L0.
        items.sort(key=lambda item: (item.expires_step == 0, item.loaded_turn, item.info_id))
        index_entries: list[dict[str, Any]] = []
        for item in items:
            info = self.store.get_info(item.info_id)
            if info is None or info.task_id != state.task_id or info.status == "invalid":
                released.append(item.info_id)
                continue
            level = item.level
            content = ""
            if level == "L2":
                content = info.content
            elif level == "L1":
                content = info.summary
            else:
                index_entries.append(info.index_entry())
            if content:
                result_messages.append({"role": "system", "content":
                    f"REFERENCE {info.object_id}@{info.source_version} ({level}"
                    + (", HISTORICAL" if info.status == "stale" else "") + "):\n"
                    + redact_sensitive_text(content, max_chars=20000)})
                loaded.append(info.object_id)

        def size(msgs: list[dict[str, Any]]) -> int:
            return fixed_tokens + estimate_tokens(_dump(msgs[len(fixed_messages):]))

        total = size(result_messages)
        if total > target:
            # 1) drop the index page (it is a cue, not a constraint)
            if result_messages and result_messages[-1].get("role") == "system" and result_messages[-1].get("content", "").startswith("INDEX "):
                result_messages.pop()
                total = size(result_messages)
            # 2) degrade loaded references L2 -> L1 -> L0 -> external ref
            for message in list(result_messages[len(fixed_messages):]):
                while total > target and message.get("content", "").startswith("REFERENCE "):
                    text = str(message["content"])
                    if "\n" in text:
                        header, body_text = text.split("\n", 1)
                    else:
                        header, body_text = text, ""
                    if len(body_text) > 600:
                        message["content"] = header.replace("(L2", "(L1").replace("(L1", "(L0") + "\n" + body_text[:300] + "...[degraded]"
                        degraded.append(header.split()[1] if len(header.split()) > 1 else header)
                        total = size(result_messages)
                    else:
                        result_messages.remove(message)
                        total = size(result_messages)
                        break
        if index_entries and size(result_messages) + estimate_tokens(_dump(index_entries)) <= target:
            result_messages.append({"role": "system", "content": "INDEX " + _dump(index_entries)})
        elif index_entries:
            degraded.append("index")
        # 3) finally trim older turns, but never the live protocol tail
        if size(result_messages) > target:
            trimmed = protocol_tail(result_messages, 1)
            if estimate_tokens(_dump(trimmed)) < size(result_messages):
                result_messages = trimmed
        total = size(result_messages)
        if total > target:
            raise ContextBudgetError(
                f"working set still exceeds input target ({total} > {target}); "
                "split the step into verifiable sub-steps before retrying",
                metrics={"fixed_tokens": fixed_tokens, "total_tokens": total,
                         "target_tokens": target, "gap_tokens": total - target,
                         "split_recommended": True, "blocked": True},
            )
        metrics = {
            "estimated_input_tokens": total, "fixed_tokens": fixed_tokens,
            "target_tokens": target, "soft_limit_tokens": self.settings.soft_limit_tokens,
            "turn": turn, "step_id": step_id, "task_revision": state.revision,
            "instruction_version": state.instruction_version,
        }
        return Assembly(messages=result_messages, metrics=metrics,
                        loaded=loaded, released=released, degraded=degraded)
