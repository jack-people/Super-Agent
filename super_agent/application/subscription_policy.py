"""Many-to-many subscription fan-out policy (Phase 5 item 3).

This module makes the multi-subscriber semantics explicit and testable without
changing the live single-target storage contract. It distinguishes:

    * ``observation`` events (CI results, read-only comments, status changes):
      may be fan-out to every eligible active subscriber of a Thread.
    * ``exclusive_write`` events (continuations, updates, fixes, management):
      must target exactly one Worker. Fan-out is never allowed for a write.

Cross-channel identity mapping and read-only boundaries are enforced through
injected values derived from Config, never from model output.
"""
from __future__ import annotations

from dataclasses import dataclass

OBSERVATION = "observation"
EXCLUSIVE_WRITE = "exclusive_write"

# Intents that carry a concrete execution target: never broadcast.
_WRITE_INTENTS = frozenset({
    "work", "fresh", "update", "resume", "restart", "manage",
    "inspect",  # read-only checks still consume a single Worker slot
})
# Event kinds that are passive observations by nature.
_OBSERVATION_KINDS = frozenset({"ci"})
# Direct interaction intents are handled synchronously, not via fan-out.
_DIRECT_INTENTS = frozenset({
    "progress", "cancel", "pause", "release", "mixed",
})


@dataclass(frozen=True)
class SubscriptionView:
    subscription_id: str
    thread_id: str
    assignment_id: str
    worker_id: str
    actor: str
    repository: str
    cursor_seq: int = 0
    status: str = "active"
    event_filter: str = "*"
    attempt_no: int = 0
    assignment_status: str = "running"

    @property
    def is_active(self) -> bool:
        return self.status == "active" and self.assignment_status == "running"

    def to_dict(self) -> dict:
        return {
            "subscription_id": self.subscription_id,
            "thread_id": self.thread_id,
            "assignment_id": self.assignment_id,
            "worker_id": self.worker_id,
            "actor": self.actor,
            "repository": self.repository,
            "cursor_seq": self.cursor_seq,
            "status": self.status,
            "event_filter": self.event_filter,
            "attempt_no": self.attempt_no,
            "assignment_status": self.assignment_status,
        }


def classify_event(event: dict, intent: str | None) -> str:
    """Classify an event as a shared observation or an exclusive write."""
    if intent in _DIRECT_INTENTS:
        return OBSERVATION  # handled synchronously; never fans out as a write
    if intent == "question":
        return OBSERVATION
    if event.get("kind") in _OBSERVATION_KINDS:
        return OBSERVATION
    if event.get("read_only") and intent not in _WRITE_INTENTS:
        return OBSERVATION
    return EXCLUSIVE_WRITE


def _filter_matches(sub: SubscriptionView, event: dict) -> bool:
    if sub.event_filter in ("*", "", None):
        return True
    return sub.event_filter == event.get("kind")


def _identity_allowed(sub: SubscriptionView, event: dict, identity_map: dict[str, str]) -> bool:
    """Cross-channel replies require an explicit actor mapping in both scopes."""
    source_actor = event.get("actor")
    if source_actor == sub.actor:
        return True
    # Cross-channel: identity_map maps an allowed actor -> external login.
    # A GitHub event from that login may be observed by the mapped subscriber.
    if event.get("source") == "github":
        return identity_map.get(sub.actor) == source_actor
    return False


def eligible_subscribers(
    subscriptions: list[SubscriptionView],
    event: dict,
    *,
    identity_map: dict[str, str] | None = None,
    thread_id: str | None = None,
) -> list[SubscriptionView]:
    """Return subscribers eligible to *observe* this event.

    Filters: active status, matching thread, event filter, repository scope,
    cross-channel identity mapping and read-only boundary.
    """
    mapping = identity_map or {}
    result: list[SubscriptionView] = []
    for sub in subscriptions:
        if not sub.is_active:
            continue
        if thread_id is not None and sub.thread_id != thread_id:
            continue
        if sub.repository != event.get("repository"):
            continue
        if not _filter_matches(sub, event):
            continue
        if not _identity_allowed(sub, event, mapping):
            continue
        result.append(sub)
    # Stable order: thread, then cursor (oldest first), then assignment id.
    result.sort(key=lambda s: (s.thread_id, s.cursor_seq, s.assignment_id))
    return result


def fanout(
    subscriptions: list[SubscriptionView],
    event: dict,
    intent: str | None,
    *,
    identity_map: dict[str, str] | None = None,
    thread_id: str | None = None,
) -> tuple[str, list[SubscriptionView]]:
    """Resolve delivery targets for an event.

    Returns ``(classification, targets)``. For ``EXCLUSIVE_WRITE`` the targets
    list has at most one element -- a write is NEVER broadcast. If multiple
    eligible workers exist, the most recently active subscriber (highest
    cursor_seq, then assignment_id) is selected deterministically and others
    are excluded; callers can detect ambiguity from the returned list length
    plus the candidate count via ``eligible_subscribers``.
    """
    classification = classify_event(event, intent)
    candidates = eligible_subscribers(
        subscriptions, event, identity_map=identity_map, thread_id=thread_id
    )
    if classification == OBSERVATION:
        return classification, candidates
    if not candidates:
        return classification, []
    # Exclusive write: pick exactly ONE target, never broadcast.
    target = max(candidates, key=lambda s: (s.cursor_seq, s.assignment_id))
    return classification, [target]


def write_has_ambiguous_targets(
    subscriptions,
    event,
    intent,
    *,
    identity_map: dict[str, str] | None = None,
    thread_id: str | None = None,
) -> bool:
    """True when an exclusive write has more than one eligible Worker.

    Callers should degrade to clarify rather than fan-out in this case.
    """
    classification, _ = fanout(
        subscriptions, event, intent, identity_map=identity_map, thread_id=thread_id
    )
    if classification != EXCLUSIVE_WRITE:
        return False
    candidates = eligible_subscribers(
        subscriptions, event, identity_map=identity_map, thread_id=thread_id
    )
    return len(candidates) > 1


@dataclass(frozen=True)
class FanoutResult:
    classification: str
    targets: tuple[str, ...]
    ambiguous_write: bool
    observation_coverage: float

    def to_dict(self) -> dict:
        return {
            "classification": self.classification,
            "targets": list(self.targets),
            "ambiguous_write": self.ambiguous_write,
            "observation_coverage": self.observation_coverage,
        }


@dataclass
class LifecycleDecision:
    subscription_id: str
    action: str  # "deliver" | "unsubscribe" | "expire"

    def to_dict(self) -> dict:
        return {"subscription_id": self.subscription_id, "action": self.action}


def lifecycle_check(sub: SubscriptionView, *, current_attempt: int | None = None) -> LifecycleDecision:
    """Decide whether a subscription is deliverable or should be cleaned up.

    Inactive subscriptions are unsubscribed; subscriptions bound to a stale
    attempt are expired. Each subscription's cursor is independent.
    """
    if sub.status != "active":
        return LifecycleDecision(sub.subscription_id, "unsubscribe")
    if sub.assignment_status != "running":
        return LifecycleDecision(sub.subscription_id, "expire")
    if current_attempt is not None and sub.attempt_no != current_attempt:
        return LifecycleDecision(sub.subscription_id, "expire")
    return LifecycleDecision(sub.subscription_id, "deliver")


def dedupe_key(thread_id: str, event_id: str) -> tuple[str, str]:
    """Per-thread dedupe identity, independent of any single subscription cursor."""
    return (thread_id, event_id)
