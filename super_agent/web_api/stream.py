"""SSE snapshots and EventBus notifications without a worker thread per subscriber."""
import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..application.timeline import check_task
from ..application.service_api import Failure
from ..domain.errors import DatabaseUnavailable
from . import live

router = APIRouter(prefix="/api", tags=["streams"])
STREAM = {200: {"content": {"text/event-stream": {}}}}


def response(request, stream):
    first = stream.read()  # Reject inaccessible streams before committing HTTP 200.

    async def events():
        stream.subscribe()
        try:
            if first:
                yield first
            while not stream.done and not request.app.state.closing.is_set():
                if stream.due():
                    chunk = await run_in_threadpool(stream.read)
                    if chunk:
                        yield chunk
                elif not stream.done:
                    await asyncio.sleep(0.05)
        except (KeyError, DatabaseUnavailable, Failure):
            return  # No more frames when the viewer cannot be verified.
        finally:
            stream.close()

    return StreamingResponse(events(), media_type="text/event-stream; charset=utf-8",
                             headers={"X-Accel-Buffering": "no", "Connection": "close"})


def subscribe(request, thread_id, task_id=None):
    params = {key: request.query_params.getlist(key) for key in request.query_params}
    return response(request, live.dashboard_stream(request.app.state.runtime, thread_id, params,
                                                    request.headers.getlist("last-event-id"), task_id))


@router.get("/threads/{thread_id}/stream", response_class=StreamingResponse, responses=STREAM)
def thread_stream(request: Request, thread_id: str):
    return subscribe(request, thread_id)


@router.get("/tasks/{task_id}/stream", response_class=StreamingResponse, responses=STREAM)
def task_stream(request: Request, task_id: str):
    return subscribe(request, check_task(request.app.state.runtime, task_id), task_id)
