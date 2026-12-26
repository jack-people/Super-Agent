"""Bound worker concurrency per process and retain only aggregate lifecycle samples."""
from collections import defaultdict, deque
from contextlib import contextmanager
import os
import threading
import time

from ..infrastructure.traffic import percentiles


def cpu_count():
    try:
        if hasattr(os, "sched_getaffinity"):
            return max(1, len(os.sched_getaffinity(0)))
    except OSError:
        pass
    return getattr(os, "process_cpu_count", os.cpu_count)() or 1


def capacity(cfg, backend):
    cpus = cpu_count()
    slots = cfg.workers
    if cfg.worker_cpus_per_slot:
        slots = min(slots, max(1, cpus // cfg.worker_cpus_per_slot))
    if backend == "postgresql":
        slots = min(slots, cfg.postgres_pool_max_size - cfg.worker_pool_reserve)
    return {"configured": cfg.workers, "slots": slots, "cpus": cpus}


class WorkerMetrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.samples = defaultdict(lambda: deque(maxlen=256))
        self.active = 0
        self.peak = 0

    def record(self, name, start):
        elapsed = (time.perf_counter() - start) * 1000
        with self.lock:
            self.samples[name].append(elapsed)

    @contextmanager
    def phase(self, name):
        start = time.perf_counter()
        if name == "worker":
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            if name == "worker":
                with self.lock:
                    self.active -= 1
            self.record(name, start)

    def snapshot(self):
        with self.lock:
            samples = {k: list(v) for k, v in self.samples.items()}
            active, peak = self.active, self.peak
        return {"active": active, "peak": peak,
                "phases_ms": {k: dict(percentiles(v), samples=len(v)) for k, v in samples.items()}}


class IdleProbe:
    """Share fallback polling among idle slots. Explicit wake-ups bypass this gate."""
    def __init__(self):
        self.lock = threading.Lock()
        self.next_scan = 0.0

    def due(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_scan:
                return False
            self.next_scan = now + 0.25
            return True
