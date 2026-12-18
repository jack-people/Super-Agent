"""S4: conservative same-ticket sandbox replacement.

A replacement is allowed only after the instance is *confirmed* invalid, the
checkpoint is a verifiable boundary, all side effects are resolved, and the
budget/deadline/authorization are unchanged.  Unknown execution results are
never retried blindly; they block for human verification.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from typing import Any, Callable, Mapping

from ..tools.cli.testing import decode_files, snapshot
from .sandbox_session import (
    SandboxCleanupRegistry, SandboxHandle, SandboxSession, SandboxState,
)


class SandboxInvalid(RuntimeError):
    """The remote instance is confirmed gone; not a transient network error."""


class SandboxReplacementBlocked(RuntimeError):
    """Replacement was denied; the reason is safe to report to the model/operator."""


class FailureKind(str, Enum):
    TRANSIENT = "transient_connection"
    INSTANCE_INVALID = "instance_invalid"
    RESULT_UNKNOWN = "result_unknown"
    PERMISSION_DENIED = "permission_denied"
    BUSINESS_CHECK = "business_check_failed"


def classify_sandbox_failure(exc: BaseException) -> FailureKind:
    """Conservative classifier: ambiguity always becomes RESULT_UNKNOWN."""
    if isinstance(exc, SandboxInvalid):
        return FailureKind.INSTANCE_INVALID
    text = str(exc).lower()
    if "permission" in text or "forbidden" in text or "401" in text or "403" in text:
        return FailureKind.PERMISSION_DENIED
    if isinstance(exc, PermissionError):
        return FailureKind.PERMISSION_DENIED
    if isinstance(exc, (ConnectionError, TimeoutError)) or "connection" in text or "timeout" in text:
        return FailureKind.TRANSIENT
    if any(word in text for word in ("unknown", "ambiguous", "unconfirmed", "lost_result")):
        return FailureKind.RESULT_UNKNOWN
    return FailureKind.RESULT_UNKNOWN


@dataclass(frozen=True)
class ReplacementDecision:
    allowed: bool
    reason: str = ""
    kind: FailureKind = FailureKind.RESULT_UNKNOWN

    @property
    def blocked(self) -> bool:
        return not self.allowed


@dataclass
class SandboxProfile:
    client: Any
    image: str
    timeout_seconds: int | None
    env: Mapping[str, str] = field(default_factory=dict)
    network_policy: str = "deny_all"
    upload_bundle: Mapping[str, bytes] = field(default_factory=dict)
    owner: str = ""
    registry: SandboxCleanupRegistry | None = None
    should_upload: Callable[[], bool] | None = None

    def new_session(self, generation: int) -> SandboxSession:
        return SandboxSession(
            self.client, image=self.image, timeout_seconds=self.timeout_seconds,
            env=self.env, network_policy=self.network_policy,
            upload_bundle=self.upload_bundle, owner=self.owner,
            generation=generation, registry=self.registry,
            should_upload=self.should_upload,
        )


def replacement_gate(*, enabled: bool, exc: BaseException, task: Mapping[str, Any],
                     checkpoint: Any, context_enabled: bool,
                     unresolved_intents: list[dict[str, Any]],
                     unknown_side_effects: list[str],
                     baseline_ok: bool, snapshot_ok: bool, budget_ok: bool,
                     deadline_ok: bool, authorization_ok: bool,
                     attempts_used: int, max_attempts: int = 1) -> ReplacementDecision:
    """Apply S4 conditions in fail-closed order."""
    kind = classify_sandbox_failure(exc)
    if not enabled:
        return ReplacementDecision(False, "sandbox_replacement_disabled", kind)
    if kind is not FailureKind.INSTANCE_INVALID:
        return ReplacementDecision(False, f"not_confirmed_invalid:{kind.value}", kind)
    if not context_enabled:
        return ReplacementDecision(False, "context_management_disabled", kind)
    if checkpoint is None:
        return ReplacementDecision(False, "no_checkpoint", kind)
    if not getattr(checkpoint, "snapshot_sha256", ""):
        return ReplacementDecision(False, "checkpoint_without_snapshot", kind)
    if not getattr(checkpoint, "last_seq", 0):
        return ReplacementDecision(False, "checkpoint_without_session_cursor", kind)
    if str(getattr(checkpoint, "task_id", "")) != str(task.get("id") or ""):
        return ReplacementDecision(False, "task_identity_mismatch", kind)
    if task.get("revision") is not None and int(task["revision"]) != int(getattr(checkpoint, "revision", 0)):
        return ReplacementDecision(False, "task_revision_mismatch", kind)
    if unresolved_intents:
        return ReplacementDecision(False, "unresolved_intents", kind)
    if unknown_side_effects:
        return ReplacementDecision(False, "unknown_side_effects", kind)
    for name, ok in (
        ("baseline", baseline_ok), ("snapshot", snapshot_ok), ("budget", budget_ok),
        ("deadline", deadline_ok), ("authorization", authorization_ok),
    ):
        if not ok:
            return ReplacementDecision(False, f"{name}_not_verified", kind)
    if int(attempts_used) >= int(max_attempts):
        return ReplacementDecision(False, "replacement_limit_reached", kind)
    return ReplacementDecision(True, "confirmed_invalid_instance", kind)


def interruption_action(position: str, *, verified_snapshot: bool,
                        unknown_side_effect: bool) -> dict[str, Any]:
    """S4 decision table, exposed for tests and the operations runbook."""
    if position == "before_dispatch":
        return {"action": "redispatch", "allowed": True}
    if position == "read_only_request":
        return {"action": "reread_after_version_check", "allowed": verified_snapshot}
    if position == "write_confirmed":
        return {"action": "restore_verified_snapshot", "allowed": verified_snapshot}
    if position in ("command", "mcp_external"):
        if unknown_side_effect:
            return {"action": "pause_for_human_reconciliation", "allowed": False}
        return {"action": "verify_provider_receipt", "allowed": verified_snapshot}
    if position == "step_committed_before_checkpoint":
        return {"action": "reconcile_cursor_from_committed_step", "allowed": verified_snapshot,
                "double_charge": False}
    if position in ("cancelled", "authorization_revoked", "budget_exhausted"):
        return {"action": "stop_without_replacement", "allowed": False}
    return {"action": "pause_for_human_reconciliation", "allowed": False}


class SandboxReplacementController:
    """Create and verify one fresh sandbox generation before resuming work."""

    def __init__(self, profile: SandboxProfile, *, max_attempts: int = 1,
                 on_ready: Callable[[SandboxSession, SandboxHandle], None] | None = None) -> None:
        self.profile = profile
        self.max_attempts = int(max_attempts)
        self.attempts = 0
        self.decisions: list[dict[str, Any]] = []
        self.replacements: list[str] = []
        self._on_ready = on_ready

    def replace(self, old_session: SandboxSession, *,
                decision: ReplacementDecision,
                expected_snapshot_sha256: str) -> SandboxHandle:
        if not decision.allowed:
            self.decisions.append({"allowed": False, "reason": decision.reason})
            raise SandboxReplacementBlocked(decision.reason)
        if old_session.state is not SandboxState.READY:
            raise SandboxReplacementBlocked("old_sandbox_not_ready")
        if old_session.generation >= 2 ** 31:
            raise SandboxReplacementBlocked("generation_overflow")
        self.attempts += 1
        candidate = self.profile.new_session(old_session.generation + 1)
        self.decisions.append({"allowed": True, "reason": decision.reason,
                               "generation": candidate.generation})
        try:
            candidate.prepare()
            handle = candidate.ensure_ready()
            if not handle.sandbox_id or handle.sandbox_id == old_session.sandbox_id:
                raise SandboxReplacementBlocked("new_instance_identity_matches_old")
            owner = self.profile.registry.owner_of(handle.sandbox_id) if self.profile.registry else None
            if owner and owner != self.profile.owner:
                raise SandboxReplacementBlocked("new_instance_owner_mismatch")
            files = decode_files(candidate.export_changes(handle))
            if snapshot(files) != expected_snapshot_sha256:
                raise SandboxReplacementBlocked("restored_snapshot_mismatch")
            if self.profile.should_upload is not None and self.profile.should_upload():
                raise SandboxReplacementBlocked("execution_stopped_during_replacement")
        except BaseException:
            candidate.close()
            raise
        old_session.close()
        self.replacements.append(handle.sandbox_id)
        if self._on_ready is not None:
            self._on_ready(candidate, handle)
        return handle

    def rebind(self, session: SandboxSession, *,
               decision: ReplacementDecision,
               expected_snapshot_sha256: str,
               restore: Callable[[SandboxSession, SandboxHandle],
                                 dict[str, bytes] | None] | None = None,
               upload_files: Mapping[str, bytes] | None = None,
               generation: int | None = None) -> SandboxHandle:
        """S4 in-place generation swap for a live, confirmed-invalid session.

        The *same* ``SandboxSession`` moves to generation+1 and is declared ready
        only after the restored sandbox matches the verified checkpoint snapshot;
        stale handles from the old generation fail ``ensure_current``. The old
        instance is already gone, so nothing is created on the old generation.

        ``restore(session, handle)`` optionally materialises the durable checkpoint
        snapshot (files relative to the workspace, ``deleted`` list allowed) into
        the fresh candidate before verification. Without it the candidate starts
        from the immutable upload bundle. ``upload_files`` are written only after
        the verified restore (e.g. an explicitly idempotent, not-yet-executed input).
        """
        if not decision.allowed:
            self.decisions.append({"allowed": False, "reason": decision.reason})
            raise SandboxReplacementBlocked(decision.reason)
        if session.state is not SandboxState.READY:
            raise SandboxReplacementBlocked("sandbox_not_ready_for_replacement")
        expected_generation = int(generation) if generation is not None else session.generation + 1
        if expected_generation <= session.generation or expected_generation >= 2 ** 31:
            raise SandboxReplacementBlocked("generation_overflow")
        self.attempts += 1
        candidate = self.profile.new_session(expected_generation)
        self.decisions.append({"allowed": True, "reason": decision.reason,
                               "generation": expected_generation})
        try:
            candidate.prepare()
            handle = candidate.ensure_ready()
            if not handle.sandbox_id or handle.sandbox_id == session.sandbox_id:
                raise SandboxReplacementBlocked("new_instance_identity_matches_old")
            owner = self.profile.registry.owner_of(handle.sandbox_id) if self.profile.registry else None
            if owner and owner != candidate.owner:
                raise SandboxReplacementBlocked("new_instance_owner_mismatch")
            expected_files: dict[str, bytes] | None
            if restore is not None:
                restored = restore(candidate, handle)
                expected_files = dict(restored or {})
            else:
                expected_files = dict(candidate.upload_bundle)
            if upload_files:
                candidate.client.upload_files(handle.sandbox_id, dict(upload_files))
                expected_files.update({str(k): bytes(v) for k, v in upload_files.items()})
            if snapshot(expected_files) != expected_snapshot_sha256:
                raise SandboxReplacementBlocked("restored_snapshot_mismatch")
            actual = decode_files(candidate.export_changes(handle))
            if snapshot(actual) != expected_snapshot_sha256:
                raise SandboxReplacementBlocked("restored_snapshot_mismatch")
            if self.profile.should_upload is not None and self.profile.should_upload():
                raise SandboxReplacementBlocked("execution_stopped_during_replacement")
            # Adopt the verified candidate instance itself. Calling session.regenerate()
            # here would create a *fresh* baseline sandbox and discard the restored
            # checkpoint content that we just proved. Detach the candidate's cleanup
            # claim first so its close does not delete the adopted instance.
            candidate.detach()
            rebound = session.adopt_generation(
                generation=expected_generation, sandbox_id=handle.sandbox_id)
            if rebound.generation != expected_generation:
                raise SandboxReplacementBlocked("generation_mismatch")
            self.replacements.append(handle.sandbox_id)
            return rebound
        except BaseException:
            candidate.close()
            raise

    def status(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "replacements": list(self.replacements),
            "decisions": [dict(item) for item in self.decisions],
        }


def freeze_tools(tools: list[dict[str, Any]], *, generation: int) -> list[dict[str, Any]]:
    """Snapshot tool definitions for the new generation; no schema mutation in place."""
    frozen = json.loads(json.dumps(tools))
    for spec in frozen:
        if isinstance(spec, dict):
            spec["_sandbox_generation"] = int(generation)
    return frozen
