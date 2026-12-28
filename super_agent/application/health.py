"""Role-aware health and transition alerts. HTTP probes never run dependency checks."""
from collections import deque
import logging
from pathlib import Path
import shutil
import threading
from time import monotonic
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure import operational_metrics
from ..infrastructure.interactions import record
from ..runtime import delivery_storage as assets
from ..infrastructure.dependency_probe import DOCKER, MODEL_SERVICE, OPENSANDBOX

logger = logging.getLogger(__name__)


def saturated(pool):
    return pool.get("closed") or (pool.get("pool_max", 0) > 0 and pool["active"] >= pool["pool_max"])


class ServiceMonitor:
    def __init__(self, app):
        self.app = app
        self.cfg = app.engine.config
        self.role = self.cfg.runtime_role
        self.stop = threading.Event()
        self.thread = None
        self.lock = threading.Lock()
        self.active = {}
        self.history = deque(maxlen=100)
        self.sample = {}
        self.updated = None
        self.seen = False
        self.previous = {}
        self.ttl = max(self.cfg.monitor_interval_seconds * 3, self.cfg.dependency_probe_timeout_seconds * 2 + 3)

    def start(self):
        if not self.thread:
            self._record_changes(["service.started"])
            self.thread = threading.Thread(target=self._loop, name="service-monitor", daemon=True)
            self.thread.start()

    def close(self):
        if self.stop.is_set():
            return
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
            self._record_changes(["service.stopped"])

    def _record_changes(self, kinds):
        """Only journal transitions, never probe data, error text or credentials."""
        if not kinds:
            return
        try:
            with self.app.store.tx() as db:
                for kind in kinds:
                    record(db, source="service_monitor", key=uuid.uuid4().hex,
                           kind=kind + "." + self.role, repository=self.cfg.repository)
        except Exception:
            # A database outage must not prevent the monitor from publishing its live state.
            self.app.traffic.count("journal_write_failures")

    def _loop(self):
        while not self.stop.is_set():
            try:
                self.refresh()
            except Exception:
                self.app.traffic.writable = False
                self._publish({}, {"monitor_failed": "critical"})
            self.stop.wait(self.cfg.monitor_interval_seconds)

    def _running(self):
        if not self.thread:
            return True  # Explicit refresh in a standalone diagnostic.
        if self.role != "worker":
            if (any(not t.is_alive() for t in self.app.consumers.threads)
                    or self.app.memory_scheduler is not None and not self.app.memory_scheduler.running):
                return False
            if not self.app.inbox.running or not all(t and t.is_alive() for t in (
                    self.app.watchdog.thread, self.app.outbox.thread, self.app.jobs.thread)):
                return False
        if self.role in ("all", "worker"):
            return any(t.is_alive() for t in self.app.workers.threads)
        return True

    def _fresh(self):
        return self.updated is not None and monotonic() - self.updated <= self.ttl

    def ready(self):
        if self.stop.is_set() or saturated(self.app.store.database_metrics()):
            return False
        with self.lock:
            return self._fresh() and not any(a["severity"] == "critical" for a in self.active.values())

    def alerts(self):
        with self.lock:
            return {"active": list(self.active.values()), "history": list(self.history), "fresh": self._fresh()}

    def snapshot(self):
        pool = self.app.store.database_metrics()
        with self.lock:
            sample = self.sample
        result = {"role": self.role, "ready": self.ready(), "database": pool, "sample": sample,
                  "alerts": self.alerts(), **self.app.traffic.snapshot()}
        if self.role in ("all", "worker"):
            result["workers"] = self.app.workers.snapshot()
        return result

    def _publish(self, sample, issues):
        when = now()
        transitions = []
        with self.lock:
            self.sample = {"at": when, **sample}
            self.updated = monotonic()
            self.app.traffic.sample_deadline = self.updated + self.ttl
            # Lack of evidence after a failed sample is not a recovery.
            for source, names in (("budget", ("budget_unconfirmed",)),
                                  ("queues", ("backlog", "heartbeat_late", "receipt_review", "job_review", "job_expired")),
                                  ("journal", ("memory_review", "journal_incomplete", "journal_backlog"))):
                if sample.get(source) is None:
                    for name in names:
                        if name in self.active:
                            issues[name] = self.active[name]["severity"]
            for name in sorted(self.active.keys() - issues.keys()):
                transitions.append({**self.active.pop(name), "state": "resolved", "at": when})
            for name, severity in sorted(issues.items()):
                if name not in self.active or self.active[name]["severity"] != severity:
                    item = {"code": name, "severity": severity, "state": "open", "at": when}
                    self.active[name] = item
                    transitions.append(item)
            self.history.extend(transitions)
        for item in transitions:
            logger.warning("service_alert code=%s severity=%s state=%s",
                           item["code"], item["severity"], item["state"])
        if self.thread and not issues.keys() & {"database_unavailable", "database_pressure", "schema_mismatch"}:
            self._record_changes(["alert." + a["state"] + "." + a["code"] for a in transitions])

    def refresh(self):
        issues = {}
        try:
            sample = operational_metrics.collect(self.app, self.seen)
        except Exception:
            sample = {}
            issues["database_unavailable"] = "critical"
        budget = sample.get("budget")
        if sample.get("replication", {}).get("protected") is False:
            issues["replication_unprotected"] = "critical"
        if sample.get("schema") is False:
            issues["schema_mismatch"] = "critical"
        if sample.get("schema") and not budget:
            issues["ledger_unavailable"] = "critical"
        if budget:
            self.seen |= budget.get("created", False)
            if (budget.get("unknown") or budget.get("disputed") or budget.get("stale")
                    or (budget["backend"] == "sqlite" and budget["pending"])):
                issues["budget_unconfirmed"] = "warning"
        try:
            free = min(shutil.disk_usage(path).free for path in (self.app.state_dir, self.app.budget_dir))
            if self.cfg.delivery_storage:
                root = Path(self.cfg.artifact_store_dir or self.app.state_dir / "snapshots").expanduser().absolute()
                volumes = {"snapshots": root, "output": self.app.outputs.root,
                           "workspaces": self.app.state_dir / "workspaces"}
                if self.cfg.managed_workspace_root:
                    volumes["projects"] = Path(self.cfg.managed_workspace_root).expanduser().absolute()
                space = {name: assets.available(path) for name, path in volumes.items()}
                sample["storage_free_bytes"] = space
                free = min(free, *space.values())
                usage = {}
                for project, policy in self.cfg.delivery_storage.items():
                    used = sum(assets.inventory(assets.vault(root, project), sampling=True).values())
                    limit = policy["quota_bytes"]
                    usage[project] = {"bytes": used, "quota_bytes": limit, "remaining_bytes": max(0, limit-used)}
                    if used * 10 >= limit * 8:
                        issues["delivery_quota_high"] = "warning"
                    if "export_quota_bytes" in policy:
                        try:
                            copies = assets.export_usage(assets.vault(self.app.outputs.root, project, copies=True))
                            usage[project].update(export_bytes=copies, export_quota_bytes=policy["export_quota_bytes"])
                            if copies * 10 >= policy["export_quota_bytes"] * 8:
                                issues["delivery_export_quota_high"] = "warning"
                        except (UserError, OSError):
                            # A user editing a copy must not take the service offline.
                            issues["delivery_export_usage_unknown"] = "warning"
                sample["delivery_storage"] = usage
            sample["free_mb"] = free // (1024 * 1024)
            if sample["free_mb"] < self.cfg.monitor_disk_min_mb:
                issues["storage_low"] = "critical"
            elif self.cfg.delivery_storage and sample["free_mb"] < 2 * self.cfg.monitor_disk_min_mb:
                issues["storage_warning"] = "warning"
        except (OSError, UserError):
            issues["storage_unavailable"] = "critical"
        if not self._running():
            issues["service_loop_stopped"] = "critical"
        self.app.traffic.writable = "critical" not in issues.values()
        if self.stop.is_set():
            return
        try:
            deps = {s.name: s.healthy for s in self.app.dependency_probe.statuses()
                    if s.required and s.name in (DOCKER, OPENSANDBOX, MODEL_SERVICE)}
            sample["dependencies"] = deps
            self.app.traffic.executor_available = all(deps.get(name, True) for name in (DOCKER, OPENSANDBOX))
            if self.role == "worker" and not deps.get(MODEL_SERVICE, True):
                self.app.traffic.executor_available = False
            for name, healthy in deps.items():
                if not healthy:
                    issues[name + "_unavailable"] = "critical" if self.role == "worker" else "warning"
        except Exception:
            issues["dependency_probe_failed"] = "critical" if self.role == "worker" else "warning"
            self.app.traffic.executor_available = False
        owner = getattr(self.app.store, "coordinator", None)
        if owner and not owner.heartbeat(not any(v == "critical" for v in issues.values())):
            self.app.traffic.writable = False
            issues["coordinator_lost"] = "critical"
        self._warnings(sample, issues)
        self._publish(sample, issues)

    def _warnings(self, sample, issues):
        queues = sample.get("queues", {})
        if (max(queues.get("oldest_message_seconds") or 0, queues.get("oldest_task_seconds") or 0)
                >= self.cfg.monitor_queue_age_seconds
                or queues.get("messages", 0) + queues.get("queued_tasks", 0) >= self.cfg.inbox_max_pending):
            issues["backlog"] = "warning"
        if queues.get("stale_workers") or queues.get("late_assignments"):
            issues["heartbeat_late"] = "warning"
        if queues.get("needs_review"):
            issues["receipt_review"] = "warning"
        if queues.get("jobs_for_review"):
            issues["job_review"] = "warning"
        if queues.get("expired_jobs"):
            issues["job_expired"] = "warning"
        journal = sample.get("journal")
        if sample.get("expired_consumer_leases"):
            issues["consumer_lease_expired"] = "warning"
        if sample.get("schema") and journal is None:
            issues["journal_unavailable"] = "warning"
        if journal:
            if journal["memory_trials_for_review"] or journal["memory_log_review"]:
                issues["memory_review"] = "warning"
            if journal["missing_bodies"] or journal["missing_attempts"] or journal["unknown_attempts"]:
                issues["journal_incomplete"] = "warning"
            if journal["cleanup_due"] or journal["pending_exports"]:
                issues["journal_backlog"] = "warning"
        pool = self.app.store.database_metrics()
        if saturated(pool) or any(pool.get(k, 0) > self.previous.get(k, 0)
                                  for k in ("acquire_timeouts", "lock_timeouts", "disconnects", "rejected")):
            issues["database_pressure"] = "warning"
        self.previous = pool
        traffic = self.app.traffic
        stats = traffic.snapshot()
        if any(m["paused"] or m["trial_due"] for m in stats["models"].values()):
            issues["model_paused"] = "warning"
        if traffic.recent("model_payment_required"):
            issues["model_payment_required"] = "warning"
        for key in ("worker_lease_failures", "inbox_lease_failures", "journal_write_failures",
                    "heartbeat_failures", "attempt_not_started", "queue_rejections", "rate_rejections",
                    "concurrency_rejections", "quota_capacity_rejections", "delivery_storage_blocked"):
            if traffic.recent(key):
                issues[key] = "warning"
        for label, values in stats["http"].items():
            if values["samples"] < 10 or label.endswith((".sse", ".probe")):
                continue
            if values["error_percent"] >= self.cfg.monitor_error_percent:
                issues["http_errors"] = "warning"
            if values["latency_ms"]["p95"] >= self.cfg.monitor_latency_ms:
                issues["http_slow"] = "warning"
