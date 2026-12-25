"""Sanitized Thread context assembly, dynamic Token Budget allocation, event extraction, and Router prompt builder."""
from __future__ import annotations

from ..infrastructure import capture
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Any

from ..ports.models import SlowPathInput

_SECRET_PATTERNS = (
    re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{12,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[:=]\s*)[^\s,;\"']{8,}"),
)

_CI_ERROR_LINE_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|^\s*FAILED\b|^\s*FAIL\b|^\s*ERROR\b|"
    r"AssertionError|Exception:|SyntaxError|ModuleNotFoundError|ImportError|TypeError:|"
    r"ValueError:|KeyError:|RuntimeError:|panic:|fatal:|npm ERR!|exit code [1-9]\d*|returncode=[1-9]\d*)",
    re.IGNORECASE,
)
_FAILED_TEST_SIGNAL_RE = re.compile(r"\bFAILED\s+([A-Za-z0-9_./\\:-]+)")
_FILE_LINE_SIGNAL_RE = re.compile(
    r"(?<![\w/\\])([A-Za-z0-9_./\\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|c|cpp|h|sql|json|yaml|yml|md)(?::\d+)?)"
)


def _redact_only(text: str) -> str:
    """Apply secret redaction rules across full text without truncating."""
    cleaned = str(text or "")
    for idx, pattern in enumerate(_SECRET_PATTERNS):
        if idx >= 3:
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def redact_sensitive_text(text: str, max_chars: int = 2000) -> str:
    """Redact credential-like tokens and bound length before external LLM/channel exposure."""
    cleaned = _redact_only(text)
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[:max_chars] + "...[truncated]"
    return cleaned


def estimate_tokens(text: str) -> int:
    """Estimate token count without external tokenizer dependencies (CJK + ASCII aware)."""
    s = str(text or "")
    if not s:
        return 0
    non_ascii = sum(1 for ch in s if ord(ch) > 127)
    ascii_chars = len(s) - non_ascii
    return max(1, int(math.ceil(non_ascii * 0.75 + ascii_chars * 0.25)))


def tokens_to_char_budget(tokens: int, sample_text: str = "") -> int:
    """Convert a token allowance into a conservative character limit for `sample_text`."""
    if tokens <= 0:
        return 0
    s = str(sample_text or "")
    if s:
        density = max(0.25, min(0.8, estimate_tokens(s) / max(1, len(s))))
    else:
        density = 0.30
    return max(80, int(tokens / density))


@dataclass(frozen=True)
class BudgetSection:
    name: str
    priority: int
    desired_tokens: int
    min_tokens: int = 0
    max_tokens: int | None = None


class ContextBudget:
    """Priority-ordered token budget allocator that redistributes unused section budgets."""

    def __init__(self, total_tokens: int):
        self.total_tokens = max(0, int(total_tokens))

    def allocate(self, sections: list[BudgetSection]) -> dict[str, int]:
        alloc: dict[str, int] = {s.name: 0 for s in sections}
        active = [
            (idx, s)
            for idx, s in enumerate(sections)
            if s.desired_tokens > 0
        ]
        if not active or self.total_tokens <= 0:
            return alloc

        ordered = [s for _, s in sorted(active, key=lambda pair: (pair[1].priority, pair[0]))]
        remaining = self.total_tokens

        def _cap(sec: BudgetSection) -> int:
            return min(sec.desired_tokens, sec.max_tokens) if sec.max_tokens is not None else sec.desired_tokens

        # Pass 1: honor minimum floor in priority order
        for sec in ordered:
            cap = _cap(sec)
            floor = min(cap, max(0, sec.min_tokens))
            grant = min(floor, remaining)
            alloc[sec.name] = grant
            remaining -= grant

        # Pass 2: greedily allocate remaining budget up to each section's desired cap
        for sec in ordered:
            if remaining <= 0:
                break
            cap = _cap(sec)
            room = max(0, cap - alloc[sec.name])
            if room > 0:
                add = min(room, remaining)
                alloc[sec.name] += add
                remaining -= add

        return alloc


