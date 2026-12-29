"""Durable intake, receipt lookup, task and thread operations."""
from fastapi import APIRouter, Request, Response

from ..application.inbox import ReceiptUnavailable
from . import operations, queries
from .schema import Decision, DeliveryRequest, DeliveryResult, ManualEvent, Receipt, query

router = APIRouter(prefix="/api", tags=["work"])


@router.get("/events")
def events(request: Request) -> dict[str, list[dict]]:
    return {"events": request.app.state.runtime.store.events()}


@router.post("/events", response_model=Receipt | Decision, responses={202: {"model": Receipt}})
def submit(request: Request, response: Response, data: ManualEvent):
    response.status_code, value = operations.submit(
        request.app.state.runtime, data.model_dump(exclude_unset=True), request.headers)
    return value


def lookup(request, receipt_id=None):
    receipt = queries.receipt(request.app.state.runtime, query(request), receipt_id)
    if receipt is None:
        raise ReceiptUnavailable()
    return receipt


@router.get("/receipts", response_model=Receipt)
def find_receipt(request: Request):
    return lookup(request)


@router.get("/receipts/{receipt_id}", response_model=Receipt)
def get_receipt(request: Request, receipt_id: str):
    return lookup(request, receipt_id)


@router.get("/tasks")
def tasks(request: Request) -> dict[str, list[dict]]:
    app = request.app.state.runtime
    return {"tasks": app.with_token_usage(app.store.tasks())}


@router.get("/tasks/{task_id}")
def task(request: Request, task_id: str) -> dict:
    return queries.task_detail(request.app.state.runtime, task_id)


@router.post("/tasks/{task_id}/cancel")
def cancel(request: Request, task_id: str, data: dict) -> dict:
    return request.app.state.runtime.engine.cancel(task_id)


@router.post("/tasks/{task_id}/pause")
def pause(request: Request, task_id: str, data: dict) -> dict:
    return request.app.state.runtime.engine.control(task_id, "pause")


@router.post("/tasks/{task_id}/resume")
def resume(request: Request, task_id: str, data: dict) -> dict:
    return request.app.state.runtime.engine.control(task_id, "resume", confirmation=data.get("confirmation"),
                                                    feedback=data.get("feedback"))


@router.post("/tasks/{task_id}/retry")
def retry(request: Request, task_id: str, data: dict) -> dict:
    return request.app.state.runtime.engine.retry(task_id)


@router.post("/tasks/{task_id}/delivery", response_model=DeliveryResult, response_model_exclude_unset=True,
             responses={200: {"content": {"application/zip": {}}}})
def delivery(request: Request, task_id: str, data: DeliveryRequest):
    value = operations.delivery(request.app.state.runtime, task_id, data.model_dump(exclude_unset=True))
    if isinstance(value, bytes):
        return Response(value, media_type="application/zip",
                        headers={"Content-Disposition": "attachment; filename=delivery.zip"})
    return value


@router.get("/threads")
def threads(request: Request) -> dict[str, list[dict]]:
    return {"threads": request.app.state.runtime.thread_manager.list()}


@router.get("/threads/{thread_id}")
def thread(request: Request, thread_id: str) -> dict:
    return request.app.state.runtime.thread_manager.get(thread_id)


@router.get("/threads/{thread_id}/jobs")
def jobs(request: Request, thread_id: str) -> dict[str, list[dict]]:
    app = request.app.state.runtime
    app.thread_manager.get(thread_id)
    return {"jobs": app.jobs.list_jobs(thread_id=thread_id)}


@router.post("/threads/{thread_id}/jobs", status_code=202)
def start_job(request: Request, thread_id: str, data: dict) -> dict:
    return operations.start_job(request.app.state.runtime, thread_id, data)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(request: Request, job_id: str, data: dict) -> dict:
    return request.app.state.runtime.jobs.cancel_job(job_id)


@router.get("/assignments")
def assignments(request: Request) -> dict[str, list[dict]]:
    return {"assignments": request.app.state.runtime.store.assignments()}


@router.get("/assignments/{assignment_id}/events")
def poll_assignment(request: Request, assignment_id: str) -> dict[str, list[dict]]:
    return {"events": request.app.state.runtime.thread_manager.poll_assignment(assignment_id)}
