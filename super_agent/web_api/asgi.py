"""Internal ASGI boundary. Reject unauthorized and oversized requests before parsing."""
from ..infrastructure.traffic import Overloaded, Request as Capacity
import asyncio
import logging
import threading
import time
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from ..application.inbox import ReceiptConflict, ReceiptUnavailable
from ..domain.errors import DatabaseUnavailable, ProjectConflict, SettingsConflict, UserError
from ..domain.events import validate_event
from . import compat, dashboard, work, stream, timeline
from .access import Access, PREVIEW_HEADERS, SECURITY_HEADERS, body_length, boundary_error, direct_peer
from .schema import Error

logger = logging.getLogger(__name__)


def error(status, message):
    return JSONResponse({"error": message}, status_code=status)


async def read_body(request, size):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > size:
            raise UserError("request body exceeds Content-Length")
        body.extend(chunk)
    if len(body) != size:
        raise UserError("incomplete request body")
    return bytes(body)


class Boundary:
    def __init__(self, app, port, access):
        self.app, self.port, self.access = app, port, access

    def authorize(self, request):
        path, headers = request.scope["path"], request.headers
        refusal = boundary_error(headers, self.port)
        if refusal:
            return error(403, refusal)
        if any(len(headers.getlist(key)) > 1 for key in (
                "host", "origin", "sec-fetch-site", "content-length", "content-type",
                "x-super-agent-token", "cookie", "x-hub-signature-256", "x-github-delivery", "x-github-event")):
            return error(400, "ambiguous request headers")
        if b"%2f" in request.scope.get("raw_path", b"").lower():
            return error(404, "not found")
        peer = direct_peer(headers, request.client.host if request.client else "")
        request.state.loopback = self.access.loopback(peer)
        credentials = self.access.authenticated(headers)
        request.state.credentials = credentials
        request.state.authorized = credentials or self.access.local_dashboard(path, peer)
        if path in ("/api/metrics", "/api/metrics/history", "/api/alerts") and not credentials:
            return error(401, "authentication required")
        if path == "/openapi.json" and not (request.state.loopback and credentials):
            return error(401, "authentication required")
        if request.method == "POST":
            if path == "/api/github/webhook":
                if not self.access.webhook_secret:
                    return error(404, "GitHub webhook disabled")
            elif path != "/api/auth/session" and not request.state.authorized:
                return error(401, "valid session or X-Super-Agent-Token required")
        elif (path in ("/api/settings/models", "/api/settings/agent-flows", "/api/settings/skills",
                       "/api/settings/extensions", "/api/settings/hooks/history",
                       "/api/settings/advanced", "/api/fs/dirs",
                       "/api/route-traces", "/api/logs", "/api/receipts", "/api/dependencies")
              or path.startswith(("/api/receipts/", "/api/timeline/")) or path == "/api/timeline"
              or path.endswith("/stream")) and not request.state.authorized:
            return error(401, "authentication required")
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        capacity = Capacity(self.access.app.traffic, scope["method"], scope["path"], "internal")
        try:
            await self.dispatch(scope, receive, send, capacity)
        finally:
            capacity.close()

    async def dispatch(self, scope, receive, send, capacity):

        start = time.monotonic()
        started = False

        async def secured_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                capacity.status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
                if scope["path"] == "/preview-frame" and message["status"] == 200:
                    headers.update(PREVIEW_HEADERS)
                if logger.isEnabledFor(logging.INFO):
                    # No raw paths, query strings, bodies, cookies or exception text.
                    logger.info("request_id=%s access=%s route=%s status=%s elapsed_ms=%.1f",
                                uuid4().hex, "authorized" if getattr(request.state, "authorized", False) else "public",
                                getattr(scope.get("route"), "path", "-"), message["status"],
                                (time.monotonic() - start) * 1000)
                if headers.get("content-type") == "application/json":
                    headers["content-type"] = "application/json; charset=utf-8"
            await send(message)

        request = Request(scope, receive)
        try:
            denial = self.authorize(request)
            if denial:
                return await denial(scope, receive, secured_send)
            capacity.admit(request.client.host if request.client else "unknown")
            if request.method == "POST":
                size = body_length(request.headers, scope["path"])
                raw = await asyncio.wait_for(read_body(request, size), timeout=5)
                if scope["path"] == "/api/github/webhook" and not self.access.signed(request.headers, raw):
                    return await error(401, "invalid GitHub signature")(scope, receive, secured_send)

                # FastAPI consumes the exact bounded bytes, including signed whitespace.
                pending = True

                async def replay():
                    nonlocal pending
                    if pending:
                        pending = False
                        return {"type": "http.request", "body": raw}
                    return await receive()

                await self.app(scope, replay, secured_send)
            else:
                await self.app(scope, receive, secured_send)
            return
        except ClientDisconnect:
            return
        except asyncio.TimeoutError:
            response = error(400, "incomplete request body")
        except (ReceiptConflict, ProjectConflict, SettingsConflict) as exc:
            response = error(409, self.access.error_message(exc))
        except ReceiptUnavailable:
            response = error(404, "receipt not found")
        except Overloaded as exc:
            response = error(exc.status, "capacity unavailable")
            response.headers["Retry-After"] = str(exc.retry_after)
        except DatabaseUnavailable:
            response = error(503, "database temporarily unavailable")
            response.headers["Retry-After"] = "1"
        except UserError as exc:
            response = error(400, self.access.error_message(exc))
        except KeyError:
            response = error(404, "task not found")
        except (TypeError, AttributeError):
            response = (error(400, "malformed event payload") if request.method == "POST"
                        else error(500, "internal server error"))
        except Exception:
            response = error(500, "internal server error")
        if not started:
            await response(scope, receive, secured_send)


