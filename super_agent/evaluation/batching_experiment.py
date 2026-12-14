"""Quantify Slow-Path batching savings against the Phase 5 baseline.

Compares, for the same synthetic semantic events:
    * naive: one Slow-Path model call per event;
    * batched: one model call per permission-boundary batch.

Model calls are counted with a deterministic in-process mock; no real or paid
model is invoked. Results are JSON-serializable for before/after comparison.
"""
from __future__ import annotations

import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from typing import Callable

from ..application.batching import (
    apply_batch_decisions,
    build_batches,
    is_batch_eligible,
    to_batchable,
)
from ..application.evaluation import EventDecision, EvaluationPipeline, FastPathEvaluator
from ..application.intent import local_intent
from .baseline import SYNTHETIC_CASES, _default_config


@dataclass
class BatchExperiment:
    sample_count: int
    eligible_count: int
    naive_calls: int
    batched_calls: int
    calls_saved: int
    batch_count: int
    degraded: int
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


def _eligible_events(config):
    fast = FastPathEvaluator()
    selected = []
    for case in SYNTHETIC_CASES:
        event = case.to_event(len(selected))
        intent, _ = local_intent(event)
        if is_batch_eligible(event, intent, fast.evaluate(event, config)):
            selected.append(to_batchable(event, intent, config, arrival_seq=len(selected)))
    return selected


def run_batching_experiment(
    config_factory: Callable | None = None,
    *,
    max_batch: int = 8,
) -> BatchExperiment:
    cfg = (config_factory or _default_config)()
    eligible = _eligible_events(cfg)
    batches = build_batches(eligible, max_batch=max_batch)

    def decide_one(ev):
        # A deterministic stand-in for a real Slow Path model call.
        return EventDecision("inspect", "experiment decision", model="batch-mock", confidence=0.9)

    def decide_batch(group):
        return {ev.event_id: decide_one(ev) for ev in group}

    _, report = apply_batch_decisions(batches, decide_batch)
    return BatchExperiment(
        sample_count=len(SYNTHETIC_CASES),
        eligible_count=len(eligible),
        naive_calls=report.naive_calls,
        batched_calls=report.batched_calls,
        calls_saved=report.calls_saved,
        batch_count=report.batch_count,
        degraded=report.degraded,
        note=(
            "naive_calls counts one model call per batch-eligible semantic event; "
            "batched_calls counts one call per permission-boundary batch. "
            "Direct interactions, permission rejections and subscription fast-path "
            "events are excluded from both and never wait for a batch."
        ),
    )


@dataclass
class BatchWiringExperiment:
    """Before/after comparison of the wired Router Slow Path with batching off and on."""

    events: int
    concurrency_limit: int
    naive_calls: int
    batched_calls: int
    calls_saved: int
    naive_p50_ms: float
    naive_p95_ms: float
    batched_p50_ms: float
    batched_p95_ms: float
    largest_batch: int
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


class _SimulatedGateway:
    """In-process stand-in for a rate-limited model provider; never performs network I/O."""

    model_name = "batch-wiring-simulated-gateway"

    def __init__(self, *, base_ms: float = 30.0, per_trigger_ms: float = 8.0, concurrency_limit: int = 2):
        self.base = base_ms / 1000.0
        self.per_trigger = per_trigger_ms / 1000.0
        self._slots = threading.Semaphore(concurrency_limit)
        self._lock = threading.Lock()
        self.calls = 0
        self.largest_batch = 0

    def evaluate_trigger(self, prompt_bundle, slow_input):
        event_ids = prompt_bundle.get("event_ids") or []
        with self._slots:
            with self._lock:
                self.calls += 1
                self.largest_batch = max(self.largest_batch, len(event_ids) or 1)
            # One request costs a fixed part plus a small part per extra trigger.
            time.sleep(self.base + self.per_trigger * max(0, len(event_ids) - 1))
        if not event_ids:
            return {"intent": "inspect", "reason": "simulated single decision", "confidence": 0.9}
        return {"decisions": [
            {"event_id": event_id, "intent": "inspect", "reason": "simulated batched decision", "confidence": 0.9}
            for event_id in event_ids
        ]}


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _run_wiring(events: list[dict], config) -> tuple[int, int, list[float]]:
    gateway = _SimulatedGateway()
    pipeline = EvaluationPipeline(model_gateway=gateway)
    start = threading.Barrier(len(events) + 1)
    latencies: list[float] = [0.0] * len(events)

    def one(index: int, event: dict) -> None:
        start.wait()
        t0 = time.perf_counter()
        pipeline.evaluate(event, config)
        latencies[index] = (time.perf_counter() - t0) * 1000.0

    with ThreadPoolExecutor(max_workers=len(events)) as pool:
        futures = [pool.submit(one, index, event) for index, event in enumerate(events)]
        start.wait()
        for future in futures:
            future.result()
    return gateway.calls, gateway.largest_batch, latencies


def run_batching_wiring_experiment(
    config_factory: Callable | None = None,
    *,
    event_count: int = 12,
    concurrency_limit: int = 2,
) -> BatchWiringExperiment:
    """Measure the real ``EvaluationPipeline`` with batching disabled and enabled.

    ``event_count`` independent semantic events are released at the same instant
    against a simulated provider that serves at most ``concurrency_limit`` requests
    at once and whose request time grows only slightly with batch size.
    """
    cfg = (config_factory or _default_config)()
    pool = [ev.event for ev in _eligible_events(cfg)]
    if not pool:
        raise ValueError("no batch-eligible synthetic events")
    events = [dict(pool[index % len(pool)], external_id=f"wiring-{index}") for index in range(event_count)]

    def config_with(**overrides):
        return replace(cfg, **overrides)

    naive_calls, _, naive_latencies = _run_wiring(events, config_with(batching_wait_ms=0.0))
    batched_calls, largest, batched_latencies = _run_wiring(events, config_with(batching_wait_ms=25.0, batching_max_batch=4))
    return BatchWiringExperiment(
        events=event_count,
        concurrency_limit=concurrency_limit,
        naive_calls=naive_calls,
        batched_calls=batched_calls,
        calls_saved=naive_calls - batched_calls,
        naive_p50_ms=round(_percentile(naive_latencies, 0.5), 2),
        naive_p95_ms=round(_percentile(naive_latencies, 0.95), 2),
        batched_p50_ms=round(_percentile(batched_latencies, 0.5), 2),
        batched_p95_ms=round(_percentile(batched_latencies, 0.95), 2),
        largest_batch=largest,
        note=(
            "Both runs use the real EvaluationPipeline against an in-process simulated provider "
            "(2 concurrent requests, fixed cost plus a small per-trigger cost). Latencies are "
            "milliseconds from simultaneous release to decision."
        ),
    )
