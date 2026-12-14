"""Classify verifiable task progress for the Section 6 Watchdog (Phase 4).

The runtime records three distinct signals about a running attempt:

* **liveness** — ``heartbeat_at`` (the worker process is still reporting);
* **output** — ``last_output_bytes`` (bytes were produced, possibly a repeated log);
* **effective progress** — ``effective_progress_at`` plus the structured evidence
  produced by this module (a code change, a test-result change, a recoverable
  snapshot, or a read-only conclusion).

A heartbeat or a repeated log line is deliberately *not* effective progress.
Only evidence appropriate to the task kind advances ``effective_progress_at``.
"""
from __future__ import annotations

from ..application.context_builder import redact_sensitive_text

# Evidence types that count as effective progress.
EVIDENCE_CODE_CHANGES = "code_changes"
EVIDENCE_TEST_RESULTS = "test_results"
EVIDENCE_SNAPSHOT = "snapshot"
EVIDENCE_CONCLUSION = "conclusion"
EVIDENCE_NONE = "none"

# Decisions that represent read-only work, where zero file changes is acceptable.
_READONLY_DECISIONS = frozenset({"inspect", "question", "progress", "answered"})

# Failure categories surfaced to operators. Keep values stable: they are stored.
FAILURE_NONE = "none"
FAILURE_NO_CHANGES = "no_changes"
FAILURE_CONNECTION = "connection"
FAILURE_TIMEOUT = "timeout"
FAILURE_AUTHORIZATION = "authorization"
FAILURE_LOOP = "loop"
FAILURE_DRIFT = "drift"
FAILURE_BUDGET = "budget"
FAILURE_UNKNOWN = "unknown"


def _has_test_results(result: dict) -> bool:
    """Detect a changed test result without assuming a rigid schema."""
    for key in ("test_results", "tests_changed", "test_summary", "verification"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, (list, dict)) and value:
            return bool(value)
    return False


def classify_failure_category(error=None, block_reason=None) -> str:
    """Map free-form error/block text to a stable, low-cardinality category."""
    text = " ".join(str(part or "") for part in (error, block_reason)).lower()
    if not text.strip():
        return FAILURE_NONE
    if "no_file_changes" in text or "no file change" in text or "零变更" in text or "没有可验收" in text:
        return FAILURE_NO_CHANGES
    if "connection" in text or "network" in text or "sandbox" in text or "unreachable" in text:
        return FAILURE_CONNECTION
    if "timeout" in text or "timed out" in text or "超时" in text:
        return FAILURE_TIMEOUT
    if "mandate" in text or "authoriz" in text or "permission" in text or "forbidden" in text or "授权" in text:
        return FAILURE_AUTHORIZATION
    if "loop" in text or "repetitive" in text or "soft_loop" in text or "重复" in text:
        return FAILURE_LOOP
    if "drift" in text or "偏离" in text or "goal_drift" in text:
        return FAILURE_DRIFT
    if "max_attempt" in text or "attempt" in text and "limit" in text or "次数上限" in text:
        return FAILURE_BUDGET
    return FAILURE_UNKNOWN


def classify_progress_evidence(result=None, decision=None, *, error=None, block_reason=None) -> dict:
    """Return structured, JSON-serialisable evidence for one attempt.

    ``effective`` is True only when the task kind has the evidence it needs:
    a read-only task needs a conclusion, while a development task needs a code
    change, a test-result change, or a recoverable snapshot. Repeated output and
    bare heartbeats never produce effective evidence (``evidence_type`` stays
    ``none``) because this function is fed the terminal result, not log bytes.
    """
    result = result if isinstance(result, dict) else {}
    readonly = decision in _READONLY_DECISIONS or bool(result.get("readonly"))
    changed = result.get("changed_files")
    changed_files = changed if isinstance(changed, list) else []

    evidence_type = EVIDENCE_NONE
    effective = False

    if readonly:
        if (
            result.get("final_answer")
            or result.get("summary")
            or result.get("artifact")
            or result.get("conclusion")
        ):
            evidence_type = EVIDENCE_CONCLUSION
            effective = True
    else:
        if changed_files:
            evidence_type = EVIDENCE_CODE_CHANGES
            effective = True
        elif _has_test_results(result):
            evidence_type = EVIDENCE_TEST_RESULTS
            effective = True
        elif result.get("snapshot_id") or result.get("snapshot_uri"):
            evidence_type = EVIDENCE_SNAPSHOT
            effective = True

    category = classify_failure_category(error, block_reason)
    # A development task that finished with no evidence is a no-change outcome,
    # even when no explicit error was recorded.
    if not readonly and not effective and category == FAILURE_NONE:
        category = FAILURE_NO_CHANGES

    raw_step = result.get("current_step") or result.get("summary") or ""
    current_step = redact_sensitive_text(str(raw_step), max_chars=160) if raw_step else ""

    return {
        "evidence_type": evidence_type,
        "effective": effective,
        "readonly": readonly,
        "current_step": current_step,
        "failure_category": category,
        "repeat_count": 0,
        "mode": str(result.get("mode") or "")[:32],
    }


def evidence_signature(evidence: dict) -> str:
    """Stable key used to count consecutive repeats of the same outcome."""
    if not isinstance(evidence, dict):
        return EVIDENCE_NONE
    return "{}:{}".format(
        evidence.get("evidence_type") or EVIDENCE_NONE,
        evidence.get("failure_category") or FAILURE_NONE,
    )
