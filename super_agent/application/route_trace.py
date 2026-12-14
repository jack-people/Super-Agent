"""Redacted per-event routing trace (Phase 5 item 5).

A bounded collector that records *metadata only* about routing decisions:
intent, candidate rules, matched rule, decision, fallback reason and timings.
All free text is redacted at collection time and event IDs are hashed, so raw
private messages, credentials and model reasoning never enter the buffer.
"""
from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import asdict, dataclass, field

from .context_builder import redact_sensitive_text


@dataclass(frozen=True)
class RouteTrace:
    event_key: str          # hashed event id prefix, never the raw id
    intent: str | None
    candidates: tuple[str, ...]
    matched_rule: str
    decision: str
    fallback_reason: str
    decision_ms: float
    receipt_ms: float
    model_calls: int

    def to_dict(self) -> dict:
        data = asdict(self)
        data["candidates"] = list(self.candidates)
        return data


class RouteTraceCollector:
    """In-memory bounded ring buffer of redacted routing traces.

    ``record()`` accepts raw-ish metadata and sanitizes it at the source. The
    collector is thread-safe enough for single-process use (append/snapshot are
    O(1)/O(n) and do not hold references to caller data).
    """

    def __init__(self, max_records: int = 200):
        if max_records < 1:
            raise ValueError("max_records must be >= 1")
        self.max_records = max_records
        self._records: deque[RouteTrace] = deque(maxlen=max_records)

    @staticmethod
    def hash_event_id(event_id: str | None) -> str:
        raw = str(event_id or "")
        return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]

    def record(
        self,
        *,
        event_id: str | None,
        intent: str | None,
        candidates,
        matched_rule: str,
        decision: str,
        fallback_reason: str = "",
        decision_ms: float = 0.0,
        receipt_ms: float = 0.0,
        model_calls: int = 0,
    ) -> RouteTrace:
        trace = RouteTrace(
            event_key=self.hash_event_id(event_id),
            intent=self._safe(intent, 40),
            candidates=tuple(self._safe(c, 40) for c in (candidates or ()))[:12],
            matched_rule=self._safe(matched_rule, 80),
            decision=self._safe(decision, 40),
            fallback_reason=self._safe(fallback_reason, 160),
            decision_ms=round(float(decision_ms), 3),
            receipt_ms=round(float(receipt_ms), 3),
            model_calls=max(0, int(model_calls)),
        )
        self._records.append(trace)
        return trace

    @staticmethod
    def _safe(value, max_chars: int) -> str:
        if value is None:
            return ""
        return redact_sensitive_text(str(value), max_chars=max_chars)

    def snapshot(self) -> list[dict]:
        return [t.to_dict() for t in self._records]

    def clear(self) -> None:
        self._records.clear()

    def __len__(self) -> int:
        return len(self._records)
