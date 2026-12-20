"""Step checkpoints, execution leases and idempotent side-effect intents."""
from __future__ import annotations

from typing import Any, Callable

from ...domain.clock import now
from .config import ContextSettings
from .models import Checkpoint, TaskState
from .storage import ContextStore


class LeaseConflict(RuntimeError):
    """Another executor owns the live lease for this task."""


class CheckpointManager:
    def __init__(self, store: ContextStore, settings: ContextSettings, *, owner: str = ""):
        self.store = store
        self.settings = settings
        self.owner = owner

    def save(self, state: TaskState, *, cursor: int, snapshot_sha256: str,
             snapshot_ref: str, pending: list[dict[str, Any]] | None = None,
             evidence: list[dict[str, Any]] | None = None,
             budget_ref: str = "", lease_until: str = "",
             last_seq: int = 0, assignment: str = "", epoch: int = 0,
             tools_version: str = "", prompt_version: str = "",
             project: str = "", state_revision: int = 0, workset_ref: str = "",
             base_ref: str = "", tools_ref: str = "", history_ref: str = "",
             pressure_json: str = "{}") -> Checkpoint:
        # The execution lease owner is authoritative: an old holder whose lease
        # was taken over must not write a checkpoint even if its checkpoint row
        # timestamp has already expired.
        lease = self.store.lease_state(state.task_id)
        if lease.get("lease_owner") and lease["lease_owner"] != self.owner:
            raise LeaseConflict(f"task leased by {lease['lease_owner']}")
        previous = self.store.get_checkpoint(state.task_id)
        if previous and previous.lease_owner and previous.lease_until > now() and previous.lease_owner != self.owner:
            raise LeaseConflict(f"checkpoint leased by {previous.lease_owner}")
        checkpoint = Checkpoint(
            task_id=state.task_id, revision=state.revision, cursor=cursor,
            lease_owner=self.owner, lease_until=lease_until,
            snapshot_sha256=snapshot_sha256, snapshot_ref=snapshot_ref,
            pending=list(pending or []), evidence=list(evidence or []),
            budget_ref=budget_ref, next_action=state.next_action,
            last_seq=int(last_seq or 0), assignment=assignment, epoch=int(epoch or 0),
            tools_version=tools_version, prompt_version=prompt_version,
            created_at=now(), project=project, state_revision=int(state_revision or 0),
            workset_ref=workset_ref, base_ref=base_ref, tools_ref=tools_ref,
            history_ref=history_ref, pressure_json=pressure_json or "{}",
        )
        self.store.save_checkpoint(checkpoint)
        # A stable event ID deduplicates replays of the same checkpoint write.
        self.store.record_event(
            f"checkpoint:{state.task_id}:{checkpoint.revision}", state.task_id,
            "checkpoint_saved", {"revision": checkpoint.revision, "cursor": cursor},
        )
        return checkpoint

    def resume(self, task_id: str, *, authorize: Callable[[str, Checkpoint], bool] | None = None,
               expected_snapshot_sha256: str = "") -> dict[str, Any]:
        checkpoint = self.store.get_checkpoint(task_id)
        if checkpoint is None:
            return {"status": "no_checkpoint"}
        if (checkpoint.lease_owner and checkpoint.lease_owner != self.owner and checkpoint.lease_until > now()):
            return {"status": "lease_held", "lease_owner": checkpoint.lease_owner}
        if authorize is not None and not authorize(task_id, checkpoint):
            return {"status": "unauthorized"}
        if expected_snapshot_sha256 and checkpoint.snapshot_sha256 and checkpoint.snapshot_sha256 != expected_snapshot_sha256:
            return {"status": "snapshot_mismatch"}
        state = self.store.get_state(task_id)
        if state is None:
            return {"status": "missing_state"}
        unresolved_intents = [item for item in self.store.intents(task_id)
                              if item.get("status") != "confirmed"]
        if checkpoint.pending or unresolved_intents:
            unresolved = [item for item in checkpoint.pending if item.get("status") != "confirmed"]
            if unresolved or unresolved_intents:
                return {"status": "needs_verification", "checkpoint": checkpoint.to_dict(),
                        "pending": unresolved, "intents": unresolved_intents,
                        "state": state.projection()}
        return {"status": "resumed", "checkpoint": checkpoint.to_dict(), "state": state.projection()}

    def record_intent(self, task_id: str, intent_key: str, payload: dict[str, Any]) -> bool:
        return self.store.record_intent(task_id, intent_key, payload)

    def confirm_intent(self, task_id: str, intent_key: str, result: dict[str, Any]) -> None:
        self.store.confirm_intent(task_id, intent_key, result)