def _extract_signals(cleaned_text: str, max_signals: int = 6) -> list[str]:
    signals: list[str] = []
    seen: set[str] = set()
    for pat in (_FAILED_TEST_SIGNAL_RE, _FILE_LINE_SIGNAL_RE):
        for match in pat.finditer(cleaned_text):
            val = match.group(1).strip()
            if val and val not in seen:
                seen.add(val)
                signals.append(val)
                if len(signals) >= max_signals:
                    return signals
    return signals


def _render_ci_failure_excerpt(cleaned: str, max_chars: int) -> str:
    lines = cleaned.splitlines()
    if not lines:
        return ""

    non_empty_indices = [i for i, line in enumerate(lines) if line.strip()]
    header_indices = non_empty_indices[:2]
    tail_indices = non_empty_indices[-18:] if len(non_empty_indices) > 18 else list(non_empty_indices)

    anchor_indices = [i for i, line in enumerate(lines) if _CI_ERROR_LINE_RE.search(line)]
    # Prioritize the initial failure plus the latest failure blocks if there are many
    if len(anchor_indices) > 5:
        anchor_indices = anchor_indices[:1] + anchor_indices[-4:]

    selected: set[int] = set(header_indices)
    selected.update(tail_indices)
    for idx in anchor_indices:
        for j in range(max(0, idx - 2), min(len(lines), idx + 3)):
            selected.add(j)

    ordered = sorted(selected)
    out_lines: list[str] = []
    prev_idx: int | None = None
    for idx in ordered:
        if prev_idx is not None and idx > prev_idx + 1:
            out_lines.append(f"[... omitted {idx - prev_idx - 1} lines ...]")
        out_lines.append(lines[idx])
        prev_idx = idx

    assembled = "\n".join(out_lines)
    if len(assembled) <= max_chars:
        return assembled

    # If still over max_chars, keep header + the critical tail of the failure excerpt
    head_block = "\n".join(lines[i][:160] for i in header_indices).strip()
    marker = "\n[... omitted middle log lines; keeping tail ...]\n"
    if head_block and max_chars > len(head_block) + len(marker) + 120:
        tail_budget = max_chars - len(head_block) - len(marker)
        return head_block + marker + assembled[-tail_budget:]
    if max_chars > 40:
        return "[...truncated head...]\n" + assembled[-(max_chars - 24):]
    return assembled[-max_chars:]


def extract_event_excerpt(text: str, *, kind: str = "issue", max_chars: int = 1200) -> dict[str, Any]:
    """Redact and extract structured high-signal context suited to the event kind."""
    cleaned = _redact_only(text)
    signals = _extract_signals(cleaned)
    orig_len = len(cleaned)
    if max_chars <= 0:
        return {
            "text": "",
            "truncated": bool(cleaned),
            "original_chars": orig_len,
            "strategy": "empty",
            "signals": signals,
            "redacted_full": cleaned,
        }
    if orig_len <= max_chars:
        return {
            "text": cleaned,
            "truncated": False,
            "original_chars": orig_len,
            "strategy": "full",
            "signals": signals,
            "redacted_full": cleaned,
        }

    if kind == "ci":
        excerpt = _render_ci_failure_excerpt(cleaned, max_chars)
        strategy = "ci_failure_extract"
    else:
        strategy = "head_tail"
        if max_chars < 160:
            excerpt = cleaned[:max_chars] + "...[truncated]"
        else:
            head_len = int(max_chars * 0.65)
            tail_len = max(40, max_chars - head_len)
            omitted = max(0, orig_len - head_len - tail_len)
            marker = f"\n...[omitted {omitted} chars]...\n"
            adj_head = max(40, head_len - len(marker) // 2)
            adj_tail = max(40, max_chars - adj_head - len(marker))
            excerpt = cleaned[:adj_head].rstrip() + marker + cleaned[-adj_tail:].lstrip()

    return {
        "text": excerpt,
        "truncated": True,
        "original_chars": orig_len,
        "strategy": strategy,
        "signals": signals,
        "redacted_full": cleaned,
    }


def spill_large_context_artifact(
    workspace: Path | None,
    name: str,
    redacted_text: str,
    *,
    threshold_chars: int = 2400,
) -> Path | None:
    """Persist oversized sanitized context into `<workspace>/context_artifacts/` outside repo worktree."""
    if workspace is None or not redacted_text or len(redacted_text) <= threshold_chars:
        return None
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name or "artifact.txt").strip("._") or "artifact.txt"
    artifacts_dir = Path(workspace) / "context_artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    target = artifacts_dir / safe_name
    tmp = artifacts_dir / f".{safe_name}.tmp"
    tmp.write_text(redacted_text, encoding="utf-8")
    tmp.replace(target)
    return target


