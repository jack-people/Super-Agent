"""Classify a failed/stuck attempt and decide a bounded, idempotent recovery action.

This is the program-side control logic required by HANDOFF Phase 4 items 2-3.
A model may suggest a diagnosis, but the decision here is deterministic and only
depends on verified state: failure category, worker liveness, authorization,
cancellation/pause, attempt budget, and dependency recovery.

Actions:
* ``RECOVER``        — requeue immediately (transient fault, dependency healthy).
* ``RECOVER_BACKOFF``— requeue only after ``retry_after_seconds`` (dependency not
                       yet confirmed healthy); consumes a bounded delay, not an attempt.
* ``ESCALATE_*``     — stop automatic recovery; require a human decision.
"""
from __future__ import annotations

from ..application.progress_evidence import (
    FAILURE_AUTHORIZATION,
    FAILURE_BUDGET,
    FAILURE_CONNECTION,
    FAILURE_DRIFT,
    FAILURE_LOOP,
    FAILURE_NONE,
    FAILURE_NO_CHANGES,
    FAILURE_TIMEOUT,
    FAILURE_UNKNOWN,
)

ACTION_RECOVER = "RECOVER"
ACTION_BACKOFF = "RECOVER_BACKOFF"
ACTION_ESCALATE = "ESCALATE"
ACTION_ESCALATE_DEADLOCK = "ESCALATE_DEADLOCK"
ACTION_ESCALATE_AUTH = "ESCALATE_AUTH"
ACTION_ESCALATE_CANCEL = "ESCALATE_CANCEL"
ACTION_ESCALATE_CONCURRENT = "ESCALATE_CONCURRENT"

# Transient faults are the only category eligible for automatic recovery.
_TRANSIENT = frozenset({FAILURE_CONNECTION, FAILURE_TIMEOUT})
# Terminal categories must never be auto-retried; they need a human decision.
_TERMINAL = frozenset({
    FAILURE_AUTHORIZATION, FAILURE_NO_CHANGES, FAILURE_LOOP,
    FAILURE_DRIFT, FAILURE_BUDGET,
})


def decide_recovery(
    *,
    failure_category,
    worker_alive: bool,
    authorization_valid: bool,
    cancel_requested: bool,
    paused: bool,
    awaiting_review: bool,
    attempt: int,
    max_attempts: int,
    dependency_recovered: bool = True,
    repeated_failure_deadlock: bool = False,
    base_seconds: float = 5.0,
    max_seconds: float = 60.0,
) -> dict:
    """Return ``{action, retry_after_seconds, task_status, reason}``.

    The function is pure so it can be unit-tested exhaustively and reused by
    both the SQLite and PostgreSQL paths. It never mutates state.
    """
    reason_parts = []

    # Hard stops take precedence over everything else: no auto-replay.
    if cancel_requested:
        return _decision(ACTION_ESCALATE_CANCEL, "cancelled", "task was cancelled", 0)
    if paused:
        return _decision(ACTION_ESCALATE, "paused", "task is paused; resume requires re-authorization", 0)
    if awaiting_review:
        return _decision(ACTION_ESCALATE, "ready_for_review", "task awaits human acceptance", 0)
    if not authorization_valid:
        return _decision(ACTION_ESCALATE_AUTH, "failed", "authorization is invalid or expired", 0)

    # Never start a second executor while one may still be running, or when the
    # previous command's result is unknown.
    if worker_alive:
        return _decision(ACTION_ESCALATE_CONCURRENT, "blocked", "executor still alive; concurrent replay forbidden", 0)

    # Repeated identical failure = a deadlock; more attempts only loop.
    if repeated_failure_deadlock:
        return _decision(ACTION_ESCALATE_DEADLOCK, "blocked", "repeated identical failure deadlock", 0)

    # Terminal categories never auto-retry.
    category = failure_category or FAILURE_NONE
    if category in _TERMINAL:
        return _decision(ACTION_ESCALATE, "blocked", f"terminal failure category: {category}", 0)

    # Attempt budget applies to all automatic recoveries.
    if attempt >= max_attempts:
        return _decision(ACTION_ESCALATE, "failed", "maximum attempts reached", 0)

    # Only a transient fault with a verified-healthy dependency is recoverable.
    if category not in _TRANSIENT:
        # Unknown/no-evidence failures are treated conservatively: escalate rather than replay blindly.
        return _decision(ACTION_ESCALATE, "blocked", f"non-transient failure category: {category}", 0)

    delay = _bounded_backoff(attempt, base_seconds, max_seconds)
    if dependency_recovered:
        return _decision(ACTION_RECOVER, "queued", f"transient {category}; dependency healthy", 0)
    # Dependency still down: wait (bounded backoff) without consuming an attempt.
    return _decision(ACTION_BACKOFF, "queued", f"transient {category}; dependency not yet available", delay)


def _bounded_backoff(attempt: int, base_seconds: float, max_seconds: float) -> float:
    """Exponential backoff, clamped to [0, max_seconds]. attempt is 1-based."""
    try:
        idx = max(0, int(attempt) - 1)
        base = max(0.0, float(base_seconds))
        cap = max(0.0, float(max_seconds))
    except (TypeError, ValueError):
        return 0.0
    value = min(cap, base * (2 ** min(idx, 20)))
    return round(value, 3)


def _decision(action, task_status, reason, retry_after_seconds) -> dict:
    return {
        "action": action,
        "task_status": task_status,
        "retry_after_seconds": retry_after_seconds,
        "reason": reason,
    }
