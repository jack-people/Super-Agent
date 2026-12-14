"""Deterministic discrete-event concurrency simulation (Phase 5 item 5).

Compares worker counts under synthetic load. This is a MODEL, not a live
benchmark: it estimates queueing behavior to guide configuration, and never
reads or changes the machine's real worker count.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

WORKER_COUNTS = (1, 2, 4, 8)


@dataclass(frozen=True)
class WorkerResult:
    workers: int
    throughput_per_min: float
    avg_wait_ms: float
    p95_wait_ms: float
    avg_service_ms: float
    worker_seconds: float
    completed: int


@dataclass
class ConcurrencyExperiment:
    scenario: dict
    results: list[dict]
    recommended_workers: int
    recommendation: str
    note: str

    def to_dict(self) -> dict:
        return asdict(self)


def _simulate(workers: int, arrival_rate_per_min: float, service_ms: float,
              duration_s: float, seed: int = 0) -> WorkerResult:
    """Single-server-per-worker queue with deterministic inter-arrival times.

    Uses a fixed deterministic jitter (no RNG) so results are reproducible.
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if arrival_rate_per_min <= 0 or service_ms <= 0 or duration_s <= 0:
        raise ValueError("load parameters must be positive")

    interarrival_s = 60.0 / arrival_rate_per_min
    service_s = service_ms / 1000.0
    n = max(1, int(duration_s / interarrival_s))

    # Deterministic availability times for each worker.
    available = [0.0] * workers
    waits: list[float] = []
    completions: list[float] = []

    for i in range(n):
        arrival = i * interarrival_s
        # Choose the worker that becomes free earliest (deterministic tie-break).
        w = min(range(workers), key=lambda k: (available[k], k))
        start = max(arrival, available[w])
        waits.append((start - arrival) * 1000.0)
        finish = start + service_s
        available[w] = finish
        if finish <= duration_s:
            completions.append(finish)

    ordered = sorted(waits)
    p95 = ordered[min(len(ordered) - 1, max(0, int(round(len(ordered) * 0.95)) - 1))]
    throughput = len(completions) / duration_s * 60.0
    worker_seconds = sum(max(0.0, t - 0.0) for t in available)  # busy+idle window proxy
    return WorkerResult(
        workers=workers,
        throughput_per_min=round(throughput, 2),
        avg_wait_ms=round(sum(waits) / len(waits), 3),
        p95_wait_ms=round(p95, 3),
        avg_service_ms=round(service_s * 1000.0, 3),
        worker_seconds=round(worker_seconds, 3),
        completed=len(completions),
    )


def run_concurrency_experiment(
    *,
    arrival_rate_per_min: float = 40.0,
    service_ms: float = 2500.0,
    duration_s: float = 600.0,
    worker_counts=WORKER_COUNTS,
) -> ConcurrencyExperiment:
    results = [
        asdict(_simulate(w, arrival_rate_per_min, service_ms, duration_s))
        for w in worker_counts
    ]
    # Recommendation: smallest worker count whose avg wait is within an
    # absolute tolerance of the best (largest) configuration, avoiding both
    # over-provisioning and a saturated single worker. A small absolute floor
    # (100ms) distinguishes "no queueing" (0ms) from severe backlog.
    best_wait = min(r["avg_wait_ms"] for r in results)
    tolerance = max(100.0, best_wait * 1.5)
    acceptable = [r for r in results if r["avg_wait_ms"] <= tolerance]
    recommended = min(r["workers"] for r in acceptable) if acceptable else results[-1]["workers"]
    rec = (
        f"Under the synthetic load ({arrival_rate_per_min:.0f} arrivals/min, "
        f"{service_ms:.0f}ms service), {recommended} Worker(s) keep average wait "
        f"within 1.5x of the best configuration. This is a simulation estimate; "
        f"verify against real load before changing production settings."
    )
    return ConcurrencyExperiment(
        scenario={
            "arrival_rate_per_min": arrival_rate_per_min,
            "service_ms": service_ms,
            "duration_s": duration_s,
            "worker_counts": list(worker_counts),
        },
        results=results,
        recommended_workers=recommended,
        recommendation=rec,
        note=(
            "Deterministic queueing model with fixed inter-arrival times and "
            "earliest-available Worker selection. No live service, no real "
            "benchmark; results are guidance only."
        ),
    )