class ThreadContextBuilder:
    """Builds bounded, redacted Thread snapshots for Router Slow Path and multi-turn Workers."""

    RESPONSE_JSON_SCHEMA: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["intent", "reason", "confidence"],
        "properties": {
            "intent": {
                "type": "string",
                "enum": ["develop", "update", "resume", "clarify", "ignore", "question", "progress", "inspect"],
            },
            "reason": {"type": "string", "maxLength": 500},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "requested_permissions": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["simulation.execute", "workspace.read", "workspace.write", "checks.run",
                             "workspace.delete", "commands.run", "mcp.access", "network.access"],
                },
            },
            "clarification_prompt": {"type": "string", "maxLength": 1000},
            "structured_plan": {"type": "string", "maxLength": 2000},
            "final_answer": {"type": "string", "maxLength": 2000},
            "subject": {"type": "string", "maxLength": 120},
        },
    }

    @classmethod
    def build_rolling_summary(
        cls,
        events: list[dict[str, Any]],
        tickets: list[dict[str, Any]] | None = None,
        existing_summary: str = "",
        max_chars: int = 900,
    ) -> str:
        """Build a deterministic structured rolling summary over older Thread events & Tickets."""
        if not events:
            return redact_sensitive_text(existing_summary, max_chars=max_chars) if existing_summary else ""

        first_text = ""
        all_signals: list[str] = []
        seen_sig: set[str] = set()
        kind_counts: dict[str, int] = {}

        for idx, ev in enumerate(events):
            k = str(ev.get("kind") or "event")
            kind_counts[k] = kind_counts.get(k, 0) + 1
            raw_txt = ""
            try:
                p = json.loads(ev.get("payload") or "{}")
                if isinstance(p, dict):
                    raw_txt = str(p.get("text") or "")
            except (ValueError, TypeError):
                raw_txt = str(ev.get("payload") or "")
            cleaned_txt = _redact_only(raw_txt)
            if idx == 0:
                first_text = redact_sensitive_text(cleaned_txt, max_chars=220).replace("\n", " ")
            for sig in _extract_signals(cleaned_txt, max_signals=5):
                if sig not in seen_sig:
                    seen_sig.add(sig)
                    all_signals.append(sig)

        counts_str = ", ".join(f"{k}:{v}" for k, v in sorted(kind_counts.items()))
        parts = [f"History ({len(events)} older events: {counts_str})."]
        if first_text:
            parts.append(f"Goal: {first_text}")

        if tickets:
            ticket_notes: list[str] = []
            for tk in tickets[-3:]:
                st = tk.get("execution_status") or tk.get("status") or "unknown"
                note = ""
                res_raw = tk.get("result")
                if res_raw:
                    try:
                        parsed = json.loads(res_raw) if isinstance(res_raw, str) else res_raw
                        if isinstance(parsed, dict) and parsed.get("summary"):
                            note = redact_sensitive_text(str(parsed["summary"]), max_chars=120)
                    except (ValueError, TypeError):
                        pass
                if not note and tk.get("error"):
                    note = redact_sensitive_text(str(tk["error"]), max_chars=120)
                tk_id = str(tk.get("id") or "")[:8]
                ticket_notes.append(f"{tk_id}[{st}]" + (f": {note}" if note else ""))
            if ticket_notes:
                parts.append("Prior Tickets: " + " | ".join(ticket_notes))

        if all_signals:
            parts.append("Key Signals: " + ", ".join(all_signals[:5]))

        summary = "\n".join(parts).strip()
        if len(summary) > max_chars:
            summary = summary[:max_chars] + "...[truncated]"
        return summary

    @classmethod
    def summarize_older_events(
        cls,
        events: list[dict[str, Any]],
        tickets: list[dict[str, Any]] | None = None,
        existing_summary: str = "",
        gateway: Any | None = None,
        max_chars: int = 900,
    ) -> str:
        """Produce a concise rolling summary, using LLM text completion when configured with deterministic fallback."""
        baseline = cls.build_rolling_summary(
            events,
            tickets=tickets,
            existing_summary=existing_summary,
            max_chars=max_chars,
        )
        if gateway is None or not callable(getattr(gateway, "complete_text", None)) or not events:
            return baseline

        transcript_lines: list[str] = []
        if existing_summary:
            transcript_lines.append(f"Previous Summary:\n{redact_sensitive_text(existing_summary, max_chars=500)}")
        for ev in events[-10:]:
            raw_txt = ""
            try:
                p = json.loads(ev.get("payload") or "{}")
                if isinstance(p, dict):
                    raw_txt = str(p.get("text") or "")
            except (ValueError, TypeError):
                raw_txt = str(ev.get("payload") or "")
            ex = extract_event_excerpt(raw_txt, kind=str(ev.get("kind") or "issue"), max_chars=260)
            transcript_lines.append(f"- #{ev.get('seq', '?')} [{ev.get('kind')}] ({ev.get('decision', '')}): {ex['text']}")
            if ev.get("final_answer"):
                transcript_lines.append("  Agent answer: " + redact_sensitive_text(ev["final_answer"], max_chars=500))
        if tickets:
            for tk in tickets[-3:]:
                st = tk.get("execution_status") or tk.get("status")
                transcript_lines.append(f"- Ticket {str(tk.get('id', ''))[:8]} status={st}")

        sys_prompt = (
            "Compress the engineering Thread history into a dense, factual rolling summary under 700 characters. "
            "Include: Goal, Key Actions/Decisions, Relevant Files/Errors, and Current State. Plain text only."
        )
        usr_prompt = "\n".join(transcript_lines)
        try:
            llm_summary = capture.invoke("summary", gateway.complete_text, sys_prompt, usr_prompt, max_tokens=300)
            cleaned = redact_sensitive_text(str(llm_summary or "").strip(), max_chars=max_chars)
            if cleaned:
                return cleaned
        except Exception:
            pass
        return baseline

    @classmethod
    def build_thread_snapshot(
        cls,
        thread_bundle: dict[str, Any] | None,
        max_events: int = 8,
        token_budget: int | None = None,
    ) -> dict[str, Any] | None:
        if not thread_bundle or not thread_bundle.get("thread"):
            return None
        thread = thread_bundle["thread"]
        tickets = thread_bundle.get("tickets") or []
        events = thread_bundle.get("events") or []

        latest_ticket = None
        if tickets:
            last = tickets[-1]
            latest_ticket = {
                "id": last.get("id"),
                "status": last.get("execution_status") or last.get("status"),
                "title": redact_sensitive_text(last.get("title") or "", max_chars=160),
                "attempt": last.get("attempt", 0),
            }

        recent_events: list[dict[str, Any]] = []
        for ev in events[-max_events:]:
            text_excerpt = ""
            actor = ""
            kind = str(ev.get("kind") or "issue")
            try:
                payload = json.loads(ev.get("payload") or "{}")
                if isinstance(payload, dict):
                    raw_text = str(payload.get("text") or "")
                    text_excerpt = extract_event_excerpt(raw_text, kind=kind, max_chars=500)["text"]
                    actor = str(payload.get("actor") or "")
            except (ValueError, TypeError):
                text_excerpt = ""
            recent_events.append({
                "seq": ev.get("seq"),
                "kind": kind,
                "decision": ev.get("decision"),
                "actor": actor,
                "text": text_excerpt,
                "received_at": ev.get("received_at"),
            })
            if ev.get("clarification_prompt"):
                recent_events[-1]["clarification_prompt"] = redact_sensitive_text(ev["clarification_prompt"], max_chars=500)
            if ev.get("final_answer"):
                recent_events[-1]["final_answer"] = redact_sensitive_text(ev["final_answer"], max_chars=2000)

        earlier_summary = str(thread.get("summary") or "").strip()
        if len(events) > max_events and not earlier_summary:
            earlier_summary = cls.build_rolling_summary(events[:-max_events], tickets=tickets, max_chars=700)
        elif earlier_summary:
            earlier_summary = redact_sensitive_text(earlier_summary, max_chars=900)

        snapshot: dict[str, Any] = {
            "thread_id": thread.get("id"),
            "external_key": thread.get("external_key"),
            "title": redact_sensitive_text(thread.get("title") or "", max_chars=160),
            "status": thread.get("status"),
            "last_branch": thread.get("last_branch"),
            "last_conversation_id": thread.get("last_conversation_id"),
            "latest_ticket": latest_ticket,
            "recent_events": recent_events,
        }
        if earlier_summary:
            snapshot["earlier_events_summary"] = earlier_summary

        # Enforce token budget by trimming oldest recent_events (preserving at least latest 2)
        if token_budget is not None and token_budget > 0:
            while len(snapshot["recent_events"]) > 2 and estimate_tokens(json.dumps(snapshot, ensure_ascii=False)) > token_budget:
                snapshot["recent_events"].pop(0)
            if "earlier_events_summary" in snapshot and estimate_tokens(json.dumps(snapshot, ensure_ascii=False)) > token_budget:
                snapshot["earlier_events_summary"] = redact_sensitive_text(snapshot["earlier_events_summary"], max_chars=300)
        return snapshot

    @classmethod
    def _trim_project_memory(cls, project_memory: dict[str, Any] | None, token_budget: int) -> dict[str, Any] | None:
        if not isinstance(project_memory, dict) or token_budget <= 0:
            return None
        trimmed = dict(project_memory)
        md_budget_chars = tokens_to_char_budget(int(token_budget * 0.45), str(trimmed.get("markdown_excerpt") or ""))
        if trimmed.get("markdown_excerpt"):
            trimmed["markdown_excerpt"] = redact_sensitive_text(str(trimmed["markdown_excerpt"]), max_chars=md_budget_chars)
        memories = list(trimmed.get("memories") or [])
        related = list(trimmed.get("related_tickets") or [])
        # Chain-of-recall nodes expand on the related tickets; trim them first.
        chain = list(trimmed.get("chain") or [])
        trimmed["memories"] = memories
        trimmed["related_tickets"] = related
        trimmed["chain"] = chain

        while estimate_tokens(json.dumps(trimmed, ensure_ascii=False)) > token_budget:
            if chain:
                chain.pop()
            elif len(related) > 1:
                related.pop()
            elif len(memories) > 1:
                memories.pop()
            elif trimmed.get("markdown_excerpt"):
                trimmed["markdown_excerpt"] = redact_sensitive_text(trimmed["markdown_excerpt"], max_chars=max(120, len(trimmed["markdown_excerpt"]) // 2))
                if len(trimmed["markdown_excerpt"]) <= 140:
                    trimmed["markdown_excerpt"] = ""
            elif related:
                related.pop()
            elif memories:
                memories.pop()
            else:
                break
        if not trimmed.get("markdown_excerpt") and not memories and not related and not chain:
            return None
        return trimmed

    @classmethod
    def build_router_prompt_bundle(cls, slow_input: SlowPathInput, token_budget: int = 3200) -> dict[str, Any]:
        system_prompt = (
            "Classify the requested action before considering thread state. "
            "Use progress only for status queries, with the given title or ID in subject, or empty for the current thread. "
            "Use question with final_answer for ordinary questions or advice. Use inspect only when "
            "repository access is requested, develop for implementation, update for an explicit amendment, "
            "resume for unfinished work. Extract subject literally without polite fillers. "
            "Use clarify for ambiguous requests or unverifiable conditions, ignore for noise. "
            "Report confidence from 0 to 1. The application resolves targets and execution. "
            "Never turn resume into new work, exceed permission_ceiling or disclose private context. "
            "Return one JSON object following response_schema."
        )

        fixed_overhead = estimate_tokens(system_prompt) + estimate_tokens(
            json.dumps(cls.RESPONSE_JSON_SCHEMA, indent=2),
        ) + 160
        available = max(400, int(token_budget) - fixed_overhead)
        raw_trigger = str(slow_input.event.get("text") or "")
        trigger_desired = max(300, estimate_tokens(raw_trigger))
        thread_raw = json.dumps(slow_input.thread_context, ensure_ascii=False) if slow_input.thread_context else ""
        thread_desired = estimate_tokens(thread_raw) if thread_raw else 0
        mem_raw = json.dumps(slow_input.project_memory, ensure_ascii=False) if slow_input.project_memory else ""
        mem_desired = estimate_tokens(mem_raw) if mem_raw else 0

        allocated = ContextBudget(available).allocate([
            BudgetSection("trigger", priority=1, desired_tokens=trigger_desired, min_tokens=300, max_tokens=2200),
            BudgetSection("thread_context", priority=2, desired_tokens=thread_desired, min_tokens=200, max_tokens=1400),
            BudgetSection("project_memory", priority=3, desired_tokens=mem_desired, min_tokens=150, max_tokens=1000),
        ])

        trigger_kind = str(slow_input.event.get("kind") or "issue")
        trigger_chars = max(300, tokens_to_char_budget(allocated["trigger"], raw_trigger))
        excerpt_info = extract_event_excerpt(raw_trigger, kind=trigger_kind, max_chars=trigger_chars)

        sanitized_event: dict[str, Any] = {
            "source": slow_input.event.get("source"),
            "kind": trigger_kind,
            "repository": slow_input.event.get("repository"),
            "actor": slow_input.event.get("actor"),
            "addressed": slow_input.event.get("addressed"),
            "thread_key": slow_input.event.get("thread_key"),
            "text": excerpt_info["text"],
        }
        if excerpt_info["truncated"]:
            sanitized_event["excerpt_strategy"] = excerpt_info["strategy"]
            sanitized_event["original_chars"] = excerpt_info["original_chars"]
        if excerpt_info["signals"]:
            sanitized_event["extracted_signals"] = excerpt_info["signals"]

        bounded_thread = slow_input.thread_context
        if isinstance(bounded_thread, dict) and allocated["thread_context"] > 0:
            if estimate_tokens(thread_raw) > allocated["thread_context"]:
                bounded_thread = dict(bounded_thread)
                events_list = list(bounded_thread.get("recent_events") or [])
                while len(events_list) > 2 and estimate_tokens(json.dumps({**bounded_thread, "recent_events": events_list}, ensure_ascii=False)) > allocated["thread_context"]:
                    events_list.pop(0)
                bounded_thread["recent_events"] = events_list
                if bounded_thread.get("earlier_events_summary") and estimate_tokens(json.dumps(bounded_thread, ensure_ascii=False)) > allocated["thread_context"]:
                    bounded_thread["earlier_events_summary"] = redact_sensitive_text(str(bounded_thread["earlier_events_summary"]), max_chars=300)

        user_payload: dict[str, Any] = {
            "trigger": sanitized_event,
            "thread_context": bounded_thread,
            "policy": {
                "permission_ceiling": list(slow_input.permission_ceiling),
                "auto_accept": slow_input.auto_accept,
                "proactive_kinds": list(slow_input.proactive_kinds),
                "allowed_decisions": list(slow_input.allowed_decisions),
            },
            "response_schema": cls.RESPONSE_JSON_SCHEMA,
        }
        if slow_input.project_memory and allocated["project_memory"] > 0:
            bounded_mem = cls._trim_project_memory(slow_input.project_memory, allocated["project_memory"])
            if bounded_mem:
                user_payload["project_memory"] = bounded_mem

        user_prompt = json.dumps(user_payload, ensure_ascii=False, indent=2)
        return {
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "response_schema": cls.RESPONSE_JSON_SCHEMA,
            "context_budget": {
                "total_tokens": int(token_budget),
                "allocated": allocated,
                "estimated_tokens": estimate_tokens(system_prompt) + estimate_tokens(user_prompt),
                "trigger_strategy": excerpt_info["strategy"],
            },
        }
