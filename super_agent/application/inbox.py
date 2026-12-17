"""Asynchronous intake for dashboard messages with immediate receipts.

The dashboard must not keep a request (or the composer) blocked while routing
calls a model or inspects a thread.  ``MessageInbox`` validates the event,
persists nothing itself, returns an immediate receipt and processes accepted
events in FIFO order on a single background worker so per-conversation
ordering stays deterministic.
"""
from __future__ import annotations

import json
import queue
import threading
import uuid

from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.events import validate_event


class MessageInbox:
    def __init__(self, engine, *, max_records: int = 2000):
        self.engine = engine
        self._queue: "queue.Queue[tuple[str, dict] | None]" = queue.Queue()
        self._lock = threading.Lock()
        self._records: dict[str, dict] = {}
        self._by_event: dict[tuple[str, str], str] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._max_records = max(1, int(max_records))

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="sa-message-inbox", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            stamp = now()
            for record in self._records.values():
                if record["status"] in ("queued", "running"):
                    record["status"] = "failed"
                    record["error"] = "服务已停止，消息未完成处理。"
                    record["updated_at"] = stamp
            self._thread = None
        self._queue.put(None)

    # -- public API --------------------------------------------------------
    @staticmethod
    def _in_scope(record: dict, *, actor=None, project_id=None, thread_key=None) -> bool:
        """Stage E: a receipt must match every scope the caller supplied."""
        if actor is not None and record.get("actor") not in (None, actor):
            return False
        if project_id is not None and record.get("project_id") not in (None, project_id):
            return False
        if thread_key is not None and record.get("thread_key") not in (None, thread_key):
            return False
        return True

    def submit(self, data: dict) -> dict:
        """Validate and enqueue a manual event, returning its immediate receipt."""
        event = validate_event(data)
        payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
        key = (event["source"], event["external_id"])
        self.start()
        with self._lock:
            existing_id = self._by_event.get(key)
            if existing_id is not None:
                record = self._records.get(existing_id)
                if record is not None:
                    if record["payload"] != payload:
                        raise UserError("external_id already exists with a different payload")
                    return self._public(record, duplicate=True)
            receipt_id = uuid.uuid4().hex
            stamp = now()
            record = {
                "receipt_id": receipt_id,
                "source": event["source"],
                "external_id": event["external_id"],
                "thread_key": event.get("thread_key"),
                "actor": event.get("actor"),
                "project_id": event.get("project_id"),
                "payload": payload,
                "status": "queued",
                "result": None,
                "error": None,
                "created_at": stamp,
                "updated_at": stamp,
            }
            self._records[receipt_id] = record
            self._by_event[key] = receipt_id
            self._trim_locked()
            self._queue.put((receipt_id, event))
            return self._public(record, duplicate=False)

    def get(self, receipt_id: str, *, actor=None, project_id=None, thread_key=None) -> dict | None:
        with self._lock:
            record = self._records.get(receipt_id)
            if record is None or not self._in_scope(
                record, actor=actor, project_id=project_id, thread_key=thread_key
            ):
                return None
            return self._public(record, duplicate=False)

    def find(self, source: str, external_id: str, *, actor=None, project_id=None,
             thread_key=None) -> dict | None:
        key = (source, external_id)
        with self._lock:
            receipt_id = self._by_event.get(key)
            record = self._records.get(receipt_id) if receipt_id else None
            if record is not None:
                if not self._in_scope(
                    record, actor=actor, project_id=project_id, thread_key=thread_key
                ):
                    return None
                return self._public(record, duplicate=False)
        try:
            persisted = self.engine.receipt(
                source, external_id, actor=actor, project_id=project_id
            )
        except TypeError:
            # Backward compatibility with custom engines implementing the
            # original two-argument receipt(source, external_id) signature.
            persisted = self.engine.receipt(source, external_id)
        if persisted is None:
            return None
        return {
            "receipt_id": None,
            "source": source,
            "external_id": external_id,
            "status": "completed",
            **persisted,
        }

    # -- worker ------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                continue
            receipt_id, event = item
            with self._lock:
                record = self._records.get(receipt_id)
                if record is None or record["status"] != "queued":
                    continue
                record["status"] = "running"
                record["updated_at"] = now()
            try:
                result = self.engine.receive(event)
            except UserError as exc:
                self._complete(receipt_id, None, str(exc))
            except Exception:
                self._complete(receipt_id, None, "处理消息时发生内部错误，请稍后重试。")
            else:
                self._complete(receipt_id, result, None)

    def _complete(self, receipt_id: str, result: dict | None, error: str | None) -> None:
        with self._lock:
            record = self._records.get(receipt_id)
            if record is None:
                return
            stamp = now()
            if error is None and result is not None:
                record["status"] = "completed"
                record["result"] = result
                record["error"] = None
            else:
                record["status"] = "failed"
                record["result"] = None
                record["error"] = error or "处理消息失败，请稍后重试。"
            record["updated_at"] = stamp

    # -- helpers -----------------------------------------------------------
    def _public(self, record: dict, *, duplicate: bool) -> dict:
        if record["status"] == "completed" and isinstance(record["result"], dict):
            out = dict(record["result"])
            out.update({
                "status": "completed",
                "receipt_id": record["receipt_id"],
                "source": record["source"],
                "external_id": record["external_id"],
                "thread_key": record["thread_key"],
                "actor": record.get("actor"),
                "project_id": record.get("project_id"),
                "duplicate": bool(out.get("duplicate") or duplicate),
            })
            return out
        if record["status"] == "failed":
            return {
                "decision": "error",
                "status": "failed",
                "receipt_id": record["receipt_id"],
                "source": record["source"],
                "external_id": record["external_id"],
                "thread_key": record["thread_key"],
                "actor": record.get("actor"),
                "project_id": record.get("project_id"),
                "duplicate": duplicate,
                "error": record["error"],
            }
        return {
            "decision": "received",
            "status": "processing",
            "accepted": True,
            "receipt_id": record["receipt_id"],
            "source": record["source"],
            "external_id": record["external_id"],
            "thread_key": record["thread_key"],
            "actor": record.get("actor"),
            "project_id": record.get("project_id"),
            "duplicate": duplicate,
        }

    def _trim_locked(self) -> None:
        if len(self._records) <= self._max_records:
            return
        for receipt_id in list(self._records):
            if len(self._records) <= self._max_records:
                break
            record = self._records[receipt_id]
            if record["status"] in ("completed", "failed"):
                self._records.pop(receipt_id, None)
                self._by_event.pop((record["source"], record["external_id"]), None)
