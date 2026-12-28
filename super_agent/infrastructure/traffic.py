"""Process-local HTTP budgets and bounded, low-cardinality telemetry."""
from collections import Counter, defaultdict, deque, OrderedDict
from contextvars import ContextVar
from hashlib import sha256
from math import ceil
from threading import RLock
import time

from ..model_roles import OPERATIONS

_current = ContextVar("request_capacity", default=None)
PROBES = ("/health/live", "/health/ready", "/health/read")
memory_mode = ContextVar("memory_mode", default="manual")


def count_event(store, name):
    traffic = getattr(store, "traffic", None)
    if traffic:
        traffic.count(name)


class Overloaded(RuntimeError):
    def __init__(self, status=429, retry_after=1, *, model_http_status=None):
        super().__init__("capacity unavailable")
        self.status, self.retry_after = status, retry_after
        self.model_http_status = model_http_status


def operation(method, path):
    if path in PROBES and method == "GET":
        return "probe"
    if method == "GET":
        if path.endswith("/stream"):
            return "sse"
        if path in ("/api/metrics", "/api/alerts", "/api/dependencies", "/api/logs"):
            return "diagnostic"
        return "query"
    if path.startswith(("/api/tasks/", "/api/jobs/")) and path.endswith(("/cancel", "/pause")):
        return "control"
    if path in ("/api/events", "/api/github/webhook", "/api/feishu/events", "/api/v1/tasks"):
        return "submit"
    if path.startswith("/api/auth/"):
        return "login"
    return "write"


def bind_project(project):
    """Called only after grant resolution, also from a FastAPI thread-pool copy of the context."""
    current = _current.get()
    if current is not None and project:
        current.project(project)


def percentiles(values):
    ordered = sorted(values)
    return {f"p{n}": round(ordered[ceil(len(ordered) * n / 100) - 1], 2) if ordered else None
            for n in (50, 95, 99)}


class Request:
    def __init__(self, traffic, method, path, listener):
        self.traffic = traffic
        self.operation = operation(method, path)
        self.label = listener + "." + self.operation
        self.start = traffic.clock()
        self.status = 500
        self.acquired = []
        self.project_bound = False
        self.closed = False
        self.token = _current.set(self)

    def admit(self, client):
        if self.operation != "probe":
            self.traffic.acquire(self, "global", "")
            self.traffic.acquire(self, "client", client)

    def project(self, identity):
        if not self.project_bound:
            self.traffic.acquire(self, "project", identity)
            self.project_bound = True

    def close(self):
        _current.reset(self.token)
        t = self.traffic
        with t.lock:
            self.closed = True
            for key in self.acquired:
                t.active[key] -= 1
                if not t.active[key]:
                    del t.active[key]
            now = t.clock()
            t.latency[self.label].append((now, (now - self.start) * 1000, self.status))
            counts = t.requests[self.label]
            counts["total"] += 1
            counts["errors"] += self.status >= 500
            counts["client_errors"] += 400 <= self.status < 500
            counts["limited"] += self.status == 429
            counts["unavailable"] += self.status == 503


