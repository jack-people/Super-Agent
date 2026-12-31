"""Reliable Outbox pump with Restrained Proactive Reporting and external channel delivery."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Any

from ..adapters.channels import create_channels_from_config
from ..domain.clock import now
from ..infrastructure import journal
from ..ports.repositories import Repository
from .reporting import ReportFormatter, RestrainedReportingPolicy


class OutboxDispatcher:
    def __init__(
        self,
        store: Repository,
        notify=None,
        poll_interval: float = 0.5,
        *,
        config=None,
        channels: list[Any] | None = None,
        policy: RestrainedReportingPolicy | None = None,
        state_dir: Path | None = None,
    ):
        self.store = store
        self.notify = notify or (lambda _event: None)
        self.poll_interval = poll_interval
        self.config = config
        self.policy = policy or RestrainedReportingPolicy()
        if channels is not None:
            self.channels = list(channels)
        elif config is not None:
            self.channels = create_channels_from_config(config, state_dir=state_dir)
        else:
            self.channels = []
        self.channel_map = {ch.name: ch for ch in self.channels}
        self.max_attempts = int(getattr(config, "outbox_max_attempts", 3)) if config is not None else 3
        self.retry_base_seconds = float(getattr(config, "outbox_retry_base_seconds", 5.0)) if config is not None else 5.0
        self.stop_event = threading.Event()
        self.thread = None

    def _enqueue_channel_records(self, event: dict[str, Any]) -> None:
        if not self.channels:
            return
        try:
            payload = json.loads(event.get("payload") or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except (ValueError, TypeError):
            payload = {}

        decision = self.policy.evaluate(event, payload)
        envelope, rendered = ReportFormatter.format_notification(decision, event, payload)
        encoded_envelope = json.dumps(envelope, ensure_ascii=False, sort_keys=True)
        initial_status = "pending" if decision.should_notify else "suppressed"

        for channel in self.channels:
            dedupe_key = f"{channel.name}:{decision.dedupe_scope}"
            encoded = encoded_envelope
            if (channel.name == "feishu" and decision.milestone == "clarify"
                    and payload.get("report_questions") and payload.get("report_chat")):
                # Only the Feishu transport needs the private destination.
                encoded = json.dumps({**envelope, "report_chat": payload["report_chat"]}, ensure_ascii=False)
            self.store.enqueue_outbound_delivery(
                outbox_id=event["id"],
                ticket_id=decision.ticket_id,
                thread_id=decision.thread_id,
                channel=channel.name,
                milestone=decision.milestone,
                dedupe_key=dedupe_key,
                payload_json=encoded,
                rendered_body=rendered,
                status=initial_status,
                max_attempts=self.max_attempts,
            )

    def recover_inflight(self):
        """Run after acquiring PostgreSQL ownership, before starting the sender."""
        if not getattr(self.store, "coordinator", None):
            return
        with self.store.tx() as db:
            stale = db.execute(
                "UPDATE outbound_deliveries SET status='dead_letter', next_retry_at=NULL, "
                "last_error='Delivery outcome unknown after coordinator loss. Verify before retry.' "
                "WHERE status='sending' RETURNING id").fetchall()
            for item in stale:
                journal.delivery(db, item["id"], "unknown")

    def _pump_channel_deliveries(self) -> int:
        if not self.channels or not hasattr(self.store, "due_outbound_deliveries"):
            return 0
        sent = 0
        due = self.store.due_outbound_deliveries(now(), limit=50)
        for item in due:
            adapter = self.channel_map.get(item["channel"])
            if adapter is None:
                continue
            if hasattr(self.store, "tx"):
                with self.store.tx() as db:
                    # Commit the send intent through the coordinator fence. If the host
                    # disappears after this point the next owner must not send it again.
                    if getattr(self.store, "coordinator", None):
                        claim = db.execute(
                            "UPDATE outbound_deliveries SET status='sending' "
                            "WHERE id=? AND attempts=? AND status='pending'",
                            (item["id"], item["attempts"]))
                        if not claim.rowcount:
                            continue
                    journal.delivery(db, item["id"], "started")
            try:
                receipt = adapter.deliver(item)
            except Exception as exc:
                self._record_failure(item, type(exc).__name__)
                continue
            if receipt.delivered:
                if item["channel"] == "feishu" and item["milestone"] == "clarify" and receipt.external_ref:
                    self.store.complete_outbound_delivery(item["id"], external_ref=receipt.external_ref)
                else:
                    self.store.complete_outbound_delivery(item["id"])
                sent += 1
            else:
                self._record_failure(item, receipt.detail or "channel returned delivered=False")
        return sent

    def _record_failure(self, item: dict[str, Any], error_text: str) -> str:
        attempt_idx = int(item.get("attempts") or 0)
        delay_seconds = min(3600.0, self.retry_base_seconds * (2 ** attempt_idx))
        next_dt = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        next_iso = next_dt.isoformat(timespec="milliseconds")
        return self.store.fail_outbound_delivery(item["id"], error_text, next_iso)

    def dispatch_once(self):
        delivered = 0
        for event in self.store.pending_outbox(limit=100):
            self.notify(event)
            if hasattr(self.store, "enqueue_outbound_delivery"):
                self._enqueue_channel_records(event)
            if not getattr(self.config, "cross_node_enabled", False):
                try:
                    from .hooks import observe
                    observe(self.store, event, self.channel_map, self.policy)
                except Exception:
                    logging.getLogger(__name__).warning("Hook event observation unavailable")
            self.store.acknowledge_outbox(event["id"])
            delivered += 1
        self._pump_channel_deliveries()
        return delivered

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="super-agent-outbox", daemon=False)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=max(2.0, self.poll_interval + 1))

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.dispatch_once()
            except Exception:
                # Pending records remain durable and will be retried on the next poll.
                pass
            self.stop_event.wait(self.poll_interval)
