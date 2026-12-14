"""Quantify Slow-Path batching savings against the Phase 5 baseline.

Compares, for the same synthetic semantic events:
    * naive: one Slow-Path model call per event;
    * batched: one model call per permission-boundary batch.

Model calls are counted with a deterministic in-process mock; no real or paid
model is invoked. Results are JSON-serializable for before/after comparison.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Callable

from ..application.batching import (
    apply_batch_decisions,
    build_batches,
    is_batch_eligible,
    to_batchable,
)
from ..application.evaluation import EventDecision, FastPathEvaluator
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
