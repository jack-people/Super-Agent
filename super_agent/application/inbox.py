"""Durable manual intake. The process-local event is only a wake-up hint."""
from __future__ import annotations

from ..infrastructure.traffic import Overloaded, bind_project, count_event
from dataclasses import dataclass
import json
import logging
import threading
import time

from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import validate_event
from ..infrastructure import inbox_store as receipts
from ..infrastructure import service_accounts
from ..infrastructure.projects import active_for_admission
from . import directives
from .channel_scope import apply_channel_project
from .evaluation import FastPathEvaluator
from .router import Router


class ReceiptConflict(UserError):
    pass


class ReceiptUnavailable(UserError):
    def __init__(self):
        super().__init__("receipt not found")


def _resolve(db, config, event):
    """Check access before deduplication, including inherited project bindings."""
    if event["source"] != "manual" or FastPathEvaluator().evaluate(event, config).decision == "rejected":
        raise ReceiptUnavailable()
    try:
        event = dict(apply_channel_project(config, event))
    except UserError:
        raise ReceiptUnavailable() from None
    key = event.get("thread_key")
    thread = Router._find_thread(db, key)
    if thread:
        if not Router._thread_accessible(db, thread, event):
            raise ReceiptUnavailable()
        binding = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?",
                             (thread["id"],)).fetchone()
        if binding and binding["project_id"]:
            event["project_id"] = binding["project_id"]
        event["thread_key"] = thread["external_key"] or "thread:" + thread["id"]
    if Router._authorized_project(db, event) is False:
        raise ReceiptUnavailable()
    return event, thread["id"] if thread else None


def _decided(db, event):
    return db.execute("SELECT * FROM events WHERE source=? AND external_id=?",
                      (event["source"], event["external_id"])).fetchone()


def _check_match(row, event):
    if (row["principal_id"], row["repository"], row["project_id"]) != (
            event["actor"], event["repository"], event.get("project_id")):
        raise ReceiptUnavailable()
    if (row["normalization_version"] != receipts.NORMALIZATION_VERSION or
            row["payload_digest"] != receipts.digest(receipts.encode(event))):
        raise ReceiptConflict("external_id already exists with a different payload")


def _public(db, row, *, duplicate=False):
    out = {key: row[key] for key in ("receipt_id", "source", "external_id", "thread_key", "actor", "project_id")}
    if row["status"] == "completed":
        out.update(json.loads(row["result_json"]), status="completed")
    elif row["status"] in ("failed", "needs_review"):
        review = row["status"] == "needs_review"
        out.update(decision="error", status="failed", error_code=row["error_code"], needs_review=review,
                   error="处理结果待核实，请勿重复发送。" if review else "消息未完成处理，请检查请求和授权。")
    else:
        out.update(status="processing", decision="received", accepted=True)
    items = directives.deliveries(db, row["receipt_id"])
    if items:
        out["directives"] = items
    if row["error_code"] == "retry_wait":
        out["retry_at"] = row["lease_until"]
    out["duplicate"] = bool(duplicate or out.get("duplicate"))
    return out


@dataclass(frozen=True)
class Delivery:
    inbox: MessageInbox
    claim: dict

    def controls(self, db):
        return directives.deliveries(db, self.claim["receipt_id"])

    def superseded(self, db):
        return db.execute(
            "SELECT 1 FROM message_inbox m JOIN task_directives d ON d.receipt_id=m.receipt_id "
            "WHERE m.ordering_key=? AND m.sequence>? AND d.kind IN ('pause','hold','cancel','readonly','revoke') "
            "LIMIT 1", (self.claim["ordering_key"], self.claim["sequence"])).fetchone() is not None

    def newer_control(self, db, task_id):
        # Explicit ticket IDs may be used from another conversation. Compare
        # receipt origin versions under the task lock, never wall clocks.
        self.inbox.store.lock_task(db, task_id)
        return db.execute(
            "SELECT 1 FROM task_directives d JOIN message_inbox m ON m.receipt_id=d.receipt_id "
            "JOIN interaction_versions v ON v.interaction_id=m.interaction_id "
            "JOIN interaction_versions prior ON prior.scope_id=v.scope_id "
            "WHERE prior.interaction_id=? AND d.task_id=? AND v.source_version>prior.source_version "
            "AND d.kind IN ('pause','hold','cancel','readonly','revoke') LIMIT 1",
            (self.claim["interaction_id"], task_id)).fetchone() is not None

    def check(self, db, event):
        row = self.inbox.repository.current(db, self.claim)
        resolved, _ = _resolve(db, self.inbox.engine.config, event)
        _check_match(row, resolved)
        if service_accounts.reserved(resolved) and not service_accounts.can_execute(
                db, row["actor"], row["project_id"], row["repository"], receipt_id=row["receipt_id"]):
            raise ReceiptUnavailable()
        return row

    def complete(self, db, event, event_id, result):
        # Recheck after admission work as a long transaction may outlive a lease.
        row = self.check(db, event)
        receipts.transition(db, row, "completed", result=result, event_id=event_id)

    def complete_duplicate(self, db, event, result):
        self.complete(db, event, _decided(db, event)["id"], result)


