"""Compatibility/application facade coordinating Router, TicketManager and Dispatcher."""
from contextlib import contextmanager
import threading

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
            row = self.store.task_notification(task_id)
            return row["thread_id"] if row else None
        except Exception:
            return None

    def receive(self, data, *, intake=None):
        from .channel_scope import apply_channel_project
        # Stage E: attribute authorized channel events to their configured
        # project before routing. Unbound/legacy events are unchanged.
        data = apply_channel_project(self.config, data)
        with self.execution_operation():
            return self.router.receive(data, intake=intake,
                                       on_admitted=lambda result: self._on_admitted(data, result))

    def receipt(self, source: str, external_id: str, *, actor: str | None = None,
                project_id: str | None = None):
        return self.router.receipt(source, external_id, actor=actor, project_id=project_id)

    def batching_status(self) -> dict:
        """Redacted Slow-Path batching counters; empty when a custom evaluator is in use."""
        snapshot = getattr(self.router.evaluator, "batching_snapshot", None)
        return snapshot() if callable(snapshot) else {}

    def wake_workers(self):
        self.wake.set()
        signals = getattr(self.store, "queue_wake", None)
        if signals and self.config.runtime_role != "worker":
            signals.publish()

    def _on_admitted(self, data, result):
        # A resume may identify the work item without returning a new task.
        if not result.get("duplicate") and (result.get("task_id") or result.get("work_id")):
            self.wake_workers()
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
        self.wake_workers()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": result.get("status"),
                "cancel_requested": result.get("cancel_requested"),
            })
        return result

    def control(self, task_id, action, *, confirmation=None, feedback=None):
        with self.execution_operation():
            result = self.tickets.control(task_id, action, confirmation=confirmation, feedback=feedback)
            if result.get("status") == "ready_for_review" and self.delivery:
                self.delivery.publish_ready(task_id)
        self.wake_workers()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {"task_id": task_id, "status": result["status"]})
        return result

    def retry(self, task_id):
        with self.execution_operation():
            result = self.tickets.retry(task_id)
        self.wake_workers()
        thread_id = self._task_thread_id(task_id)
        if thread_id:
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": result.get("status"),
            })
        return result

    def recover(self):
        result = self.tickets.recover()
        if result:
            self.wake_workers()
        return result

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
        """Finalize a Worker attempt; require the identity obtained at claim time.

        This is the ordinary Worker completion interface. Every call must carry
        a non-blank ``assignment_id``, which is verified inside the task-locked
        completion transaction. Stale, duplicate or rejected completions return
        None and emit no task.status event or delivery. Trusted management and
        paused-result release must use :meth:`finish_managed` explicitly.
        """
        if assignment_id is None or not str(assignment_id).strip():
            return None
        out = self.tickets.finish(task_id, status, result, error, workspace, cursor_seq=cursor_seq,
                                  stage=stage, assignment_id=str(assignment_id).strip())
        return self._publish_finish(task_id, out)

    def finish_managed(self, task_id, status, result=None, error=None, workspace=None, *, cursor_seq=0,
                       stage=0, allowed_states=None):
        """Trusted management completion (pause release, legacy admin callers).

        This interface is deliberately separate from :meth:`finish`: callers
        must be trusted code, never executor callbacks. It accepts no assignment
        id, so a management caller cannot settle a task on behalf of an old
        dispatch. Allowed task states can be narrowed by the caller.
        """
        out = self.tickets.finish_managed(
            task_id, status, result, error, workspace, cursor_seq=cursor_seq, stage=stage,
            allowed_states=allowed_states,
        )
        return self._publish_finish(task_id, out)

    def _publish_finish(self, task_id, out):
        if not out:
            return out
        if out == "queued":
            self.wake_workers()
        if out == "ready_for_review" and self.delivery:
            self.delivery.publish_ready(task_id)
        # Finish is already committed. Read just the notification fields in
        # one snapshot without loading the logs, assignments and artifacts.
        try:
            committed = self.store.task_notification(task_id)
        except Exception:
            return out
        if committed and committed["thread_id"]:
            thread_id = committed["thread_id"]
            self.event_bus.publish(thread_id, "task.status", {
                "task_id": task_id,
                "status": out,
                "error": committed["error"],
            })
        return out

    def heartbeat(self, task_id, assignment_id, output_bytes=0, force_progress=False):
        return self.dispatcher.heartbeat(task_id, assignment_id, output_bytes=output_bytes, force_progress=force_progress)
