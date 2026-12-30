"""Independent short maintenance loops. The database is the only cross-host scheduler state."""
import logging
import threading

from .. import journal_export
from ..infrastructure import consumer_leases as leases, journal_consumer, operational_metrics

logger = logging.getLogger(__name__)


class BackgroundConsumers:
    def __init__(self, store, config, ledger):
        self.store, self.config, self.ledger = store, config, ledger
        self.owner = leases.instance(store)
        self.ttl = config.consumer_lease_seconds
        self.stop = threading.Event()
        self.threads = []
        self.jobs = {}
        if "rsi" in config.consumer_jobs:
            self.jobs["rsi"] = (("rsi", "maintenance", "v1", config.repository), 15)
        # Retention and shared samples cover the same database as the existing
        # maintenance queries. Accounting follows the ledger, not the launch directory.
        if "cleanup" in config.consumer_jobs:
            self.jobs["cleanup"] = (leases.CLEANUP_KEY, 300)
        if "monitor" in config.consumer_jobs:
            self.jobs["monitor"] = (leases.MONITOR_KEY, config.monitor_interval_seconds)
        if "reconcile" in config.consumer_jobs and ledger is not None:
            partition = ledger.id if ledger.postgres else "local"
            self.jobs["reconcile"] = (leases.budget_key(partition), 300)
        if "export" in config.consumer_jobs and config.journal_export_enabled:
            _, key = journal_export.destination(config)
            self.jobs["export"] = (key, 1)

    def claim(self, job):
        key, interval = self.jobs[job]
        with self.store.tx() as db:
            return leases.acquire(db, key, self.owner, self.ttl, interval=interval)

    def execute(self, job, lease):
        lease.check_scope(self.store, self.jobs[job][0])
        if job == "rsi":
            from ..rsi.observations import consume
            return consume(self.store, self.config, lease=lease)
        if job == "monitor":
            return operational_metrics.publish_journal(self.store, lease)
        if job == "cleanup":
            return journal_consumer.recover(self.store, lease=lease)
        if job == "export":
            return journal_export.publish(self.store, self.config, lease)
        if job == "reconcile":
            return self.ledger.reconcile(lease=lease)
        raise ValueError("unknown consumer")

    def _run(self, job):
        interval = self.jobs[job][1]
        while not self.stop.is_set():
            try:
                lease = self.claim(job)
                if lease:
                    self.execute(job, lease)
            except Exception:
                # An ambiguous commit must be resolved by inspecting durable state.
                # Leave the claim to expire instead of clearing a successor's lease.
                self.store.traffic.count("consumer_" + job + "_failures")
                logger.warning("Background consumer deferred job=%s", job)
            self.stop.wait(min(interval, self.ttl / 3))

    def start(self):
        for job in self.jobs:
            thread = threading.Thread(target=self._run, args=(job,), name="consumer-" + job, daemon=True)
            thread.start()
            self.threads.append(thread)

    def close(self):
        self.stop.set()
        for thread in self.threads:
            thread.join()
