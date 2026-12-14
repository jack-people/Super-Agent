"""Offline, reproducible evaluation utilities.

This package is separate from ``application.evaluation`` (the runtime event
filter). It provides synthetic event replay and aggregate metrics so that
optimizations can be compared before/after without touching live services or
calling paid models.
"""
from .baseline import (
    SYNTHETIC_CASES,
    BaselineReport,
    CaseResult,
    ScenarioCase,
    build_case,
    compare_reports,
    percentile_ms,
    run_baseline,
)
from .batching_experiment import BatchExperiment, BatchWiringExperiment, run_batching_experiment, run_batching_wiring_experiment
from .fanout_experiment import FanoutExperiment, run_fanout_experiment
from .recall_experiment import RecallExperiment, run_recall_experiment
from .concurrency_experiment import ConcurrencyExperiment, run_concurrency_experiment

__all__ = [
    "SYNTHETIC_CASES",
    "ScenarioCase",
    "CaseResult",
    "BaselineReport",
    "build_case",
    "run_baseline",
    "compare_reports",
    "percentile_ms",
    "BatchExperiment",
    "run_batching_experiment",
    "BatchWiringExperiment",
    "run_batching_wiring_experiment",
    "FanoutExperiment",
    "run_fanout_experiment",
    "RecallExperiment",
    "run_recall_experiment",
    "ConcurrencyExperiment",
    "run_concurrency_experiment",
]
