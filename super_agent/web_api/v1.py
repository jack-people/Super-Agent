"""Independent loopback API. This listener has no dashboard routes or cookie authentication."""
from ..infrastructure.traffic import PROBES, Overloaded, Request as Capacity
import asyncio
import json
import logging
import re
import threading
import time
import uuid
from typing import Literal, get_args

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from ..application import service_api as service
from ..application.inbox import ReceiptUnavailable
from ..domain.errors import UserError
from ..infrastructure import service_accounts as accounts
from .access import MAX_BODY, SECURITY_HEADERS, boundary_error, direct_peer
from .asgi import read_body
from .host import WebServer
from . import live, stream

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False, scheme_name="ServiceToken")
LIMIT = 16
ERRORS = {
    401: ("unauthenticated", "A valid service credential is required."),
    403: ("forbidden", "Operation not permitted."),
    404: ("not_found", "Resource not found."),
    409: ("conflict", "Idempotency key already used for a different request."),
    413: ("too_large", "Request exceeds the size limit."),
    422: ("invalid_request", "Invalid request fields, headers or encoding."),
    429: ("busy", "Request capacity exceeded."),
    503: ("unavailable", "Service temporarily unavailable."),
}


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Error(Contract):
    code: str
    message: str
    request_id: str
    retryable: bool


class Proposal(Contract):
    project_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    instruction: str = Field(min_length=1, max_length=12000)

    @field_validator("instruction")
    @classmethod
    def validate_instruction(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("invalid instruction")
        value.encode("utf-8")
        return value


class Admission(Contract):
    receipt_id: str
    status: Literal["queued", "processing", "completed", "failed", "needs_review"]
    location: str


class Receipt(Contract):
    receipt_id: str
    status: Literal["queued", "processing", "completed", "failed", "needs_review"]
    decision: Literal["received", "accepted", "inspect", "answered", "clarify", "pending_approval",
                      "manual_intervention", "rejected", "failed"]
    task_id: str | None = None
    answer: str | None = None
    question: str | None = None
    next_action: Literal["manual_intervention"] | None = None


class Summary(Contract):
    changed_files: int | None
    simulation: bool


TaskStatus = Literal["queued", "running", "pausing", "paused", "ready_for_review", "accepted",
                     "blocked", "failed", "cancelled", "inspection_completed"]


class Task(Contract):
    task_id: str
    status: TaskStatus
    created_at: str
    updated_at: str
    summary: Summary | None = None


class TaskProgress:
    """No dashboard fields, job output, assignment or thread IDs on the service listener."""

    page_size = 16

    def __init__(self, runtime, digest, task_id):
        self.runtime, self.digest, self.task_id = runtime, digest, task_id

    def authorize(self, db):
        thread, row = service.authorized_task(self.runtime, db, self.digest, self.task_id)
        self.current = Task(task_id=self.task_id, status=row["status"],
                            created_at=row["created_at"], updated_at=row["updated_at"])
        return thread

    def snapshot(self):
        return self.current.model_dump(exclude_none=True)

    def project(self, db, item):
        data = item["payload"]
        if data.get("task_id") != self.task_id:
            return None
        if item["type"] == "task.status" and data.get("status") in get_args(TaskStatus):
            return {"task_id": self.task_id, "status": data["status"]}
        if item["type"] == "worker.progress":
            return {"task_id": self.task_id}
        return None


def error(request, status, retry_after=1):
    code, message = ERRORS[status]
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    if status in (429, 503):
        headers["Retry-After"] = str(retry_after)
    return JSONResponse({"code": code, "message": message, "request_id": request.state.request_id,
                         "retryable": status in (429, 503)}, status_code=status, headers=headers)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


async def _read(request):
    headers = request.headers
    size = headers.get("content-length", "")
    if ("transfer-encoding" in headers or "content-encoding" in headers
            or headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
            or not re.fullmatch("[0-9]+", size)):
        raise service.Failure(422)
    if len(size) > 10 or int(size) > MAX_BODY:
        raise service.Failure(413)
    try:
        raw = await asyncio.wait_for(read_body(request, int(size)), 5)
        json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError, asyncio.TimeoutError):
        raise service.Failure(422) from None
    return raw