class Traffic:
    def __init__(self, config, clock=time.monotonic):
        self.config, self.clock = config, clock
        self.lock = RLock()
        self.active = Counter()
        self.buckets = defaultdict(OrderedDict)
        self.requests = defaultdict(Counter)
        self.latency = defaultdict(lambda: deque(maxlen=2048))
        self.events = Counter()
        self.last = {}
        self.models = defaultdict(Counter)
        self.model_latency = defaultdict(lambda: deque(maxlen=256))
        self.blocked = {}
        self.trial = set()
        self.memory_cost = defaultdict(Counter)
        self.writable = True
        self.executor_available = True
        self.sample_deadline = None

    def can_write(self):
        return self.writable and (self.sample_deadline is None or time.monotonic() < self.sample_deadline)

    def ensure_writable(self):
        if not self.can_write():
            self.count("readiness_rejections")
            raise Overloaded(503)

    def count(self, name, n=1):
        with self.lock:
            self.events[name] += n
            if n:
                self.last[name] = self.clock()

    def recent(self, name, seconds=60):
        with self.lock:
            return name in self.last and self.clock() - self.last[name] < seconds

    def acquire(self, request, scope, identity):
        cfg, op = self.config, request.operation
        maximum = {
            "global": cfg.http_max_streams if op == "sse" else cfg.http_max_concurrent,
            "client": cfg.http_streams_per_client if op == "sse" else cfg.http_max_per_client,
            "project": cfg.http_streams_per_project if op == "sse" else cfg.http_max_per_project,
        }[scope]
        rate = {"query": cfg.http_read_per_minute, "diagnostic": cfg.http_read_per_minute,
                "control": cfg.http_control_per_minute}.get(op, cfg.http_submit_per_minute)
        key = (request.label, scope, sha256(str(identity).encode()).digest())
        with self.lock:
            if request.closed:
                raise Overloaded(503)
            if self.active[key] >= maximum:
                self.count("concurrency_rejections")
                self.count("concurrency_rejections_" + scope)
                raise Overloaded()
            if scope != "global":
                now = self.clock()
                # An influx of new senders must not exhaust the control/read buckets.
                buckets = self.buckets[request.label]
                while buckets and next(iter(buckets.values()))[0] <= now - 60:
                    buckets.popitem(last=False)
                if key not in buckets and len(buckets) >= 2048:
                    self.count("quota_capacity_rejections")
                    raise Overloaded(503)
                previous, credit = buckets.get(key, (now, rate))
                credit = min(rate, credit + (now - previous) * rate / 60)
                if credit < 1:
                    self.count("rate_rejections")
                    self.count("rate_rejections_" + scope)
                    raise Overloaded(429, max(1, ceil((1 - credit) * 60 / rate)))
                buckets[key] = (now, credit - 1)
                buckets.move_to_end(key)
            self.active[key] += 1
            request.acquired.append(key)

    def model_allowed(self, role):
        with self.lock:
            until, _ = self.blocked.get(role, (0, None))
            return self.can_write() and self.clock() >= until and role not in self.trial

    def before_model(self, role):
        self.ensure_writable()
        with self.lock:
            if role not in OPERATIONS:
                role = "other"
            if not self.model_allowed(role):
                self.count("model_paused")
                until, http_code = self.blocked.get(role, (0, None))
                raise Overloaded(503, max(1, ceil(until - self.clock())), model_http_status=http_code)
            if role in self.blocked:
                self.trial.add(role)
            return role, role in self.trial

    def cancel_trial(self, permit):
        role, testing = permit
        if testing:
            with self.lock:
                self.trial.discard(role)

    @staticmethod
    def _usage(metrics, inputs, outputs):
        metrics["attempts"] += 1
        if inputs is None or outputs is None:
            metrics["unknown_usage"] += 1
        else:
            metrics["input_tokens"] += inputs
            metrics["output_tokens"] += outputs

    def model_finished(self, permit, elapsed, status, http_code, inputs, outputs):
        role, testing = permit
        with self.lock:
            metrics = self.models[role]
            self._usage(metrics, inputs, outputs)
            if role == "memory":
                self._usage(self.memory_cost[memory_mode.get()], inputs, outputs)
            self.model_latency[role].append(elapsed)
            if testing:
                self.trial.discard(role)
            if status == "cancelled":
                return
            if status == "succeeded":
                if testing or role not in self.blocked:
                    self.blocked.pop(role, None)
                    metrics["consecutive_errors"] = 0
                return
            metrics["errors"] += 1
            metrics["consecutive_errors"] += 1
            if http_code == 402:
                self.count("model_payment_required")
            if testing or http_code in (401, 402, 403, 429) or (
                    metrics["consecutive_errors"] >= self.config.model_failure_threshold):
                self.blocked[role] = (self.clock() + self.config.model_cooldown_seconds, http_code)

    def snapshot(self):
        with self.lock:
            now = self.clock()
            active = {key[0]: n for key, n in self.active.items() if key[1] == "global"}
            http = {}
            for label in active.keys() | self.requests.keys():
                samples = [s for s in self.latency[label] if s[0] > now - 60]
                failures = sum(s[2] >= 500 for s in samples)
                http[label] = {**self.requests[label], "inflight": active.get(label, 0),
                               "samples": len(samples), "latency_ms": percentiles(s[1] for s in samples),
                               "error_percent": round(failures * 100 / len(samples), 2) if samples else None}
            models = {name: {**counts, "group": OPERATIONS.get(name, ("", "other", ""))[1],
                             "operation": OPERATIONS.get(name, ("", "", "other"))[2],
                             "latency_ms": percentiles(self.model_latency[name]),
                             "paused": name in self.blocked and not self.model_allowed(name),
                             "trial_due": name in self.blocked and self.model_allowed(name)}
                      for name, counts in self.models.items()}
            return {"http": http, "events": dict(self.events), "models": models,
                    "memory_cost": {mode: dict(counts) for mode, counts in self.memory_cost.items()},
                    "sse_connections": sum(v for k, v in active.items() if k.endswith(".sse"))}