class ServiceIntake:
    """The standalone API gets this writer only, with no claim or dispatch path."""

    def __init__(self, store, config):
        self.store = store
        self.config = config

    def wake(self):
        signals = getattr(self.store, "queue_wake", None)
        if signals:
            signals.publish()

    def _capacity(self, db, event):
        # PostgreSQL serializes the final admission check, SQLite already holds BEGIN IMMEDIATE.
        traffic = getattr(self.store, "traffic", None)
        if not traffic:
            return
        traffic.ensure_writable()
        # One more row suffices to prove overload. Keep the lock and count in
        # separate statements so an admission that waited sees the previous commit.
        staged = self.store.backend == "postgresql"
        self.store.lock_event_key(db, "capacity", "message_inbox")
        cfg = self.config
        limit = cfg.inbox_max_pending + staged
        isolation = "current_setting('transaction_isolation') AS isolation," if staged else ""
        row = db.execute(
            f"SELECT {isolation} count(*) AS total, count(CASE WHEN actor=? THEN 1 END) AS client_count, "
            "count(CASE WHEN project_id=? THEN 1 END) AS project_count FROM ("
            "SELECT actor,project_id FROM message_inbox WHERE status IN ('queued','processing','needs_review') "
            "UNION ALL SELECT actor,project_id FROM tasks WHERE status='queued' LIMIT ?) pending",
            (event["actor"], event.get("project_id"), limit)).fetchone()
        if staged and row["isolation"] != "read committed":
            # A transaction-wide snapshot can miss the preceding lock holder.
            traffic.count("queue_isolation_failures")
            raise Overloaded(503)
        if row["total"] >= limit:
            traffic.count("queue_rejections")
            traffic.count("queue_rejections_global")
            raise Overloaded(503)
        if cfg.runtime_role == "api" and row["total"] >= cfg.api_offline_max_pending + staged:
            from ..infrastructure.coordinator import available
            if not available(db, cfg.repository):
                traffic.count("coordinator_unavailable")
                raise Overloaded(503)
        client_full = row["client_count"] >= cfg.inbox_client_max_pending + staged
        if client_full or row["project_count"] >= cfg.inbox_project_max_pending + staged:
            traffic.count("queue_rejections")
            traffic.count("queue_rejections_client" if client_full else "queue_rejections_project")
            raise Overloaded()

    def _insert(self, db, event, thread_id, existing):
        if not existing and (traffic := getattr(self.store, "traffic", None)):
            traffic.ensure_writable()
        key = event.get("thread_key")
        topic = receipts.encode([event["repository"], "thread" if key else "message", key or event["external_id"]])
        self.store.lock_thread_key(db, "inbox:" + topic)
        if key:
            # Cover the interval before Router creates the first thread binding.
            prior = db.execute(
                "SELECT actor,project_id FROM message_inbox WHERE ordering_key=? "
                "AND status IN ('queued','processing','needs_review') ORDER BY sequence LIMIT 1",
                (topic,)).fetchone()
            if prior and (prior["actor"], prior["project_id"]) != (event["actor"], event.get("project_id")):
                raise ReceiptUnavailable()
        admit = None
        if not existing:
            if event.get("project_id") and not active_for_admission(db, self.store.backend, event["project_id"]):
                raise ReceiptUnavailable()
            if self.store.backend == "postgresql":
                admit = self._capacity
            else:
                self._capacity(db, event)
        row = receipts.insert(db, event, topic, thread_id,
                              historical_at=existing["created_at"] if existing else None, admit=admit)
        if existing:
            result = Router._duplicate(db, event, existing["payload"])
            receipts.transition(db, row, "completed", result=result, event_id=existing["id"])
            row = receipts.by_id(db, row["receipt_id"])
        return row

    def insert_service_request(self, db, event):
        """Caller owns the event lock and commits the service mapping in this transaction."""
        event, thread = _resolve(db, self.config, event)
        if (thread or not event["actor"].startswith(service_accounts.PREFIX)
                or not event["external_id"].startswith(service_accounts.PREFIX)
                or not event["thread_key"].startswith(service_accounts.PREFIX)
                or db.execute(
                    "SELECT 1 FROM message_inbox WHERE source=? AND external_id=? "
                    "UNION ALL SELECT 1 FROM events WHERE source=? AND external_id=? LIMIT 1",
                    (event["source"], event["external_id"]) * 2).fetchone()):
            raise ReceiptUnavailable()
        return self._insert(db, event, None, None)

    def insert_job_result(self, db, job):
        """The caller locks the completed job and commits its receipt reference atomically."""
        tail = "\n".join(json.loads(job["output_tail_json"])[-12:]) or "(no output)"
        summary = (f"Background job '{job['label']}' ({job['id'][:8]}) finished with status={job['status']}, "
                   f"exit_code={job['exit_code']}, error={job['error']}.\nTail output:\n{tail}")
        event = validate_event({
            "source": "manual", "external_id": "job-done-" + job["id"], "kind": "ci",
            "repository": job["job_repository"], "actor": job["callback_actor"],
            "thread_key": job["callback_thread"], "text": summary[:11500], "addressed": False,
        })
        self.store.lock_event_key(db, event["source"], event["external_id"])
        event, thread_id = _resolve(db, self.config, event)
        if (service_accounts.reserved(event) or thread_id != job["thread_id"]
                or event.get("project_id") != job["project_id"] or _decided(db, event)
                or receipts.by_key(db, event["source"], event["external_id"])):
            raise ReceiptUnavailable()
        return self._insert(db, event, thread_id, None)["receipt_id"]


