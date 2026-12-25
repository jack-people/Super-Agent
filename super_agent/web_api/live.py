"""Transport-independent SSE options, scope checks and public frame fields."""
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


def _checked_thread(app, thread_id):
    # Authorize and materialize the thread on one snapshot. Release before streaming.
    with app.store.tx(write=False) as db:
        viewer = check_stream(app, thread_id, db=db)
        data = app.thread_manager.get(thread_id)
    if any(row["actor"] != viewer.actor or row["source"] != viewer.channel
           or row["repository"] != viewer.repository for row in data["events"]):
        raise KeyError
    return data


def snapshot(app, thread_id):
    data = _checked_thread(app, thread_id)
    # Notification transport must not double as an export of messages or model output.
    jobs = app.jobs.list_jobs(thread_id=thread_id)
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


def event(app, thread_id, item):
    if item.get("thread_id") != thread_id:
        raise KeyError
    name = item.get("type")
    if name not in ("thread.event", "worker.progress", "followup.injected", "task.status", "watchdog.action",
                    "job.started", "job.output", "job.completed", "job.failed", "job.cancelled", "job.timed_out",
                    "job.cancel_requested", "job.recovered", "job.needs_review", "job.interrupted"):
        return None
    if name == "thread.event":
        _checked_thread(app, thread_id)
    else:
        check_stream(app, thread_id)
    payload = item.get("payload") or {}
    data = _fields(payload, "job_id task_id thread_id status decision kind count seqs assignment_id "
                   "output_bytes force_progress cancel_requested exit_code started_at mode generation")
    if name.startswith("job."):
        for key in ("line", "label"):
            if key in payload:
                data[key] = label(payload[key])
    return {**_fields(item, "seq type thread_id at"), "payload": data}
