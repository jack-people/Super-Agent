"""Transport-independent SSE options, scope checks and public frame fields."""
import json
import queue
import time

from ..application.health import saturated
from ..application.timeline import check_stream
from ..domain.errors import UserError
from ..infrastructure.journal import label

HEARTBEAT_SECONDS = 10.0


def options(params):
    once = params.get("once", ["0"])
    limit = params.get("max_events", [])
    if (len(once) != 1 or once[0] not in ("1", "true", "yes", "0", "false", "no")
            or len(limit) > 1 or (limit and (not limit[0].isascii() or not limit[0].isdigit()
                                            or len(limit[0]) > 9))):
        raise UserError("invalid stream parameters")
    return once[0] in ("1", "true", "yes"), int(limit[0]) if limit else None


def _fields(row, names):
    return {k: row[k] for k in names.split() if k in row}


def cursor(headers, values=()):
    """EventSource reconnects with a header even if its initial URL had a cursor."""
    for candidates in (headers, values):
        if len(candidates) > 1:
            raise UserError("ambiguous stream cursor")
        if candidates:
            value = candidates[0]
            if (not 1 <= len(value) <= 19 or not value.isascii() or not value.isdigit()
                    or int(value) > 2**63 - 1):
                raise UserError("invalid stream cursor")
    supplied = headers or values
    return int(supplied[0]) if supplied else None


def frame(name, data, seq):
    # JSON numbers lose precision past 2**53 in browsers. Use the text ID for resume.
    body = json.dumps({**data, "cursor": str(seq)}, ensure_ascii=False)
    return f"event: {name}\ndata: {body}\nid: {seq}\n\n"


class Stream:
    """One connection's position. A notification wakes a read, never advances it."""

    def __init__(self, app, scope, position, *, once=False, maximum=None):
        self.app, self.scope = app, scope
        self.position = position
        self.once, self.maximum = once, maximum
        self.through = self.thread_id = None
        self.delivered = 0
        self.done = False
        self.ready = True
        self.bus = getattr(app, "event_bus", None)
        self.sub = None
        self.last_ping = time.monotonic()
        self.next_poll = self.last_ping
        config = getattr(app, "config", None) or app.engine.config
        self.interval = config.cross_process_event_poll_interval

    def subscribe(self):
        if self.bus and not self.done:
            self.sub = self.bus.subscribe(self.thread_id, maxsize=1)

    def close(self):
        if self.sub is not None:
            self.bus.unsubscribe(self.thread_id, self.sub)
            self.sub = None

    def due(self):
        if self.bus and self.bus.is_closed:
            self.done = True
        if self.done:
            return False
        if self.sub is not None:
            try:
                signal = self.sub.get_nowait()
            except queue.Empty:
                pass
            else:
                if signal is None:
                    self.done = True
                    return False
                if signal.get("type") == "snapshot.required":
                    self.position = None
                self.ready = True
        return self.ready or time.monotonic() >= min(self.next_poll, self.last_ping + HEARTBEAT_SECONDS)

    def read(self):
        """Authorize every frame. Never hold a DB connection while sending or waiting."""
        now = time.monotonic()
        if not self.ready and now < self.last_ping + HEARTBEAT_SECONDS:
            # Never queue an idle probe behind a fully occupied pool. This path
            # cannot emit a frame, and the next heartbeat still requires authorization.
            if (saturated(self.app.store.database_metrics())
                    or self.app.store.latest_realtime_event_seq(thread_id=self.thread_id) == self.position):
                self.next_poll = now + self.interval
                return None
        with self.app.store.tx(write=False) as db:
            thread_id = self.scope.authorize(db)
            if self.thread_id is not None and self.thread_id != thread_id:
                raise KeyError
            self.thread_id = thread_id
            head, rows = self.app.store.realtime_window(
                db, thread_id, self.position, through=self.through, limit=self.scope.page_size)
            if self.once and self.through is None:
                self.through = head
            if rows is None:
                reason = "initial" if self.position is None else "cursor_unavailable"
                snap = self.scope.snapshot()
                self.position = head
                self.last_ping = time.monotonic()
                self.ready = False
                self.next_poll = self.last_ping + self.interval
                self.done = self.once or self.maximum == 0
                return frame("snapshot", {**snap, "reason": reason}, head)
            if self.maximum == 0:
                self.done = True
                return None
            end = self.through if self.once else head
            for row in rows:
                self.position = row["seq"]
                data = self.scope.project(db, row)
                if data is None:
                    continue
                self.delivered += 1
                self.done = self.delivered == self.maximum or (self.once and self.position >= end)
                self.ready = self.position < end
                self.last_ping = time.monotonic()
                self.next_poll = self.last_ping + self.interval
                return frame(row["type"], data, self.position)
            self.ready = bool(rows) and self.position < end
            self.done = self.once and not self.ready
        now = time.monotonic()
        self.next_poll = now + self.interval
        if not self.done and now - self.last_ping >= HEARTBEAT_SECONDS:
            self.last_ping = now
            return ": keepalive\n\n"
        return None


class Dashboard:
    page_size = 1

    def __init__(self, app, thread_id, task_id=None):
        self.app, self.thread_id, self.task_id = app, thread_id, task_id

    def authorize(self, db):
        viewer = check_stream(self.app, self.thread_id, db=db)
        if self.task_id and viewer.task(db, self.task_id)["thread_id"] != self.thread_id:
            raise KeyError
        return self.thread_id

    def snapshot(self):
        data = self.app.thread_manager.get(self.thread_id)
        jobs = self.app.jobs.list_jobs(thread_id=self.thread_id)
        return {
            "thread": _fields(data["thread"], "id status created_at updated_at"),
            "events": [_fields(row, "seq kind received_at id source decision task_id instruction_status")
                       for row in data["events"]],
            "tickets": [_fields(row, "id thread_id status created_at updated_at execution_status attempt")
                        for row in data["tickets"]],
            "jobs": [{**_fields(row, "id status started_at finished_at exit_code generation cancel_requested recovery_required"),
                      "label": label(row.get("label")),
                      "output_lines": [label(line) for line in row.get("output_lines", [])[-12:]]}
                     for row in jobs],
        }

    def project(self, db, item):
        name = item["type"]
        if name not in ("thread.event", "worker.progress", "followup.injected", "task.status", "watchdog.action",
                        "job.started", "job.output", "job.completed", "job.failed", "job.cancelled", "job.timed_out",
                        "job.cancel_requested", "job.recovered", "job.needs_review", "job.interrupted"):
            return None
        payload = item["payload"]
        if payload.get("thread_id", self.thread_id) != self.thread_id:
            return None
        for field, table in (("task_id", "tickets"), ("job_id", "background_jobs")):
            if payload.get(field) and not db.execute(
                    f"SELECT 1 FROM {table} WHERE id=? AND thread_id=?",
                    (payload[field], self.thread_id)).fetchone():
                return None
        data = _fields(payload, "job_id task_id thread_id status decision kind count seqs assignment_id "
                       "output_bytes force_progress cancel_requested exit_code started_at mode generation")
        if name.startswith("job."):
            for key in ("line", "label"):
                if key in payload:
                    data[key] = label(payload[key])
        return {**_fields(item, "seq type thread_id at"), "payload": data}


def dashboard_stream(app, thread_id, params, headers, task_id=None):
    once, maximum = options(params)
    return Stream(app, Dashboard(app, thread_id, task_id), cursor(headers, params.get("cursor", ())),
                  once=once, maximum=maximum)
