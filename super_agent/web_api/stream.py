"""SSE snapshots and EventBus notifications without a worker thread per subscriber."""
import asyncio
import json
import queue
import time

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..application.timeline import check_stream, check_task
from ..domain.errors import DatabaseUnavailable
from . import live

router = APIRouter(prefix="/api", tags=["streams"])
STREAM = {200: {"content": {"text/event-stream": {}}}}


def frame(name, data):
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def subscribe(request, thread_id):
    state = request.app.state
    app = state.runtime
    once, maximum = live.options({key: request.query_params.getlist(key) for key in request.query_params})
    first = frame("snapshot", live.snapshot(app, thread_id))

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
                    if time.monotonic() - last_ping >= live.HEARTBEAT_SECONDS:
                        await run_in_threadpool(check_stream, app, thread_id)
                        yield ": keepalive\n\n"
                        last_ping = time.monotonic()
                    await asyncio.sleep(0.1)
                    continue
                if item is None:
                    break
                item = await run_in_threadpool(live.event, app, thread_id, item)
                if not item:
                    continue
                yield frame(item["type"], item)
                last_ping = time.monotonic()
                delivered += 1
        except (KeyError, DatabaseUnavailable):
            return  # Do not continue streaming if authorization cannot be rechecked.
        finally:
            bus.unsubscribe(thread_id, sub)

    return StreamingResponse(events(), media_type="text/event-stream; charset=utf-8",
                             headers={"X-Accel-Buffering": "no", "Connection": "close"})


@router.get("/threads/{thread_id}/stream", response_class=StreamingResponse, responses=STREAM)
def thread_stream(request: Request, thread_id: str):
    return subscribe(request, thread_id)


@router.get("/tasks/{task_id}/stream", response_class=StreamingResponse, responses=STREAM)
def task_stream(request: Request, task_id: str):
    return subscribe(request, check_task(request.app.state.runtime, task_id))