class MessageInbox(ServiceIntake):
    @property
    def config(self):
        return self.engine.config

    def __init__(self, engine, *, lease_seconds=60, sync_wait=1.0, max_records=None):
        # The legacy max_records option no longer evicts durable idempotency keys.
        self.engine = engine
        self.store = engine.store
        self.repository = receipts.InboxStore(self.store, max(1, lease_seconds))
        self.sync_wait = sync_wait
        self._lock = threading.Lock()
        self._scan = threading.Lock()
        self._threads = []
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    @property
    def signal(self):
        return self._wake

    @property
    def running(self):
        return bool(self._threads) and all(t.is_alive() for t in self._threads)

    def start(self):
        with self._lock:
            if self._threads or self._stop.is_set():
                return
            for slot in range(self.config.inbox_routing_concurrency):
                thread = threading.Thread(target=self._run, name=f"sa-message-inbox-{slot}", daemon=True)
                thread.start()
                self._threads.append(thread)
            self._thread = self._threads[0]

    def close(self):
        with self._lock:
            self._stop.set()
            self._wake.set()
        end = time.monotonic() + 2
        for thread in self._threads:
            thread.join(timeout=max(0, end - time.monotonic()))
        # Do not fail, trim or discard outstanding receipts during shutdown.

    def _historical(self, db, existing):
        event = validate_event(json.loads(existing["payload"]))
        if existing["project_id"]:
            event["project_id"] = existing["project_id"]
        resolved, _ = _resolve(db, self.engine.config, event)
        if resolved.get("project_id") != event.get("project_id"):
            raise ReceiptUnavailable()
        return resolved

    def accept(self, data):
        """Durable transaction boundary. A caller can lose the response and safely retry."""
        event = validate_event(data)
        if service_accounts.reserved(event):
            raise UserError("reserved service identity or identifier")
        if any(isinstance(v, str) and "\x00" in v for v in event.values()):
            raise UserError("event contains an invalid character")
        if "agent_flow_id" in event:
            from ..agent_flows import available
            available(self.engine.config)
        if "executor_provider" in event and self.engine.config.executor_mode != "direct_model":
            raise UserError("当前执行模式不支持按任务选择模型。")
        with self.store.tx() as db:
            self.store.lock_event_key(db, event["source"], event["external_id"])
            event, thread_id = _resolve(db, self.engine.config, event)
            bind_project(event.get("project_id"))
            row = receipts.by_key(db, event["source"], event["external_id"])
            if row:
                self._authorize(db, row)
                _check_match(row, event)
                count_event(self.store, "duplicate_hits")
                return _public(db, row, duplicate=True)
            existing = _decided(db, event)
            if existing:
                original = self._historical(db, existing)
                if (original["actor"], original.get("project_id")) != (event["actor"], event.get("project_id")):
                    raise ReceiptUnavailable()
                if original != event:
                    raise ReceiptConflict("external_id already exists with a different payload")
            row = self._insert(db, event, thread_id, existing)
            if not existing:
                directives.restrict(db, self.engine, row, event)
            else:
                count_event(self.store, "duplicate_hits")
            return _public(db, row, duplicate=bool(existing))

    def wake(self):
        self.start()
        self._wake.set()

    def submit(self, data):
        receipt = self.accept(data)
        if receipt["status"] == "processing":
            self.wake()
        return receipt

    def submit_sync(self, data):
        receipt = self.accept(data)
        rid = receipt["receipt_id"]
        duplicate = receipt["duplicate"]
        if receipt["status"] == "processing":
            # A fresh, unblocked sync request may execute inline. Retries only
            # wait for the existing owner, never enter the evaluator twice.
            traffic = getattr(self.store, "traffic", None)
            if traffic and not traffic.model_allowed("router"):
                self.wake()
                return 202, receipt
            claim = None if duplicate else self.repository.claim(rid)
            if claim:
                self._dispatch(claim)
            else:
                self.start()
                self._wake.set()
            end = time.monotonic() + self.sync_wait
            while True:
                receipt = self.get(rid, actor=data["actor"])
                if not receipt:
                    raise ReceiptUnavailable()
                if receipt["status"] != "processing" or time.monotonic() >= end:
                    break
                time.sleep(0.03)
        if receipt["status"] == "processing":
            self.start()
            self._wake.set()
            return 202, {**receipt, "duplicate": duplicate}
        if receipt["status"] == "failed":
            return (409 if receipt["needs_review"] else 400), receipt
        # Keep the original Router response for existing synchronous clients.
        with self.store.tx(write=False) as db:
            row = receipts.by_id(db, rid)
            self._authorize(db, row)
            result = json.loads(row["result_json"])
        return 200, {**result, "duplicate": duplicate or result.get("duplicate", False)}

    def _authorize(self, db, row, *, actor=None, project_id=None, thread_key=None):
        if (actor is not None and row["principal_id"] != actor
                or project_id is not None and row["project_id"] != project_id):
            raise ReceiptUnavailable()
        event, _ = _resolve(db, self.engine.config, json.loads(row["payload"]))
        if event.get("project_id") != row["project_id"]:
            raise ReceiptUnavailable()
        if thread_key is not None and thread_key != row["thread_key"]:
            thread = Router._find_thread(db, thread_key, event=event)
            if not thread or thread["id"] != row["thread_id"]:
                raise ReceiptUnavailable()

        bind_project(row["project_id"])

    def get(self, receipt_id, **scope):
        with self.store.tx(write=False) as db:
            row = receipts.by_id(db, receipt_id)
            if row:
                try:
                    self._authorize(db, row, **scope)
                except ReceiptUnavailable:
                    return None
                return _public(db, row)
        return None

    def find(self, source, external_id, **scope):
        if source != "manual":
            return None
        try:
            with self.store.tx(write=False) as db:
                row = receipts.by_key(db, source, external_id)
                if row:
                    self._authorize(db, row, **scope)
                    return _public(db, row)
            # Pre-upgrade decisions had no receipt. Materialize a stable ID
            # under the same lock as a simultaneous retry, without re-routing.
            with self.store.tx() as db:
                self.store.lock_event_key(db, source, external_id)
                row = receipts.by_key(db, source, external_id)
                if not row:
                    existing = _decided(db, {"source": source, "external_id": external_id})
                    if not existing:
                        return None
                    event = self._historical(db, existing)
                    thread = Router._find_thread(db, event.get("thread_key"), event=event)
                    row = self._insert(db, event, thread["id"] if thread else None, existing)
                self._authorize(db, row, **scope)
                return _public(db, row)
        except ReceiptUnavailable:
            return None

    def _reconcile(self, db, row, event):
        existing = _decided(db, event)
        if not existing:
            return False
        if self._historical(db, existing) != event:
            raise ReceiptConflict("conflicting business event")
        result = Router._duplicate(db, event, existing["payload"])
        receipts.transition(db, row, "completed", result=result, event_id=existing["id"])
        return True

    def _heartbeat(self, claim, done):
        while not done.wait(self.repository.lease_seconds / 3):
            if self._stop.is_set():
                return
            try:
                if not self.repository.renew(claim):
                    return
            except Exception:
                count_event(self.store, "inbox_lease_failures")
                return  # The commit guard remains authoritative.

    def _dispatch(self, claim):
        delivery = Delivery(self, claim)
        event = json.loads(claim["payload"])
        done = threading.Event()
        try:
            with self.store.tx() as db:
                row = delivery.check(db, event)
                if self._reconcile(db, row, event):
                    return
                if row["routing_at"]:
                    receipts.transition(db, row, "needs_review", error="outcome_unknown")
                    return
                # A topic or its first ticket may have appeared while this
                # receipt was waiting, including during a V9 upgrade.
                if not service_accounts.reserved(event) and directives.restriction(event)[0] and not delivery.controls(db):
                    _, tid = _resolve(db, self.engine.config, event)
                    directives.restrict(db, self.engine, dict(row, thread_id=tid), event)
                db.execute("UPDATE message_inbox SET routing_at=? WHERE receipt_id=?", (now(), row["receipt_id"]))
            heartbeat = threading.Thread(target=self._heartbeat, args=(claim, done), daemon=True)
            heartbeat.start()
            self.engine.receive(event, intake=delivery)
        except receipts.LeaseLost:
            return
        except Exception as exc:
            # Never persist provider errors, headers or stack traces on a receipt.
            with self.store.tx() as db:
                row = receipts.by_id(db, claim["receipt_id"], self.repository.lock)
                if not row or row["status"] != "processing":
                    return  # Post-commit notification/summary failure.
                try:
                    self.repository.current(db, claim)
                except receipts.LeaseLost:
                    return
                if (not row["routing_at"] and isinstance(exc, (TimeoutError, ConnectionError))
                        and not isinstance(exc, UserError)):
                    if row["attempts"] >= 3:
                        receipts.transition(db, row, "failed", error="retry_exhausted")
                    else:
                        receipts.transition(db, row, "queued", error="retry_wait")
                        db.execute("UPDATE message_inbox SET lease_until=? WHERE receipt_id=?",
                                   (receipts.deadline(2 ** (row["attempts"] - 1)), row["receipt_id"]))
                elif isinstance(exc, UserError):
                    receipts.transition(db, row, "failed", error="request_rejected")
                else:
                    receipts.transition(db, row, "needs_review", error="outcome_unknown")
        finally:
            done.set()
            # A completed head can unblock its successor even if no new input arrives.
            self._wake.set()

    def resolve(self, receipt_id, *, actor, generation, retry=False):
        """Operator reconciliation after checking the provider. No automatic replay."""
        with self.store.tx() as db:
            row = receipts.by_id(db, receipt_id, self.repository.lock)
            if not row or not actor:
                raise ReceiptUnavailable()
            self._authorize(db, row, actor=actor)
            if row["status"] != "needs_review" or row["generation"] != generation:
                raise ReceiptConflict("receipt review is stale")
            if not self._reconcile(db, row, json.loads(row["payload"])):
                receipts.transition(db, row, "queued" if retry else "failed",
                                    error=None if retry else "review_closed")
        self._wake.set()

    def _claim(self):
        traffic = getattr(self.store, "traffic", None)
        if traffic and not traffic.model_allowed("router"):
            return None
        return self.repository.claim()

    def run_once(self):
        claim = self._claim()
        if not claim:
            return False
        self._dispatch(claim)
        return True

    def _run(self):
        while not self._stop.is_set():
            try:
                # Only one idle scanner per process. Each lane claims directly
                # before dispatch, never parking a leased receipt in a local queue.
                with self._scan:
                    self._wake.clear()
                    if self._stop.is_set():
                        return
                    claim = self._claim()
                    if not claim:
                        self._wake.wait(0.5)
                        continue
                self._dispatch(claim)
            except Exception:
                if not self._stop.is_set():
                    logging.getLogger(__name__).warning("Inbox polling interrupted; retrying")
                self._stop.wait(0.5)
