"""Concurrent Slow-Path batching collector (Phase 6 item 4).

Wraps a :class:`~super_agent.ports.models.ModelGateway` so that independent
semantic evaluations which arrive within a short window and share a permission
boundary are answered by a single model call.

Guarantees:
    * Only events that already reached the model Slow Path are considered. Direct
      interactions (progress/cancel/pause/...) and subscription fast-path events are
      handled earlier by the Router and never get here, so they never wait.
    * Events from different permission boundaries (repository + permission ceiling)
      are never mixed in one request.
    * Wait time, batch size and context budget are hard caps. A batch that ends up
      with one event is sent with its original, unmodified prompt.
    * Results are mapped back by ``event_id``. A missing or invalid entry fails only
      that event, so the caller's own per-event fallback logic handles it.
"""
from __future__ import annotations

from ..infrastructure import capture, journal
import json
import threading
import time
from dataclasses import dataclass, replace

from ..adapters.models import _extract_json_object
from ..ports.models import SlowPathInput
from .context_builder import estimate_tokens
from .intent import local_intent

MAX_OUTPUT_TOKENS = 8192

BATCH_INSTRUCTION = (
    "The user message contains {n} independent triggers. Evaluate every trigger on its own, "
    "using only that trigger's own thread_context and project_memory; never mix context between triggers. "
    "Return one JSON object {{\"decisions\": [{{\"event_id\": \"<id>\", ...}}, ...]}} with exactly one entry per "
    "trigger, each entry carrying its trigger event_id and otherwise following response_schema."
)


@dataclass(frozen=True)
class BatchingPolicy:
    enabled: bool
    wait_ms: float
    max_batch: int
    max_context_tokens: int

    @classmethod
    def from_config(cls, config) -> "BatchingPolicy":
        return cls(
            enabled=bool(getattr(config, "batching_enabled", True)),
            wait_ms=float(getattr(config, "batching_wait_ms", 25.0)),
            max_batch=int(getattr(config, "batching_max_batch", 4)),
            max_context_tokens=int(getattr(config, "batching_max_context_tokens", 6400)),
        )

    @property
    def active(self) -> bool:
        """Batching only waits when a window, a batch size above one and the flag are all set."""
        return self.enabled and self.max_batch > 1 and self.wait_ms > 0

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "wait_ms": self.wait_ms,
            "max_batch": self.max_batch,
            "max_context_tokens": self.max_context_tokens,
            "active": self.active,
        }


@dataclass
class _Member:
    event_id: str
    prompt_bundle: dict
    slow_input: SlowPathInput
    payload: dict
    tokens: int
    boundary: tuple
    thread_key: str | None
    client: object = None
    scope: object = None
    parent: str | None = None
    role: str = "router"
    result: object = None
    error: BaseException | None = None


@dataclass
class _Group:
    boundary: tuple
    max_batch: int
    max_context_tokens: int
    members: list[_Member]
    done: threading.Event

    @property
    def size(self) -> int:
        return len(self.members)

    @property
    def tokens(self) -> int:
        return sum(m.tokens for m in self.members)


def _parse_user_prompt(prompt_bundle: dict) -> dict | None:
    try:
        payload = json.loads(prompt_bundle["user_prompt"])
    except Exception:
        return None
    return payload if isinstance(payload, dict) and "trigger" in payload else None


def _with_event_id(schema) -> dict:
    if not isinstance(schema, dict):
        return {"type": "object"}
    properties = dict(schema.get("properties") or {})
    properties.setdefault("event_id", {"type": "string"})
    required = ["event_id"] + [name for name in (schema.get("required") or []) if name != "event_id"]
    return {**schema, "required": required, "properties": properties}


def build_batch_prompt(members: list[_Member]) -> dict | None:
    """Merge per-event prompt bundles into one request, or return None when they cannot be merged.

    Every member prompt is already redacted and budget-bounded by the Router. The
    merged request drops the repeated ``policy`` / ``response_schema`` blocks, tags
    each trigger with its ``event_id`` and asks for one decision per trigger.
    """
    if not members:
        return None
    first = members[0]
    system = first.prompt_bundle.get("system_prompt")
    if not isinstance(system, str) or not system:
        return None
    if any(m.prompt_bundle.get("system_prompt") != system for m in members):
        return None
    policy = first.payload.get("policy")
    if any(m.payload.get("policy") != policy for m in members):
        return None
    schema = first.payload.get("response_schema") or first.prompt_bundle.get("response_schema")
    triggers = [
        {"event_id": m.event_id, **{k: v for k, v in m.payload.items() if k not in ("policy", "response_schema")}}
        for m in members
    ]
    user_payload = {
        "triggers": triggers,
        "policy": policy,
        "response_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["decisions"],
            "properties": {"decisions": {"type": "array", "items": _with_event_id(schema)}},
        },
    }
    return {
        "system_prompt": system + "\n" + BATCH_INSTRUCTION.format(n=len(members)),
        "user_prompt": json.dumps(user_payload, ensure_ascii=False, indent=2),
        "response_schema": user_payload["response_schema"],
        "event_ids": [m.event_id for m in members],
    }