class Boundary:
    def __init__(self, app, runtime, port):
        self.app, self.runtime, self.port = app, runtime, port
        self.slots = asyncio.Semaphore(LIMIT)
        self.read_slots = asyncio.Semaphore(LIMIT)
        self.stream_slots = asyncio.Semaphore(runtime.config.http_max_streams if hasattr(runtime, "config")
                                              else runtime.engine.config.http_max_streams)
        self.probe = None

    async def readiness(self):
        # Share only work in flight. A completed probe must never mask a drain or outage.
        if self.probe is None or self.probe.done():
            self.probe = asyncio.create_task(run_in_threadpool(self.runtime.readiness))
        try:
            return await asyncio.wait_for(asyncio.shield(self.probe), timeout=1.5)
        except asyncio.TimeoutError:
            raise service.Failure(503) from None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        capacity = Capacity(self.runtime.traffic, scope["method"], scope["path"], "v1")
        try:
            await self.dispatch(scope, receive, send, capacity)
        finally:
            capacity.close()

    async def dispatch(self, scope, receive, send, capacity):
        request = Request(scope, receive)
        request.state.request_id = uuid.uuid4().hex
        start = time.monotonic()
        started = False
        subject = "-"

        async def secured(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                capacity.status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
                headers["X-Request-ID"] = request.state.request_id
                logger.info("request_id=%s subject=%s route=%s status=%s elapsed_ms=%.1f",
                            request.state.request_id, subject, getattr(scope.get("route"), "path", "-"),
                            message["status"], (time.monotonic() - start) * 1000)
            await send(message)

        try:
            headers = request.headers
            if (direct_peer(headers, request.client.host if request.client else "") != "127.0.0.1"
                    or boundary_error(headers, self.port) or "origin" in headers):
                raise service.Failure(403)
            if (getattr(self.runtime, "readiness", None) and request.method == "GET"
                    and request.url.path in PROBES
                    and not scope.get("query_string") and b"%" not in scope.get("raw_path", b"")
                    and len(headers.getlist("content-length")) <= 1
                    and headers.get("content-length", "0") == "0"
                    and "transfer-encoding" not in headers):
                result = {"live": True}
                if request.url.path == "/health/read":
                    result = {"ready": (await self.readiness())["readable"]}
                elif request.url.path == "/health/ready":
                    state = await self.readiness()
                    result = {"ready": state["ready"], "coordinator": state["coordinator"],
                              "backlog": bool(state["pending"])}
                response = (JSONResponse(result) if result.get("ready", True)
                            else JSONResponse(result, 503, headers={"Retry-After": "1"}))
                return await response(scope, receive, secured)
            if len(headers.getlist("authorization")) != 1:
                raise service.Failure(401)
            if (scope.get("query_string") or b"%" in scope.get("raw_path", b"")
                    or any(len(headers.getlist(h)) > 1 for h in (
                        "content-length", "content-type", "idempotency-key", "host"))):
                raise service.Failure(422)
            slots = self.slots if request.method == "POST" else self.read_slots
            if capacity.operation == "sse":
                slots = self.stream_slots
            if slots.locked():
                self.runtime.traffic.count("concurrency_rejections")
                self.runtime.traffic.count("concurrency_rejections_listener")
                raise service.Failure(429)
            async with slots:
                auth = await bearer(request)
                if not auth or not accounts.TOKEN.fullmatch(auth.credentials):
                    raise service.Failure(401)
                request.state.digest = accounts.fingerprint(auth.credentials)
                subject = await run_in_threadpool(service.authenticate, self.runtime, request.state.digest)
                capacity.admit(subject)
                if request.method == "POST":
                    raw = await _read(request)
                    pending = True

                    async def replay():
                        nonlocal pending
                        if pending:
                            pending = False
                            return {"type": "http.request", "body": raw}
                        return await receive()

                    await self.app(scope, replay, secured)
                else:
                    if "transfer-encoding" in headers or headers.get("content-length", "0") != "0":
                        raise service.Failure(422)
                    await self.app(scope, receive, secured)
            return
        except ClientDisconnect:
            return
        except Overloaded as exc:
            if not started:
                await error(request, exc.status, exc.retry_after)(scope, receive, secured)
            return
        except service.Failure as exc:
            status = exc.status
        except ReceiptUnavailable:
            status = 404
        except Exception:
            # Never send a driver exception, validation input or traceback to the caller.
            status = 503
        if not started:
            await error(request, status)(scope, receive, secured)


def create_v1_app(runtime, host, port, _token="", _secret=""):
    if host != "127.0.0.1":
        raise UserError("API v1 is loopback only")
    api = FastAPI(title="Super-Agent API", version="1.0.0", openapi_url=None, docs_url=None, redoc_url=None,
                  redirect_slashes=False, dependencies=[Depends(bearer)],
                  responses={n: {"model": Error, "description": msg} for n, (_, msg) in ERRORS.items()})
    api.state.closing = threading.Event()
    api.add_middleware(Boundary, runtime=runtime, port=port)

    @api.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(request, 422)

    @api.exception_handler(HTTPException)
    async def missing(request, exc):
        return error(request, 404 if exc.status_code in (404, 405) else 422)

    @api.get("/api/v1/openapi.json", include_in_schema=False)
    def schema():
        return api.openapi()

    @api.post("/api/v1/tasks", response_model=Admission, status_code=202, responses={200: {"model": Admission}})
    def submit(request: Request, response: Response, proposal: Proposal,
               key: str = Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")):
        response.status_code, value = service.submit(
            runtime, request.state.digest, key, proposal.project_id, proposal.instruction)
        response.headers["Location"] = value["location"]
        return value

    @api.get("/api/v1/receipts/{receipt_id}", response_model=Receipt, response_model_exclude_none=True)
    def receipt(request: Request, receipt_id: str):
        if not re.fullmatch("[a-f0-9]{32}", receipt_id):
            raise service.Failure(404)
        return service.receipt(runtime, request.state.digest, receipt_id)

    @api.get("/api/v1/tasks/{task_id}", response_model=Task, response_model_exclude_none=True)
    def task(request: Request, task_id: str):
        if not re.fullmatch("[a-f0-9]{32}", task_id):
            raise service.Failure(404)
        return service.task(runtime, request.state.digest, task_id)

    @api.get("/api/v1/tasks/{task_id}/stream", response_class=stream.StreamingResponse, responses=stream.STREAM)
    def task_stream(request: Request, task_id: str):
        if not re.fullmatch("[a-f0-9]{32}", task_id):
            raise service.Failure(404)
        try:
            position = live.cursor(request.headers.getlist("last-event-id"))
        except UserError:
            raise service.Failure(422) from None
        scope = TaskProgress(runtime, request.state.digest, task_id)
        return stream.response(request, live.Stream(runtime, scope, position))

    return api


def make_v1_server(runtime, port):
    return WebServer(runtime, "127.0.0.1", port, "", "", factory=create_v1_app)
