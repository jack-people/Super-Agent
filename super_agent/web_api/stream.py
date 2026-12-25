"""SSE snapshots and EventBus notifications without a worker thread per subscriber."""
import asyncio
import json
import queue
import time

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from .schema import query

router = APIRouter(prefix="/api", tags=["streams"])
STREAM = {200: {"content": {"text/event-stream": {}}}}


def frame(name, data):
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def subscribe(request, thread_id):
    state = request.app.state
    app = state.runtime
    snapshot = app.thread_manager.get(thread_id)
    snapshot["jobs"] = app.jobs.list_jobs(thread_id=thread_id)
    first = frame("snapshot", snapshot)
    params = query(request)
    once = params.get("once", ["0"])[0] in ("1", "true", "yes")
    raw = params.get("max_events", [""])[0]
    maximum = int(raw) if raw.isdecimal() else None

    async def events():
        bus = app.event_bus
        sub = bus.subscribe(thread_id)
        try:
            yield first
            delivered = 0
            last_ping = time.monotonic()
            while not once and not bus.is_closed and not state.closing.is_set():
                if maximum is not None and delivered >= maximum:
                    break
                try:
                    item = sub.get_nowait()
                except queue.Empty:
                    if time.monotonic() - last_ping >= 10:
                        yield ": keepalive\n\n"
                        last_ping = time.monotonic()
                    await asyncio.sleep(0.1)
                    continue
                if item is None:
                    break
                yield frame(item.get("type", "message"), item)
                last_ping = time.monotonic()
                delivered += 1
        finally:
            bus.unsubscribe(thread_id, sub)

    return StreamingResponse(events(), media_type="text/event-stream; charset=utf-8",
                             headers={"X-Accel-Buffering": "no", "Connection": "close"})


@router.get("/threads/{thread_id}/stream", response_class=StreamingResponse, responses=STREAM)
def thread_stream(request: Request, thread_id: str):
    return subscribe(request, thread_id)


@router.get("/tasks/{task_id}/stream", response_class=StreamingResponse, responses=STREAM)
def task_stream(request: Request, task_id: str):
    thread = request.app.state.runtime.store.task(task_id).get("thread")
    if not thread:
        raise KeyError(task_id)
    return subscribe(request, thread["id"])
