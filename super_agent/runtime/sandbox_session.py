"""Task-round sandbox lifecycle for the direct-model executor.

A ``SandboxSession`` owns exactly one main sandbox instance for one executor
round. It centralises creation, upload, change export and cleanup so callers
hold a generation-bound handle instead of a bare ``sandbox_id``.

State machine::

    NEW -> PREPARING -> READY -> CLOSING -> CLOSED
                  \\-> FAILED -> CLOSING -> CLOSED

* Preparation starts at most once; concurrent callers wait for and observe the
  same outcome (same sandbox id or the same exception).
* The instance is registered in the cleanup registry as soon as creation
  returns an id, before files are uploaded, so every path after creation has a
  delete call or a trackable cleanup record.
* ``close`` is idempotent. If it races with an in-flight create/upload, the
  late result is deleted by the preparing thread and the session still ends in
  CLOSED. A failed delete is recorded as a retryable cleanup item tied to the
  owner that created the instance.
* A create failure without an id cannot be deleted here; it is reported as an
  alert and relies on the backend's bounded expiry (or manual cleanup when no
  expiry is configured). Preparation is never retried in a loop.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
import threading
import time
from typing import Any, Callable, Mapping

from .startup_timing import mark_timing

log = logging.getLogger(__name__)


class SandboxState(str, Enum):
    NEW = "new"
    PREPARING = "preparing"
    READY = "ready"
    FAILED = "failed"
    CLOSING = "closing"
    CLOSED = "closed"


class SandboxSessionError(RuntimeError):
    """Base error for sandbox lifecycle violations."""


class SandboxSessionClosed(SandboxSessionError):
    """The session is closing or closed; its handle is no longer usable."""


class SandboxSessionStale(SandboxSessionError):
    """A handle, cache or result from another sandbox generation was presented."""


class SandboxAborted(SandboxSessionError):
    """Execution stopped before the sandbox upload started."""


@dataclass
class CleanupRecord:
    sandbox_id: str
    owner: str
    reason: str
    error: str
    created_at: float
    attempts: int = 0


class SandboxCleanupRegistry:
    """Process-local ownership records and retryable cleanup items for sandboxes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[str, str] = {}
        self._pending: dict[str, CleanupRecord] = {}
        self._alerts: list[dict[str, Any]] = []

    def register(self, sandbox_id: str, owner: str) -> None:
        with self._lock:
            existing = self._owners.get(sandbox_id)
            if existing is not None and existing != owner:
                raise SandboxSessionError(f"sandbox {sandbox_id} is already owned by another session")
            self._owners[sandbox_id] = owner

    def owner_of(self, sandbox_id: str) -> str | None:
        with self._lock:
            return self._owners.get(sandbox_id)

    def mark_released(self, sandbox_id: str) -> None:
        with self._lock:
            self._owners.pop(sandbox_id, None)
            self._pending.pop(sandbox_id, None)

    def record_pending(self, sandbox_id: str, owner: str, *, reason: str, error: str) -> CleanupRecord:
        with self._lock:
            existing = self._pending.get(sandbox_id)
            if existing is not None:
                existing.reason = reason
                existing.error = error
                return existing
            record = CleanupRecord(
                sandbox_id=sandbox_id, owner=owner, reason=reason, error=error, created_at=time.time(),
            )
            self._pending[sandbox_id] = record
            return record

    def pending(self) -> list[CleanupRecord]:
        with self._lock:
            return [CleanupRecord(**vars(item)) for item in self._pending.values()]

    def alerts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._alerts]

    def alert(self, *, owner: str, reason: str, error: str, timeout_seconds: int | None) -> None:
        """Report a create result that cannot be reclaimed directly (no id or conflicting ownership)."""
        bounded = timeout_seconds is not None
        record = {
            "owner": owner,
            "reason": reason,
            "error": error,
            "timeout_seconds": timeout_seconds,
            "bounded_expiry": bounded,
            "created_at": time.time(),
        }
        with self._lock:
            self._alerts.append(record)
            if len(self._alerts) > 64:
                del self._alerts[:-64]
        if reason == "create_failed":
            if bounded:
                log.warning(
                    "Sandbox create returned no id for %s (%s); relying on bounded expiry of %ss",
                    owner, reason, timeout_seconds,
                )
            else:
                log.error(
                    "Sandbox create returned no id for %s (%s) without an expiry; manual cleanup may be required",
                    owner, reason,
                )
        else:
            log.error("Sandbox lifecycle alert for %s: %s", owner, reason)

    def retry(self, client: Any, sandbox_id: str, *, owner: str) -> bool:
        """Retry deletion of a pending item after verifying the instance belongs to ``owner``."""
        with self._lock:
            record = self._pending.get(sandbox_id)
            registered = self._owners.get(sandbox_id)
            if record is None or registered != owner or record.owner != owner:
                return False
            record.attempts += 1
        try:
            client.delete_sandbox(sandbox_id)
        except Exception as exc:  # noqa: BLE001 - recorded for the next retry
            with self._lock:
                record.error = f"{type(exc).__name__}: {exc}"
            return False
        self.mark_released(sandbox_id)
        return True