async def validation_error(request, exc):
    if request.method != "POST":
        return error(400, "invalid query parameters")
    if any(item["type"] == "json_invalid" for item in exc.errors()) or body_length(request.headers, request.url.path) == 0:
        return error(400, "invalid JSON body")
    if not isinstance(exc.body, dict):
        return error(400, "JSON body must be an object")
    if request.scope["path"] == "/api/feishu/events" and not request.app.state.runtime.engine.config.feishu_enabled:
        return error(404, "Feishu input disabled")
    if request.scope["path"].startswith("/api/settings/"):
        return error(400, "设置字段、类型或取值范围无效。")
    if request.scope["path"].endswith("/delivery"):
        return error(400, "交付操作、快照标识或参数类型无效。")
    if request.scope["path"] == "/api/auth/session":
        return error(401, "invalid token")
    if request.scope["path"] == "/api/events":
        if exc.body.get("source") != "manual":
            return error(400, "manual endpoint only accepts source=manual; GitHub requires signed webhook")
        validate_event(exc.body)  # Raise the same field-specific errors as the rollback adapter.
    return error(400, "malformed event payload")


async def http_error(request, exc):
    if exc.status_code in (404, 405):
        return error(404, "not found")
    return error(400, "invalid JSON body")


def create_app(runtime, host, port, token, webhook_secret=""):
    api = FastAPI(title="Super-Agent internal", docs_url=None, redoc_url=None,
                  openapi_url=None, redirect_slashes=False,
                  responses={code: {"model": Error} for code in (400, 401, 403, 404, 409, 429, 500, 503, "default")})
    access = Access(runtime, host, token, webhook_secret)
    api.state.runtime = runtime
    api.state.access = access
    api.state.closing = threading.Event()
    api.add_middleware(Boundary, port=port, access=access)
    api.add_exception_handler(RequestValidationError, validation_error)
    api.add_exception_handler(HTTPException, http_error)
    for router in (dashboard.router, work.router, compat.router, stream.router, timeline.router):
        api.include_router(router)

    @api.get("/health/live")
    async def live():
        return {"live": True}

    @api.get("/health/ready")
    async def ready():
        if runtime.monitor.ready():
            return {"ready": True}
        return JSONResponse({"ready": False}, status_code=503, headers={"Retry-After": "1"})

    @api.get("/api/alerts")
    async def alerts():
        return runtime.monitor.alerts()

    @api.get("/openapi.json", include_in_schema=False)
    def schema():
        return api.openapi()

    return api
