"""Compatibility/application facade coordinating Router, TicketManager and Dispatcher."""
from contextlib import contextmanager
import threading

_worker_completion = threading.local()


@contextmanager
def worker_execution():
    """Mark the current thread as running an executor.

    Legacy callers may finalize directly through :class:`Engine`; code executing
    inside a Worker must bind its completion to the claimed assignment. This
    thread-local keeps that distinction without changing the public signature.
    """
    depth = getattr(_worker_completion, "depth", 0)
    _worker_completion.depth = depth + 1
    try:
        yield
    finally:
        _worker_completion.depth = depth


def in_worker_execution() -> bool:
    return getattr(_worker_completion, "depth", 0) > 0

from ..config import Config
from ..domain.errors import UserError
from .context_builder import redact_sensitive_text
from .dispatcher import Dispatcher
from .event_bus import ThreadEventBus
from .router import Router
from .ticket_manager import TicketManager


from ..domain.events import validate_event


class Engine:
    """Stable public facade; business responsibilities live in dedicated services."""
    def __init__(self, store, config: Config, evaluator=None, memory=None, event_bus=None):
        self.store, self.config = store, config
        self._execution_lock = threading.Lock()
        self._execution_operations = 0
        self.wake = threading.Event()
        self.event_bus = event_bus or ThreadEventBus()
        self.router = Router(store, config, evaluator, memory=memory)
        self.tickets = TicketManager(store, config)
        self.dispatcher = Dispatcher(store, config, memory=memory)
        self.delivery = None

    @contextmanager
    def execution_operation(self):
        with self._execution_lock:
            self._execution_operations += 1
        try:
            yield
        finally:
            with self._execution_lock:
                self._execution_operations -= 1

    @contextmanager
    def execution_mode_change(self):
        with self._execution_lock:
            if self._execution_operations:
                raise UserError("有任务正在接收或执行，请稍后再切换模式。")
            yield

    def _task_thread_id(self, task_id: str | None) -> str | None:
        if not task_id:
            return None
        try:
            bundle = self.store.task(task_id)
            th = bundle.get("thread")
            return th.get("id") if isinstance(th, dict) else None
        except Exception:
            return None

    def receive(self, data):
        from .channel_scope import apply_channel_project
        # Stage E: attribute authorized channel events to their configured
        # project before routing. Unbound/legacy events are unchanged.
        data = apply_channel_project(self.config, data)
        with self.execution_operation():
            return self.router.receive(data, on_admitted=lambda result: self._on_admitted(data, result))

    def receipt(self, source: str, external_id: str, *, actor: str | None = None,
                project_id: str | None = None):
        result = self.router.receipt(source, external_id, actor=actor)
        if result is None or not project_id:
            return result
        # Stage E: never expose a receipt across project boundaries. The
        # persisted payload carries project_id when the event was bound.
        try:
            import json
            with self.store.tx(write=False) as db:
                row = db.execute(
                    "SELECT payload FROM events WHERE source=? AND external_id=?",
                    (source, external_id),
                ).fetchone()
            if row is not None:
                payload = json.loads(row["payload"] or "{}")
                if payload.get("project_id") and payload.get("project_id") != project_id:
                    return None
        except (TypeError, ValueError):
            return None
        return result

    def batching_status(self) -> dict:
        """Redacted Slow-Path batching counters; empty when a custom evaluator is in use."""
        snapshot = getattr(self.router.evaluator, "batching_snapshot", None)
        return snapshot() if callable(snapshot) else {}

    def _on_admitted(self, data, result):
        self.wake.set()
        thread_id = result.get("thread_id")
        if thread_id and not result.get("duplicate"):
            self.event_bus.publish(thread_id, "thread.event", {
                "decision": result.get("decision"),
                "reason": result.get("reason"),
                "task_id": result.get("task_id"),
                "thread_id": thread_id,
                "kind": data.get("kind") if isinstance(data, dict) else None,
                "text_excerpt": redact_sensitive_text(str(data.get("text") or ""), max_chars=240) if isinstance(data, dict) else "",
            })

    def cancel(self, task_id):
        result = self.tickets.cancel(task_id)
        self.wake.set()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": result.get("status"),
                "cancel_requested": result.get("cancel_requested"),
            })
        return result

    def control(self, task_id, action):
        with self.execution_operation():
            result = self.tickets.control(task_id, action)
            if result.get("status") == "ready_for_review" and self.delivery:
                self.delivery.publish_ready(task_id)
        self.wake.set()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {"task_id": task_id, "status": result["status"]})
        return result

    def retry(self, task_id):
        with self.execution_operation():
            result = self.tickets.retry(task_id)
        self.wake.set()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": result.get("status"),
            })
        return result

    def recover(self):
        return self.tickets.recover()

    def claim(self, worker_id=None):
        with self.execution_operation():
            task = self.dispatcher.claim(worker_id)
        if task and task.get("thread_id"):
            self.event_bus.publish(task["thread_id"], "task.status", {
                "task_id": task["id"],
                "status": "running",
                "attempt": task.get("attempt"),
                "assignment_id": task.get("assignment_id"),
            })
        return task

    def finish(self, task_id, status, result=None, error=None, workspace=None, *, cursor_seq=0, stage=0,
               assignment_id=None):
        """Finalize a running attempt.

        ``assignment_id`` binds the write to the assignment that was claimed. A
        stale, duplicate or rejected completion returns None and must not emit a
        task.status event or publish a delivery. Executor code that calls this
        compatibility entry point without an assignment is rejected; explicit
        management/release callers outside a Worker keep the legacy path.
        """
        if assignment_id is None and in_worker_execution():
            return None
        out = self.tickets.finish(task_id, status, result, error, workspace, cursor_seq=cursor_seq,
                                  stage=stage, assignment_id=assignment_id)
        if not out:
            return out
        if out == "ready_for_review" and self.delivery:
            self.delivery.publish_ready(task_id)
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            # The event must mirror the committed state, not the caller's
            # superseded status/error (e.g. cancel followed by a late finish).
            committed = (self.store.task(task_id) or {}).get("task") or {}
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": out,
                "error": committed.get("error"),
            })
        return out

    def heartbeat(self, task_id, assignment_id, output_bytes=0, force_progress=False):
        return self.dispatcher.heartbeat(task_id, assignment_id, output_bytes=output_bytes, force_progress=force_progress)
