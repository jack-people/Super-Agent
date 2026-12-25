"""In-memory + cross-process persisted per-Thread pub/sub event bus for real-time SSE streaming."""
from __future__ import annotations

import queue
import threading
from typing import Any
import uuid

from ..domain.clock import now


class ThreadEventBus:
    """Thread-safe non-blocking event bus supporting both in-process pub/sub and DB-backed cross-process tailing."""

    def __init__(self, store=None, *, poll_interval: float = 0.5, origin_id: str | None = None):
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[queue.Queue]] = {}
        self._seq = 0
        self._closed = False
        self._store = store
        self._poll_interval = max(0.05, float(poll_interval))
        self.origin_id = origin_id or uuid.uuid4().hex
        self._sync_stop = threading.Event()
        self._sync_thread: threading.Thread | None = None

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def subscribe(self, thread_id: str, *, maxsize: int = 256) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
                return q
            self._subscribers.setdefault(thread_id, []).append(q)
        return q

    def unsubscribe(self, thread_id: str, q: queue.Queue) -> None:
        with self._lock:
            lst = self._subscribers.get(thread_id)
            if not lst:
                return
            if q in lst:
                lst.remove(q)
            if not lst:
                del self._subscribers[thread_id]

    def _deliver_local(self, thread_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            if self._closed:
                return
            targets = list(self._subscribers.get(thread_id, ()))
            if thread_id != "*":
                targets.extend(self._subscribers.get("*", ()))

        for q in targets:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass

    def publish(self, thread_id: str, event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.is_closed:
            return {}
        if self._store is None:
            with self._lock:
                self._seq += 1
                seq = self._seq
        else:
            try:
                seq = self._store.append_realtime_event(thread_id, event_type, self.origin_id, payload or {})
            except Exception:
                # A progress notification must never retry an already committed task.
                # Wake local readers for a snapshot without inventing a resumable ID.
                traffic = getattr(self._store, "traffic", None)
                if traffic:
                    traffic.count("realtime_write_failures")
                self._deliver_local(thread_id, {"thread_id": thread_id, "type": "snapshot.required"})
                return {}
        return self.publish_local(thread_id, event_type, payload, seq)

    def publish_local(self, thread_id, event_type, payload, seq):
        """Deliver the committed row's actual ID, including for a job transaction."""
        event = {"seq": seq, "type": event_type, "thread_id": thread_id,
                 "at": now(), "payload": payload or {}}
        self._deliver_local(thread_id, event)
        return event

    def start_cross_process_sync(self) -> None:
        """Tail DB `realtime_events` from remote Worker/Control-Plane processes into local SSE queues."""
        if self._store is None or not hasattr(self._store, "fetch_realtime_events_after"):
            return
        with self._lock:
            if self._closed or (self._sync_thread is not None and self._sync_thread.is_alive()):
                return
            try:
                cursor = self._store.latest_realtime_event_seq()
            except Exception:
                cursor = 0

            def _tail():
                nonlocal cursor
                while not self._sync_stop.wait(self._poll_interval):
                    if self.is_closed:
                        break
                    try:
                        rows = self._store.fetch_realtime_events_after(cursor, exclude_origin=self.origin_id, limit=100)
                    except Exception:
                        continue
                    for item in rows:
                        cursor = max(cursor, int(item["seq"]))
                        self._deliver_local(item["thread_id"], {
                            "seq": item["seq"],
                            "type": item["type"],
                            "thread_id": item["thread_id"],
                            "at": item["at"],
                            "payload": item.get("payload") or {},
                        })

            self._sync_stop.clear()
            self._sync_thread = threading.Thread(target=_tail, name="sa-bus-sync", daemon=True)
            self._sync_thread.start()

    def close(self) -> None:
        self._sync_stop.set()
        sync_thread = self._sync_thread
        if sync_thread is not None and sync_thread.is_alive():
            sync_thread.join(timeout=2.0)
        with self._lock:
            self._closed = True
            all_queues = [q for qs in self._subscribers.values() for q in qs]
            self._subscribers.clear()
        for q in all_queues:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
