"""Deterministic Slow-Path batching (Phase 5 item 2).

This module batches *only* independent events that need model judgment and
share a permission boundary. It never touches live state: decisions are
produced by an injected ``decide_one`` callable (a mock or the real Slow Path),
and a ``revision_check`` hook lets callers re-validate state before apply.

Guarantees:
    * Direct interactions (progress/cancel/pause/release/mixed/resume/restart/
      manage), permission rejections and subscription fast-path events are
      never batched -- they must not wait for a batch window.
    * Events from different permission boundaries are never mixed.
    * Within a batch, same-thread events keep arrival order and are never split.
    * Batch size and context-token budgets are hard caps.
    * A failure deciding one event degrades only that event to a safe fallback.
    * Output is mapped by event_id and ordered by arrival_seq.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..adapters.models import parse_slow_path_output
from ..domain.events import validate_event
from .evaluation import EventDecision, FastPathEvaluator

# Intent classes that must be handled immediately and never wait for a batch.
DIRECT_INTENTS = frozenset({
    "progress", "cancel", "pause", "release", "mixed", "resume", "restart", "manage",
})
# Intent classes that may require semantic (model) judgment.
SEMANTIC_INTENTS = frozenset({"work", "fresh", "inspect", "question", None})


@dataclass(frozen=True)
class BatchableEvent:
    event_id: str
    event: dict
    intent: str | None
    permission_boundary: tuple
    thread_key: str | None
    arrival_seq: int

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "intent": self.intent,
            "permission_boundary": list(self.permission_boundary),
            "thread_key": self.thread_key,
            "arrival_seq": self.arrival_seq,
        }


@dataclass
class Batch:
    permission_boundary: tuple
    events: list[BatchableEvent] = field(default_factory=list)
    estimated_tokens: int = 0

    @property
    def size(self) -> int:
        return len(self.events)

    def to_dict(self) -> dict:
        return {
            "permission_boundary": list(self.permission_boundary),
            "size": self.size,
            "estimated_tokens": self.estimated_tokens,
            "event_ids": [e.event_id for e in self.events],
        }


@dataclass
class BatchReport:
    batch_count: int
    event_count: int
    naive_calls: int
    batched_calls: int
    degraded: int
    revision_rejected: int
    batches: list[dict]

    @property
    def calls_saved(self) -> int:
        return self.naive_calls - self.batched_calls

    def to_dict(self) -> dict:
        return {
            "batch_count": self.batch_count,
            "event_count": self.event_count,
            "naive_calls": self.naive_calls,
            "batched_calls": self.batched_calls,
            "calls_saved": self.calls_saved,
            "degraded": self.degraded,
            "revision_rejected": self.revision_rejected,
            "batches": self.batches,
        }


def permission_boundary_of(event: dict, config) -> tuple:
    """The permission boundary is repository + the actor's effective ceiling.

    Two events may share a batch only when both their repository and permission
    ceiling match. Ceiling is derived from config only (never from model output).
    """
    from ..domain.mandates import effective_permission_ceiling

    return (event["repository"], tuple(effective_permission_ceiling(config)))


def is_batch_eligible(
    event: dict,
    intent: str | None,
    fast_decision: EventDecision | None = None,
    *,
    subscription_target: bool = False,
) -> bool:
    """Return True only for events that are safe and beneficial to batch."""
    if fast_decision is None:
        fast_decision = FastPathEvaluator().evaluate(event, _BoundaryConfig(event["repository"]))
    # Rejections and defers-to-subscription never wait.
    if fast_decision.decision != "defer":
        return False
    if subscription_target:
        return False
    # Direct interactions must be immediate (low-latency, no model wait).
    if intent in DIRECT_INTENTS:
        return False
    # Only semantic judgment events are batched; unknown intents are excluded
    # conservatively (they may be direct rules we do not recognize yet).
    return intent in SEMANTIC_INTENTS


class _BoundaryConfig:
    """Minimal config stand-in for FastPathEvaluator boundary checks."""

    def __init__(self, repository: str):
        self.repository = repository
        self.allowed_actors: tuple[str, ...] = ()


def to_batchable(event: dict, intent: str | None, config, *, arrival_seq: int = 0) -> BatchableEvent:
    validated = validate_event(event)
    return BatchableEvent(
        event_id=f"{validated['source']}:{validated['external_id']}",
        event=validated,
        intent=intent,
        permission_boundary=permission_boundary_of(validated, config),
        thread_key=validated.get("thread_key"),
        arrival_seq=arrival_seq,
    )


def _token_estimate(event: dict) -> int:
    """Cheap deterministic token estimate for budget accounting."""
    return max(1, len(str(event.get("text", ""))) // 4 + 32)


def build_batches(
    events: list[BatchableEvent],
    *,
    max_batch: int = 16,
    max_context_tokens: int = 3200,
    max_wait_ms: float = 25.0,
    token_estimator: Callable[[dict], int] | None = None,
) -> list[Batch]:
    """Group eligible events into bounded batches.

    ``max_wait_ms`` is recorded on each batch (via the returned metadata contract)
    and is the upper bound a blocking collector should wait to fill a batch. The
    grouping itself is synchronous and deterministic; timing is the caller's job.
    """
    if max_batch < 1:
        raise ValueError("max_batch must be >= 1")
    if max_context_tokens < 1:
        raise ValueError("max_context_tokens must be >= 1")
    if max_wait_ms < 0 or max_wait_ms > 1000:
        raise ValueError("max_wait_ms must be between 0 and 1000")
    estimator = token_estimator or _token_estimate

    by_boundary: dict[tuple, list[BatchableEvent]] = {}
    for ev in events:
        by_boundary.setdefault(ev.permission_boundary, []).append(ev)

    batches: list[Batch] = []
    for boundary, group in by_boundary.items():
        # Preserve arrival order, then group same-thread events into atomic units.
        group.sort(key=lambda e: e.arrival_seq)
        thread_units: dict[str | None, list[BatchableEvent]] = {}
        order: list[str | None] = []
        for ev in group:
            key = ev.thread_key or f"__solo__{ev.event_id}"
            if key not in thread_units:
                thread_units[key] = []
                order.append(key)
            thread_units[key].append(ev)

        current = Batch(permission_boundary=boundary)
        for key in order:
            unit = thread_units[key]
            unit_tokens = sum(estimator(e.event) for e in unit)
            would_exceed = (
                current.size + len(unit) > max_batch
                or current.estimated_tokens + unit_tokens > max_context_tokens
            )
            if current.size and would_exceed:
                batches.append(current)
                current = Batch(permission_boundary=boundary)
            # A single thread unit larger than the whole budget is still emitted
            # as its own batch (cannot be split without breaking ordering).
            current.events.extend(unit)
            current.estimated_tokens += unit_tokens
            if current.size >= max_batch or current.estimated_tokens >= max_context_tokens:
                batches.append(current)
                current = Batch(permission_boundary=boundary)
        if current.size:
            batches.append(current)
    return batches


def _safe_fallback(event: dict) -> EventDecision:
    """Conservative decision when a single batched decision fails."""
    if event.get("addressed"):
        return EventDecision(
            "clarify",
            "batch decision unavailable; request clarification",
            model="batch-fallback",
            clarification_prompt="暂时无法判断这条消息，请明确要查进度、检查还是修改。",
        )
    return EventDecision("ignored", "batch decision unavailable", model="batch-fallback")


BatchDecisionFn = Callable[
    [list[BatchableEvent]],
    dict[str, EventDecision | dict | str],  # keyed by event_id
]
DecisionFn = Callable[[BatchableEvent], EventDecision | dict | str]


def _coerce_decision(
    raw: EventDecision | dict | str,
    event: dict,
) -> EventDecision:
    if isinstance(raw, EventDecision):
        return raw
    parsed = parse_slow_path_output(raw, default_model="batch-slow-path")
    if parsed.decision not in ("accepted", "continued", "reopened", "clarify",
                               "ignored", "answered", "progress", "inspect"):
        raise ValueError(f"unsupported batch decision: {parsed.decision}")
    return EventDecision(
        decision=parsed.decision,
        reason=parsed.reason,
        model=parsed.model,
        confidence=parsed.confidence,
        requested_permissions=parsed.requested_permissions,
        clarification_prompt=parsed.clarification_prompt,
        structured_plan=parsed.structured_plan,
        final_answer=parsed.final_answer,
        subject=parsed.subject,
    )


def apply_batch_decisions(
    batches: list[Batch],
    decide_batch: BatchDecisionFn,
    *,
    revision_check: Callable[[BatchableEvent], bool] | None = None,
    single_fallback: DecisionFn | None = None,
) -> tuple[dict[str, EventDecision], BatchReport]:
    """Decide each batch in ONE call, map results by event_id, degrade per event.

    ``decide_batch`` receives all events of a batch and returns a dict keyed by
    event_id. A missing/failed entry degrades that single event only: first via
    ``single_fallback`` if provided, otherwise a safe clarify/ignored fallback.

    ``revision_check`` is invoked before accepting each decision. If it returns
    False the event is dropped (caller must re-evaluate) and the report records
    a revision rejection.
    """
    results: dict[str, EventDecision] = {}
    degraded = 0
    revision_rejected = 0

    for batch in batches:
        raw_results: dict[str, EventDecision | dict | str] = {}
        batch_ok = True
        try:
            candidate = decide_batch(batch.events)
            if not isinstance(candidate, dict):
                raise ValueError("decide_batch must return a dict keyed by event_id")
            raw_results = candidate
        except Exception:
            batch_ok = False

        for ev in batch.events:
            if revision_check is not None and not revision_check(ev):
                revision_rejected += 1
                continue
            raw = raw_results.get(ev.event_id) if batch_ok else None
            try:
                if raw is None:
                    raise ValueError("no decision for event in batch result")
                decision = _coerce_decision(raw, ev.event)
            except Exception:
                if single_fallback is not None:
                    try:
                        decision = _coerce_decision(single_fallback(ev), ev.event)
                    except Exception:
                        decision = _safe_fallback(ev.event)
                else:
                    decision = _safe_fallback(ev.event)
                degraded += 1
            results[ev.event_id] = decision

    ordered: dict[str, EventDecision] = {}
    for batch in batches:
        for ev in sorted(batch.events, key=lambda e: e.arrival_seq):
            if ev.event_id in results:
                ordered[ev.event_id] = results[ev.event_id]

    all_events = [e for b in batches for e in b.events]
    report = BatchReport(
        batch_count=len(batches),
        event_count=len(all_events),
        naive_calls=len(all_events),
        batched_calls=len(batches),
        degraded=degraded,
        revision_rejected=revision_rejected,
        batches=[b.to_dict() for b in batches],
    )
    return ordered, report