_DEFAULT_REGISTRY = SandboxCleanupRegistry()


def default_cleanup_registry() -> SandboxCleanupRegistry:
    return _DEFAULT_REGISTRY


def pending_cleanups(registry: SandboxCleanupRegistry | None = None) -> list[CleanupRecord]:
    """Snapshot of cleanup items awaiting a successful delete."""
    return (registry or _DEFAULT_REGISTRY).pending()


class SandboxHandle:
    """Generation-bound reference to a ready sandbox; rejects stale use."""

    __slots__ = ("_session", "generation", "sandbox_id")

    def __init__(self, session: "SandboxSession", generation: int, sandbox_id: str) -> None:
        self._session = session
        self.generation = generation
        self.sandbox_id = sandbox_id

    def ensure_current(self) -> "SandboxHandle":
        self._session._require_current(self.generation)
        return self

    def export_changes(self) -> dict[str, Any]:
        return self._session.export_changes(self)

    def close(self) -> None:
        self._session.close()


class SandboxSession:
    """Owns one main sandbox for one executor round (eager in S1)."""

    def __init__(
        self,
        client: Any,
        *,
        image: str,
        timeout_seconds: int | None,
        env: Mapping[str, str] | None = None,
        network_policy: str = "deny_all",
        upload_bundle: Mapping[str, bytes] | None = None,
        owner: str = "",
        generation: int = 1,
        should_upload: Callable[[], bool] | None = None,
        registry: SandboxCleanupRegistry | None = None,
    ) -> None:
        self._client = client
        self._image = image
        self._timeout_seconds = timeout_seconds
        self._env = dict(env or {})
        self._network_policy = network_policy
        self._upload_bundle = dict(upload_bundle or {})
        self._owner = owner or f"session-{id(self)}"
        self._generation = int(generation)
        self._should_upload = should_upload
        self._registry = registry or _DEFAULT_REGISTRY
        self._cond = threading.Condition()
        self._state = SandboxState.NEW
        self._sandbox_id: str = ""
        self._error: BaseException | None = None
        self._close_requested = False
        self._preparing = False
        self._finalized = False

    # -- read-only views -------------------------------------------------
    @property
    def state(self) -> SandboxState:
        with self._cond:
            return self._state

    @property
    def sandbox_id(self) -> str:
        with self._cond:
            return self._sandbox_id

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def generation(self) -> int:
        with self._cond:
            return self._generation

    @property
    def error(self) -> BaseException | None:
        with self._cond:
            return self._error

    @property
    def client(self) -> Any:
        return self._client

    @property
    def upload_bundle(self) -> dict[str, bytes]:
        return dict(self._upload_bundle)

    @property
    def aborted(self) -> bool:
        return isinstance(self.error, SandboxAborted)

    @property
    def is_ready(self) -> bool:
        with self._cond:
            return self._state is SandboxState.READY

    # -- lifecycle -------------------------------------------------------
    def prepare(self) -> "SandboxSession":
        """Start creation+upload once and wait for the shared outcome."""
        with self._cond:
            if self._state is SandboxState.READY:
                return self
            if self._state is SandboxState.FAILED:
                raise self._stored_error()
            if self._state in (SandboxState.CLOSING, SandboxState.CLOSED):
                raise SandboxSessionClosed("sandbox session is closed")
            if self._state is SandboxState.PREPARING:
                while self._state is SandboxState.PREPARING:
                    self._cond.wait()
                if self._state is SandboxState.READY:
                    return self
                if self._state is SandboxState.FAILED:
                    raise self._stored_error()
                raise SandboxSessionClosed("sandbox session is closed")
            self._state = SandboxState.PREPARING
            self._preparing = True
            self._cond.notify_all()
        self._prepare_once()
        with self._cond:
            if self._state is SandboxState.READY:
                return self
            if self._state is SandboxState.FAILED:
                raise self._stored_error()
            raise SandboxSessionClosed("sandbox session is closed")

    def ensure_ready(self) -> SandboxHandle:
        """Return a generation-bound handle; prepares the sandbox if needed."""
        self.prepare()
        with self._cond:
            if self._state is not SandboxState.READY:
                if self._state in (SandboxState.CLOSING, SandboxState.CLOSED):
                    raise SandboxSessionClosed("sandbox session is closed")
                raise self._stored_error()
            return SandboxHandle(self, self._generation, self._sandbox_id)

    def export_changes(self, handle: SandboxHandle | None = None) -> dict[str, Any]:
        """Download sandbox changes for the current generation only."""
        with self._cond:
            self._require_current_locked(handle.generation if handle is not None else self._generation)
            generation = self._generation
            sandbox_id = self._sandbox_id
        changes = self._client.download_changes(sandbox_id)
        with self._cond:
            if self._state is not SandboxState.READY:
                raise SandboxSessionStale("sandbox session left READY while exporting changes; result discarded")
            if self._generation != generation:
                raise SandboxSessionStale("sandbox generation changed while exporting changes; result discarded")
        return changes

    def regenerate(self, *, generation: int | None = None) -> SandboxHandle:
        """S4: rebind this session to a fresh generation after the old instance is invalid.

        The caller has already verified the replacement instance; this discards
        the old handle, starts from a fresh upload bundle in the new generation
        and invalidates every handle bound to an earlier generation. When
        ``generation`` is given (the verified candidate's generation) it becomes
        the session generation instead of ``previous + 1``.
        """
        with self._cond:
            if self._state is not SandboxState.READY:
                raise SandboxSessionError(
                    f"only a ready session can be regenerated (state={self._state.value})")
            previous = self._generation
            target = int(generation) if generation is not None else previous + 1
            if target <= previous:
                raise SandboxSessionError("regenerated sandbox generation must increase")
            self._generation = target
            previous_owner = self._owner
            generation = self._generation
            if self._owner and self._owner.endswith(":gen-%d" % previous):
                self._owner = self._owner[: -len(":gen-%d" % previous)] + f":gen-{generation}"
            self._sandbox_id = ""
            self._state = SandboxState.NEW
            self._finalized = False
            self._close_requested = False
            self._cond.notify_all()
        try:
            self.prepare()
        except BaseException:
            with self._cond:
                self._owner = previous_owner
            raise
        with self._cond:
            if self._state is not SandboxState.READY:
                raise self._stored_error()
            return SandboxHandle(self, self._generation, self._sandbox_id)

    def adopt_generation(self, *, generation: int, sandbox_id: str) -> "SandboxHandle":
        """S4: adopt an already-prepared and verified candidate instance as this
        session's new generation (instead of creating another fresh sandbox).

        The candidate has already created the instance, restored the verified
        checkpoint content into it and proved the content hash. This method binds
        the *same* session to that exact instance, advances the generation and
        owner, moves cleanup ownership to the new owner, and reclaims the old
        generation instance. Old handles therefore become stale while the
        restored content remains the live worktree.
        """
        with self._cond:
            if self._state is not SandboxState.READY:
                raise SandboxSessionError(
                    f"only a ready session can adopt a generation (state={self._state.value})")
            previous = self._generation
            previous_sandbox_id = self._sandbox_id
            if generation <= previous:
                raise SandboxSessionError("adopted generation must increase")
            if not isinstance(sandbox_id, str) or not sandbox_id.strip():
                raise SandboxSessionError("adopted sandbox id must be a non-empty string")
            sandbox_id = sandbox_id.strip()
            new_owner = self._owner
            if new_owner.endswith(":gen-%d" % previous):
                new_owner = new_owner[: -len(":gen-%d" % previous)] + f":gen-{generation}"
            else:
                new_owner = f"{new_owner}:gen-{generation}"
            self._generation = generation
            self._owner = new_owner
            self._sandbox_id = sandbox_id
            self._state = SandboxState.READY
            self._error = None
            self._cond.notify_all()
        # Transfer cleanup ownership from the candidate (which used the previous
        # owner label) to this session's new generation owner.
        self._registry.mark_released(sandbox_id)
        self._registry.register(sandbox_id, new_owner)
        # Reclaim the old generation instance; it is confirmed invalid.
        if previous_sandbox_id and previous_sandbox_id != sandbox_id:
            try:
                self._client.delete_sandbox(previous_sandbox_id)
                mark_timing("sandbox_released")
                self._registry.mark_released(previous_sandbox_id)
            except Exception as exc:  # noqa: BLE001 - recorded for retry, never blocks
                self._registry.record_pending(
                    previous_sandbox_id, new_owner, reason="replace_delete_failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
                self._registry.alert(owner=new_owner, reason="replace_delete_failed",
                                     error=str(exc), timeout_seconds=self._timeout_seconds)
        return SandboxHandle(self, generation, sandbox_id)

    def detach(self) -> None:
        """Release this session's cleanup claim without deleting the instance.

        Used for a verified candidate whose instance was adopted by another
        generation of the session; its cleanup is now owned by the adopter.
        """
        with self._cond:
            sandbox_id = self._sandbox_id
            self._finalized = True
            self._state = SandboxState.CLOSED
            self._cond.notify_all()
        if sandbox_id:
            self._registry.mark_released(sandbox_id)

    def close(self) -> None:
        """Idempotent teardown; waits for no in-flight call, late results are deleted on arrival."""
        with self._cond:
            if self._state in (SandboxState.CLOSING, SandboxState.CLOSED):
                return
            self._close_requested = True
            self._state = SandboxState.CLOSING
            self._cond.notify_all()
            if self._preparing:
                # The preparing thread owns the late create/upload result and will finish the close.
                return
        self._finalize_close()

    def retry_cleanup(self) -> bool:
        """Retry deletion after a failed close; ownership must match the recorded instance."""
        sandbox_id = self.sandbox_id
        if not sandbox_id:
            return False
        mark_timing("release_start")
        if self._registry.retry(self._client, sandbox_id, owner=self._owner):
            mark_timing("sandbox_released")
            return True
        mark_timing("release_failed")
        return False

    # -- internals -------------------------------------------------------
    def _stored_error(self) -> BaseException:
        return self._error or SandboxSessionError("sandbox preparation failed")

    def _require_current(self, generation: int) -> None:
        with self._cond:
            self._require_current_locked(generation)

    def _require_current_locked(self, generation: int) -> None:
        if self._state in (SandboxState.CLOSING, SandboxState.CLOSED):
            raise SandboxSessionClosed("sandbox session is closed")
        if self._state is not SandboxState.READY:
            raise SandboxSessionError(f"sandbox session is not ready ({self._state.value})")
        if self._generation != generation:
            raise SandboxSessionStale("sandbox handle belongs to a stale generation")

    def _settle(self, state: SandboxState, *, error: BaseException | None = None) -> None:
        with self._cond:
            self._error = error
            self._preparing = False
            if self._close_requested:
                self._state = SandboxState.CLOSING
                self._cond.notify_all()
                finalize = True
            else:
                self._state = state
                self._cond.notify_all()
                finalize = False
        if finalize:
            self._finalize_close()

    def _prepare_once(self) -> None:
        try:
            mark_timing("sandbox_create_start")
            sandbox_id = self._client.create_sandbox(
                image=self._image,
                timeout_seconds=self._timeout_seconds,
                env=dict(self._env),
                network_policy=self._network_policy,
            )
            if not isinstance(sandbox_id, str) or not sandbox_id.strip():
                raise RuntimeError("sandbox create did not return an instance id")
            sandbox_id = sandbox_id.strip()
        except Exception as exc:  # noqa: BLE001 - preserved for every waiter
            self._registry.alert(
                owner=self._owner, reason="create_failed",
                error=f"{type(exc).__name__}: {exc}", timeout_seconds=self._timeout_seconds,
            )
            self._settle(SandboxState.FAILED, error=exc)
            return
        mark_timing("sandbox_created")
        # Register ownership before any upload so a failed upload is still reclaimable.
        try:
            self._registry.register(sandbox_id, self._owner)
        except Exception as exc:  # noqa: BLE001 - never delete an instance owned by another session
            self._registry.record_pending(
                sandbox_id, self._owner, reason="ownership_conflict",
                error=f"{type(exc).__name__}: {exc}",
            )
            self._registry.alert(
                owner=self._owner, reason="ownership_conflict",
                error=f"{type(exc).__name__}: {exc}", timeout_seconds=self._timeout_seconds,
            )
            self._settle(SandboxState.FAILED, error=exc)
            return
        with self._cond:
            self._sandbox_id = sandbox_id
        if self._close_requested:
            self._settle(SandboxState.FAILED, error=SandboxSessionClosed("closed during sandbox creation"))
            return
        if self._should_upload is not None and self._should_upload():
            self._settle(SandboxState.FAILED, error=SandboxAborted("execution stopped before sandbox upload"))
            return
        mark_timing("sandbox_upload_start")
        try:
            self._client.upload_files(sandbox_id, dict(self._upload_bundle))
        except Exception as exc:  # noqa: BLE001 - preserved for every waiter
            self._settle(SandboxState.FAILED, error=exc)
            return
        mark_timing("sandbox_ready")
        self._settle(SandboxState.READY)

    def _finalize_close(self) -> None:
        with self._cond:
            if self._finalized:
                return
            self._finalized = True
            self._state = SandboxState.CLOSING
            self._cond.notify_all()
            sandbox_id = self._sandbox_id
        if sandbox_id:
            self._delete_owned(sandbox_id)
        with self._cond:
            self._state = SandboxState.CLOSED
            self._cond.notify_all()

    def _delete_owned(self, sandbox_id: str) -> None:
        try:
            mark_timing("release_start")
            owner = self._registry.owner_of(sandbox_id)
            if owner != self._owner:
                raise SandboxSessionError(
                    f"sandbox {sandbox_id} ownership mismatch; refusing to delete another session's instance"
                )
            self._client.delete_sandbox(sandbox_id)
            mark_timing("sandbox_released")
            self._registry.mark_released(sandbox_id)
        except Exception as exc:  # noqa: BLE001 - tracked as retryable cleanup
            mark_timing("release_failed")
            self._registry.record_pending(
                sandbox_id, self._owner, reason="close_delete_failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            log.error(
                "Sandbox %s cleanup failed and was recorded for retry (%s)",
                sandbox_id, type(exc).__name__,
            )
            if self._timeout_seconds is None:
                log.error(
                    "Sandbox %s has no expiry and needs manual cleanup (%s)",
                    sandbox_id, type(exc).__name__,
                )