def map_batch_response(raw, members: list[_Member]) -> dict[str, dict]:
    """Map one batched model response back to members by ``event_id``.

    Entries carrying a known ``event_id`` are matched by id. Entries without a
    usable id fill the remaining members in order. Members left without an entry
    are absent from the result so the caller degrades only that event.
    """
    if isinstance(raw, str):
        data = _extract_json_object(raw)
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError("Unsupported batch response type")
    items = data.get("decisions")
    if not isinstance(items, list):
        raise ValueError("batch response has no decisions array")

    known = {m.event_id for m in members}
    results: dict[str, dict] = {}
    unassigned: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        event_id = item.get("event_id")
        if isinstance(event_id, str) and event_id in known and event_id not in results:
            results[event_id] = item
        else:
            unassigned.append(item)
    for member in members:
        if member.event_id not in results and unassigned:
            results[member.event_id] = unassigned.pop(0)
    return results


class BatchCollector:
    """Thread-safe batching wrapper implementing the ModelGateway interface.

    ``gateway`` and ``policy`` are supplied by the owner before each use. The
    collector instance must be shared across concurrent requests for batching to
    happen; a lone request always behaves like an unbatched call.
    """

    collects_batch = True

    def __init__(self, gateway=None, policy: BatchingPolicy | None = None):
        self.gateway = gateway
        self.policy = policy or BatchingPolicy(enabled=False, wait_ms=0.0, max_batch=1, max_context_tokens=1000)
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._open: dict[tuple, _Group] = {}
        self._sequence = 0
        self._metrics = {
            "events": 0,
            "solo_calls": 0,
            "batch_calls": 0,
            "batched_events": 0,
            "calls_saved": 0,
            "largest_batch": 0,
            "missing_results": 0,
            "failed_batches": 0,
        }

    @property
    def model_name(self):
        return getattr(self.gateway, "model_name", "batch-collector")

    def snapshot(self) -> dict:
        with self._lock:
            return {"policy": self.policy.to_dict(), **self._metrics}

    def bind(self, client, role):
        # A concurrent request can select a different model while this member waits.
        from functools import partial
        from types import SimpleNamespace
        return SimpleNamespace(collects_batch=True, model_name=client.model_name,
                               evaluate_trigger=partial(self.evaluate_trigger, client=client, role=role))

    def evaluate_trigger(self, prompt_bundle: dict, slow_input: SlowPathInput, *, client=None, role=None):
        event = slow_input.event
        scope = journal.current()
        role = role or ("tool_planner" if "observations" in (prompt_bundle.get("user_prompt") or "") else "router")
        payload = _parse_user_prompt(prompt_bundle)
        policy = self.policy
        # Imported lazily: batching.py imports this package's evaluation module.
        from .batching import SEMANTIC_INTENTS

        eligible = (policy.active and payload is not None and "observations" not in payload
                    and local_intent(event)[0] in SEMANTIC_INTENTS)
        with self._lock:
            self._metrics["events"] += 1
            self._sequence += 1
            member = _Member(
                event_id=f"e{self._sequence}",
                prompt_bundle=prompt_bundle,
                slow_input=slow_input,
                payload=payload or {},
                tokens=estimate_tokens(str(prompt_bundle.get("user_prompt") or "")),
                boundary=(event.get("repository"), tuple(slow_input.permission_ceiling), event.get("actor"),
                          event.get("source"), event.get("project_id"), scope.project if scope else None,
                          id(scope.store) if scope else None,
                          role, getattr(client, "provider", None), getattr(client, "model_name", None),
                          getattr(client, "profile_id", None), getattr(client, "profile_version", None)),
                client=client,
                scope=scope, role=role,
                thread_key=event.get("thread_key"),
            )
        if not eligible:
            with self._lock:
                self._metrics["solo_calls"] += 1
            return capture.invoke(role, (client or self.gateway).evaluate_trigger, prompt_bundle, slow_input)
        return self._collect(member)

    # -- collection -----------------------------------------------------------------

    def _collect(self, member: _Member) -> object:
        policy = self.policy
        with self._condition:
            group = self._open.get(member.boundary)
            joinable = (
                group is not None
                and group.size < group.max_batch
                and group.tokens + member.tokens <= group.max_context_tokens
            )
            if joinable:
                group.members.append(member)
                self._condition.notify_all()
                leader = False
            else:
                group = _Group(
                    boundary=member.boundary,
                    max_batch=policy.max_batch,
                    max_context_tokens=policy.max_context_tokens,
                    members=[member],
                    done=threading.Event(),
                )
                self._open[member.boundary] = group
                leader = True
            if leader:
                self._wait_for_fill(group, policy.wait_ms / 1000.0)
                if self._open.get(group.boundary) is group:
                    del self._open[group.boundary]
                self._condition.notify_all()
        if leader:
            self._run(group)
        elif not group.done.wait(timeout=self._follower_timeout()):
            member.error = RuntimeError("batch leader did not finish in time")
        if member.error is not None:
            raise member.error
        return member.result

    def _wait_for_fill(self, group: _Group, wait_seconds: float) -> None:
        deadline = time.monotonic() + wait_seconds
        while group.size < group.max_batch and group.tokens < group.max_context_tokens:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._condition.wait(timeout=remaining)

    def _follower_timeout(self) -> float:
        timeout = getattr(self.gateway, "timeout", None)
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            return max(30.0, float(timeout) * 4)
        return 180.0

    def _run(self, group: _Group) -> None:
        try:
            if group.size == 1:
                self._solo(group.members[0])
            else:
                self._run_batch(group)
        except BaseException as exc:  # defensive: never leave followers waiting
            for member in group.members:
                if member.error is None and member.result is None:
                    member.error = exc
        finally:
            group.done.set()

    def _solo(self, member: _Member) -> None:
        with self._lock:
            self._metrics["solo_calls"] += 1
        with journal.bind(member.scope):
            member.result = capture.invoke(member.role, (member.client or self.gateway).evaluate_trigger,
                                           member.prompt_bundle, member.slow_input)

    def _run_batch(self, group: _Group) -> None:
        from .batching import BatchableEvent, build_batches

        # build_batches hands the raw event dict to the estimator, so key by identity.
        tokens = {id(m.slow_input.event): m.tokens for m in group.members}
        events = [
            BatchableEvent(
                event_id=m.event_id, event=m.slow_input.event, intent=None,
                permission_boundary=group.boundary, thread_key=m.thread_key, arrival_seq=index,
            )
            for index, m in enumerate(group.members)
        ]
        batches = build_batches(
            events,
            max_batch=group.max_batch,
            max_context_tokens=group.max_context_tokens,
            token_estimator=lambda raw: tokens[id(raw)],
        )
        by_id = {m.event_id: m for m in group.members}
        for batch in batches:
            part = [by_id[ev.event_id] for ev in batch.events]
            merged = build_batch_prompt(part)
            if merged is None:
                for member in part:
                    self._solo(member)
                continue
            slow_input = replace(
                part[0].slow_input,
                event={"batch_size": len(part), "events": [m.slow_input.event for m in part]},
                thread_context=None,
                project_memory=None,
            )
            with self._lock:
                self._metrics["batch_calls"] += 1
                self._metrics["batched_events"] += len(part)
                self._metrics["calls_saved"] += len(part) - 1
                self._metrics["largest_batch"] = max(self._metrics["largest_batch"], len(part))
            try:
                raw = self._call_gateway(merged, slow_input, part, part[0].client)
                results = map_batch_response(raw, part)
            except Exception as exc:
                with self._lock:
                    self._metrics["failed_batches"] += 1
                for member in part:
                    member.error = exc
                    capture.batch_result(member)
                continue
            for member in part:
                item = results.get(member.event_id)
                if not isinstance(item, dict):
                    with self._lock:
                        self._metrics["missing_results"] += 1
                    member.error = ValueError("model response has no decision for this event")
                else:
                    member.result = item
                capture.batch_result(member)

    def _call_gateway(self, prompt_bundle: dict, slow_input: SlowPathInput, members, client=None):
        size = len(members)
        gateway = client or self.gateway
        if size > 1 and client:
            # A single shared provider total cannot be assigned to any one task.
            from copy import copy
            gateway = copy(client)
            gateway.usage_observer = gateway.observe = None
        base = getattr(gateway, "max_tokens", None)
        scaled = isinstance(base, int) and not isinstance(base, bool) and base > 0 and size > 1
        if scaled:
            # More triggers need proportionally more output tokens; restored after the call.
            gateway.max_tokens = min(MAX_OUTPUT_TOKENS, base * size)
        try:
            return capture.invoke(members[0].role, gateway.evaluate_trigger,
                                  prompt_bundle, slow_input, members=members)
        finally:
            if scaled:
                gateway.max_tokens = base
