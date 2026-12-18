"""Sandbox start policies for the direct-model executor (S2).

The executor keeps preparing the worktree, verifying the fixed baseline and
freezing the upload bundle before any inference, but the *remote* sandbox
creation and upload can start at different points:

* ``eager``    - prepare synchronously before the model loop (S1 behaviour).
* ``parallel`` - hand creation+upload to a bounded background pool and start
                 the model loop immediately. Tools that need the sandbox wait
                 for the same shared preparation result.
* ``lazy``     - create the sandbox on the first tool/verification/import need.
                 A task whose contract explicitly allows a workspace-free
                 result (and whose required checks are all local) may exit
                 without creating any sandbox.

A controller owns exactly one :class:`SandboxSession` for one executor round.
The policy is chosen at task start and kept for every round of that task.
"""
from __future__ import annotations

import contextvars
import threading
import time
from typing import Any, Callable

from ..config import DIRECT_MODEL_SANDBOX_START_POLICIES
from ..domain.errors import UserError
from .sandbox_session import SandboxAborted, SandboxSession, SandboxState

SANDBOX_START_EAGER = "eager"
SANDBOX_START_PARALLEL = "parallel"
SANDBOX_START_LAZY = "lazy"

# Bounded concurrency for background create+upload tasks. Kept as a module
# default so tests can substitute a pool with a smaller limit.
DEFAULT_PREPARE_CONCURRENCY = 4


def normalize_sandbox_start_policy(value: Any) -> str:
    """Return a validated policy name; invalid values are rejected, not defaulted."""
    if not isinstance(value, str) or value not in DIRECT_MODEL_SANDBOX_START_POLICIES:
        raise UserError("direct_model_sandbox_start must be eager, parallel, or lazy")
    return value


class SandboxPreparePool:
    """Daemon-thread pool with a hard concurrency cap for background preparation.

    A submitted callable keeps the caller's contextvars (so worker timing
    events land in the same trace) and waits for a slot inside its own thread;
    ``submit`` therefore never blocks the model loop when the pool is full.
    """

    def __init__(self, limit: int = DEFAULT_PREPARE_CONCURRENCY) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("sandbox prepare pool limit must be a positive integer")
        self.limit = limit
        self._semaphore = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._active = 0
        self._peak = 0
        self._submitted = 0

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def peak(self) -> int:
        with self._lock:
            return self._peak

    @property
    def submitted(self) -> int:
        with self._lock:
            return self._submitted

    def submit(self, fn: Callable[[], Any]) -> threading.Thread:
        context = contextvars.copy_context()
        with self._lock:
            self._submitted += 1

        def runner() -> None:
            with self._semaphore:
                with self._lock:
                    self._active += 1
                    self._peak = max(self._peak, self._active)
                try:
                    context.run(fn)
                finally:
                    with self._lock:
                        self._active -= 1

        thread = threading.Thread(target=runner, name="sa-sandbox-prepare", daemon=True)
        thread.start()
        return thread


_DEFAULT_POOL = SandboxPreparePool()


def default_prepare_pool() -> SandboxPreparePool:
    return _DEFAULT_POOL


