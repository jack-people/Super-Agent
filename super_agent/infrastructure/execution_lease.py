"""Worker execution authority. Only the database grants or extends a dispatch."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import threading

from .job_leases import clock_sql


class ExecutionLost(RuntimeError):
    """Stop this dispatch without retrying its effects or settling the task."""


_current = ContextVar("worker_execution", default=None)


def current():
    return _current.get()


def database_ms(db, backend):
    return int(db.execute(f"SELECT {clock_sql(backend)} AS ms").fetchone()["ms"])


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def owned_state(db, store, task, assignment, *, worker=None, lock=False, allow_cancel=True):
    """Lock tasks before assignments on writes. Legacy direct claims have no deadline."""
    if lock:
        store.lock_task(db, task)
    row = db.execute(
        "SELECT a.worker_id,a.lease_until_ms,t.cancel_requested,t.status,t.actor,t.id,"
        f"t.repository,t.binding_version,t.project_id,{clock_sql(store.backend)} AS checked_ms FROM tasks t "
        "JOIN assignments a ON a.ticket_id=t.id AND a.id=t.current_assignment_id "
        "WHERE t.id=? AND a.id=? AND a.status='running' AND t.status IN ('running','pausing')",
        (task, assignment)).fetchone()
    if not row or (worker is not None and worker != row["worker_id"]) or (not allow_cancel and row["cancel_requested"]):
        return None
    session = current()
    if session is not None and (session.lost.is_set() or session.store is not store
            or (session.task, session.assignment, session.worker) != (task, assignment, row["worker_id"])):
        return None
    deadline = row["lease_until_ms"]
    if deadline is not None and (session is None or deadline <= row["checked_ms"]):
        return None
    return row


def owns(db, store, task, assignment, *, worker=None, lock=False, allow_cancel=True):
    return owned_state(db, store, task, assignment, worker=worker, lock=lock, allow_cancel=allow_cancel) is not None


def require(db, *, allow_cancel=False):
    """Serialize an execution-side effect with takeover, never hold across remote I/O."""
    session = current()
    if session is None:
        return
    if not owns(db, session.store, session.task, session.assignment, lock=True, allow_cancel=allow_cancel):
        raise ExecutionLost("worker execution lease lost")


def release_context(db, task, assignment):
    """The runtime uses the dispatch id as owner of both JIT leases."""
    db.execute("UPDATE ctx_task_states SET lease_owner='',lease_until='' WHERE task_id=? AND lease_owner=?",
               (task, assignment))
    db.execute("UPDATE ctx_checkpoints SET lease_until='' WHERE task_id=? AND lease_owner=? AND assignment=?",
               (task, assignment, assignment))


@contextmanager
def publication():
    session = current()
    if session is None:
        yield
        return
    with session.store.tx() as db:
        require(db)
        yield


class Execution:
    """One claim, including slow post-claim binding, execution and result handoff."""
    def __init__(self, store, worker, timeout, pulse):
        self.store, self.worker = store, worker
        self.duration = int(timeout * 1000)
        self.task = self.assignment = None
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._pulse = pulse
        self._thread = None

    @contextmanager
    def bind(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    @contextmanager
    def lifetime(self):
        with self.bind():
            try:
                yield
            finally:
                self._stop.set()
                if self._thread is not None:
                    self._thread.join()

    def start(self, task, assignment):
        self.task, self.assignment = task, assignment
        thread = threading.Thread(target=self._run, name=f"lease-{assignment[:12]}", daemon=True)
        thread.start()
        self._thread = thread

    def _run(self):
        with self.bind():
            while not self._stop.wait(min(5.0, self.duration / 3000)):
                if not self._pulse(self):
                    self.lost.set()
                    return
