"""Persistence ports shared by the control plane and storage adapters.

SQLite and PostgreSQL stores implement this interface structurally. Application
services depend on these operations rather than on a concrete database driver.
"""
from typing import Any, ContextManager, Protocol


class TaskBudget(Protocol):
    def reserve(self, request_bytes: int, max_output: int) -> int | str: ...

    def settle(self, reservation: int | str, usage: dict | None) -> Any: ...

    def snapshot(self) -> dict: ...

    def task_byte_limit(self, max_output: int) -> int | None: ...


class BudgetLedger(Protocol):
    """One authoritative accounting backend, separate from model configuration."""
    postgres: bool
    reference: str

    def worker(self, task: str, config: Any, *, provider: str | None = None,
               role: str = "executor") -> TaskBudget: ...

    def usage(self, tasks: list[str]) -> dict: ...

    def verify(self, reference: str) -> None: ...

    def record(self, task: str, entries: list, config: Any) -> None: ...

    def reconcile(self, *, grace: int = 300, lease=None) -> dict: ...


class Repository(Protocol):
    backend: str

    def tx(self, *, write: bool = True) -> ContextManager[Any]:
        """Expose a write transaction or a consistent read snapshot."""
        ...

    def log(self, db: Any, task_id: str, message: str, level: str = "info") -> None:
        ...

    def lock_event_key(self, db: Any, source: str, external_id: str) -> None:
        """Serialize admission of the same external event key within a transaction."""
        ...

    def lock_thread_key(self, db: Any, thread_key: str) -> None:
        """Serialize admission by external key, including before the Thread exists."""
        ...

    def lock_thread(self, db: Any, thread_id: str) -> None:
        """Order admission and summary writes against changes to an existing Thread."""
        ...

    def next_queued_task(self, db: Any, *, repository: str | None = None, repo_limit: int = 0) -> Any:
        """Select and lock the next queued task within the caller transaction."""
        ...

    def lock_subscription(self, db: Any, subscription_id: str) -> None:
        """Order direct event admission against subscription closure or replacement."""
        ...

    def lock_task(self, db: Any, task_id: str) -> None:
        """Serialize task finalization with cancellation."""
        ...

    def task(self, task_id: str) -> dict[str, Any]:
        ...

    def delete_sidebar_item(self, kind: str, item_id: str) -> dict[str, Any]:
        ...

    def tasks(self, *, sidebar: bool = False) -> list[dict[str, Any]]:
        ...

    def events(self) -> list[dict[str, Any]]:
        ...

    def threads(self, *, sidebar: bool = False) -> list[dict[str, Any]]:
        ...

    def thread(self, thread_id: str) -> dict[str, Any]:
        ...

    def thread_events(self, db: Any, thread_id: str) -> list[dict[str, Any]]:
        ...

    def assignments(self, ticket_id: str | None = None) -> list[dict[str, Any]]:
        ...

    def heartbeat(self, assignment_id: str) -> bool:
        ...

    def record_progress(self, assignment_id: str, output_bytes: int = 0, force_progress: bool = False,
                        task_id: str | None = None) -> bool:
        ...

    def stale_assignments(self, cutoff: str) -> list[dict[str, Any]]:
        ...

    def running_assignments(self) -> list[dict[str, Any]]:
        ...

    def ticket_mandate(self, ticket_id: str) -> dict[str, Any] | None:
        ...

    def thread_by_key(self, external_key: str) -> dict[str, Any] | None:
        ...

    def pending_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        ...

    def acknowledge_outbox(self, event_id: str) -> None:
        ...

    def enqueue_outbound_delivery(
        self,
        *,
        outbox_id: str,
        ticket_id: str | None,
        thread_id: str | None,
        channel: str,
        milestone: str,
        dedupe_key: str,
        payload_json: str,
        rendered_body: str,
        status: str,
        max_attempts: int = 3,
    ) -> tuple[str, bool]:
        ...

    def due_outbound_deliveries(self, now_iso: str, channel: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        ...

    def complete_outbound_delivery(self, delivery_id: str, *, external_ref: str = "") -> None:
        ...

    def fail_outbound_delivery(self, delivery_id: str, error: str, next_retry_at: str) -> str:
        ...

    def requeue_outbound_delivery(self, delivery_id: str) -> dict[str, Any]:
        ...

    def notifications(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        ...

    def poll_assignment_events(self, assignment_id: str) -> list[dict[str, Any]]:
        ...

    def metrics_snapshot(self) -> dict[str, Any]:
        ...

    def database_metrics(self) -> dict[str, Any]:
        """Return local storage telemetry without opening a transaction."""
        ...

    def record_metrics(self, snapshot: dict[str, Any]) -> str:
        ...

    def metrics_history(self, limit: int = 50) -> list[dict[str, Any]]:
        ...

    def create_experiment(self, name: str, hypothesis: str, baseline_version: str, variant: dict[str, Any]) -> str:
        ...

    def experiments(self) -> list[dict[str, Any]]:
        ...

    def evaluate_experiment(self, experiment_id: str, baseline_metrics: dict[str, Any], variant_metrics: dict[str, Any], notes: str = "") -> None:
        ...

    def create_memory_entry(
        self,
        *,
        repository: str,
        kind: str,
        title: str,
        content: str,
        tags: str = "",
        source_ticket_id: str | None = None,
        source_thread_id: str | None = None,
        status: str = "pending_review",
        project_id: str | None = None,
    ) -> str:
        ...

    def propose_ticket_memory(self, db, *, task_id, thread_id, repository, project_id, title, content) -> None:
        ...

    def review_memory_candidate(
        self, candidate: dict[str, Any], *, status: str, title: str = "", content: str = "", snapshot: str = "",
    ) -> dict[str, Any]:
        ...

    def scoped_memory_entries(
        self, repository: str, owner: str, scope: str, subject: str,
        project: str | None, limit: int,
    ) -> list[dict[str, Any]]:
        ...

    def list_memory_entries(
        self,
        repository: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        ...

    def update_memory_status(self, entry_id: str, status: str) -> dict[str, Any]:
        ...

    def search_memory_entries(
        self,
        repository: str,
        query_text: str,
        status: str = "approved",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        ...

    def search_related_tickets(
        self,
        repository: str,
        query_text: str,
        exclude_thread_id: str | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        ...

    def upsert_background_job(self, job: dict[str, Any]) -> None:
        ...

    def list_background_jobs(self, *, thread_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        ...

    def get_background_job(self, job_id: str) -> dict[str, Any] | None:
        ...

    def write_realtime_event(self, db, thread_id: str, event_type: str, origin_id: str, payload: dict) -> int:
        ...

    def append_realtime_event(self, thread_id: str, event_type: str, origin_id: str, payload: dict[str, Any]) -> int:
        ...

    def latest_realtime_event_seq(self, *, thread_id: str | None = None) -> int:
        ...

    def realtime_window(self, db, thread_id: str, cursor: int | None, *, through: int | None = None,
                        limit: int = 64) -> tuple[int, list[dict] | None]:
        ...

    def fetch_realtime_events_after(
        self,
        last_seq: int,
        *,
        exclude_origin: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        ...

    def upsert_worker_node(
        self,
        worker_id: str,
        *,
        role: str = "worker",
        pid: int | None = None,
        status: str = "alive",
    ) -> None:
        ...

    def is_worker_node_alive(self, worker_id: str, cutoff_iso: str) -> bool:
        ...

    def list_worker_nodes(self) -> list[dict[str, Any]]:
        ...

    def close(self) -> None:
        ...