class SandboxStartController:
    """Round-scoped start policy on top of one ``SandboxSession``."""

    def __init__(
        self,
        session: SandboxSession,
        *,
        policy: str = SANDBOX_START_EAGER,
        pool: SandboxPreparePool | None = None,
        can_start: Callable[[], bool] | None = None,
    ) -> None:
        self.session = session
        self.policy = normalize_sandbox_start_policy(policy)
        self._pool = pool or _DEFAULT_POOL
        self._can_start = can_start or (lambda: True)
        self._lock = threading.Lock()
        self._started = False
        self._background = False
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self._started_at = 0.0
        self._ready_at = 0.0
        self._finished = threading.Event()

    # -- read-only views -------------------------------------------------
    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def background(self) -> bool:
        with self._lock:
            return self._background

    @property
    def error(self) -> BaseException | None:
        with self._lock:
            return self._error

    @property
    def sandbox_id(self) -> str:
        return self.session.sandbox_id

    @property
    def state(self) -> SandboxState:
        return self.session.state

    def failure_reason(self) -> str:
        error = self.error
        if error is None:
            return ""
        return f"{type(error).__name__}: {error}"

    def status(self) -> dict[str, Any]:
        error = self.error
        return {
            "policy": self.policy,
            "state": self.session.state.value,
            "started": self.started,
            "background": self.background,
            "sandbox_id": self.session.sandbox_id,
            "prepare_failed": error is not None,
            "error_type": type(error).__name__ if error is not None else "",
            "started_at": self._started_at,
            "ready_at": self._ready_at,
        }

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        """Eager start: prepare synchronously and propagate any failure."""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._started_at = time.monotonic()
        try:
            self.session.prepare()
        except BaseException as exc:
            self._record_error(exc)
            raise
        self._record_ready()

    def start_background(self) -> None:
        """Parallel start: prepare in the bounded pool and return immediately."""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._background = True
            self._started_at = time.monotonic()
        if not self._can_start():
            self._record_error(SandboxAborted("execution stopped before sandbox preparation"))
            self._finished.set()
            return
        self._thread = self._pool.submit(self._run_background)

    def _run_background(self) -> None:
        try:
            if not self._can_start():
                raise SandboxAborted("execution stopped before sandbox preparation")
            self.session.prepare()
        except BaseException as exc:  # noqa: BLE001 - surfaced to every waiter
            self._record_error(exc)
        else:
            self._record_ready()
        finally:
            self._finished.set()

    def ensure_ready(self):
        """Resolve the current generation handle, preparing on demand in lazy mode."""
        if self.policy == SANDBOX_START_LAZY:
            start_now = False
            with self._lock:
                if not self._started:
                    self._started = True
                    self._started_at = time.monotonic()
                    start_now = True
            if start_now:
                if not self._can_start():
                    error = SandboxAborted("execution stopped before sandbox preparation")
                    self._record_error(error)
                    self._finished.set()
                    raise error
                try:
                    self.session.prepare()
                except BaseException as exc:
                    self._record_error(exc)
                    self._finished.set()
                    raise
                self._record_ready()
        elif self.policy == SANDBOX_START_PARALLEL:
            with self._lock:
                started = self._started
            if not started:
                self.start_background()
        try:
            handle = self.session.ensure_ready()
        except BaseException as exc:
            self._record_error(exc)
            raise
        self._record_ready()
        return handle

    def wait_background(self, timeout: float | None = None) -> bool:
        """Wait for the background preparation thread (tests/diagnostics)."""
        thread = self._thread
        if thread is None:
            return self._finished.wait(timeout)
        thread.join(timeout)
        return not thread.is_alive()

    def close(self) -> None:
        self.session.close()

    # -- internals -------------------------------------------------------
    def _record_error(self, error: BaseException) -> None:
        with self._lock:
            if self._error is None:
                self._error = error

    def _record_ready(self) -> None:
        with self._lock:
            if not self._ready_at:
                self._ready_at = time.monotonic()


def workspace_free_exit_allowed(
    task: dict[str, Any],
    *,
    writable: bool,
    policy: str,
    sandbox_started: bool,
    jit_manager: Any = None,
) -> bool:
    """Whether a lazy round may finish without creating the main sandbox.

    Only tasks whose contract explicitly allows a workspace-free result and
    whose required checks are all local may exit with zero sandbox creation.
    Coding tasks that lack changes remain rejected by the existing rules.
    """
    if policy != SANDBOX_START_LAZY or sandbox_started:
        return False
    if task.get("allow_no_workspace") is not True:
        return False
    if writable:
        return False
    if jit_manager is not None:
        # JIT verification/final gate depends on a live sandbox export unless
        # every check is local; keep the conservative rule.
        return False
    return True
