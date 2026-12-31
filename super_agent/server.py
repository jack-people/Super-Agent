"""HTTP API with optional direct loopback dashboard access and signed GitHub intake."""
from __future__ import annotations

from .infrastructure.traffic import Overloaded, Request as Capacity
from importlib.util import find_spec
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .web_api import live, operations, queries
from .application.timeline import check_task
from .web_api.access import Access, PREVIEW_HEADERS, SECURITY_HEADERS, body_length, boundary_error, direct_peer
from .application.inbox import ReceiptConflict, ReceiptUnavailable
from .application.projects import browse_local_directories
from .core import Application, UserError
from .domain.errors import DatabaseUnavailable, ProjectConflict, SettingsConflict


_PICKER_LOCK = threading.Lock()


def pick_local_folder() -> dict:
    # Tk must own its main thread. Isolate the native dialog from HTTP workers.
    script = """
import json
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
try:
    print(json.dumps(filedialog.askdirectory(parent=root, title="选择文件夹", mustexist=True) or ""))
finally:
    root.destroy()
"""
    if not _PICKER_LOCK.acquire(blocking=False):
        raise UserError("已有文件夹选择窗口打开")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", script], capture_output=True, timeout=300,
            check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        path = json.loads(result.stdout)
        return {"path": str(Path(path)) if path else ""}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"unavailable": True}
    finally:
        _PICKER_LOCK.release()


WEB_FILE = Path(__file__).resolve().parent / "web" / "index.html"
if not WEB_FILE.is_file():
    WEB_FILE = Path(__file__).resolve().parent.parent / "web" / "index.html"


def web_backend(selection):
    if selection == "auto":
        # Source checkouts without Web dependencies can still use the rollback server.
        return "fastapi" if all(find_spec(name) for name in ("fastapi", "uvicorn", "pydantic")) else "legacy"
    if selection not in ("fastapi", "legacy"):
        raise UserError("web backend must be auto, fastapi or legacy")
    return selection


def make_server(app: Application, port: int, token: str, webhook_secret: str = "", *,
                host: str = "127.0.0.1", backend: str = "auto"):
    if host not in ("127.0.0.1", "0.0.0.0"):
        raise UserError("host must be 127.0.0.1 or 0.0.0.0")
    if web_backend(backend) == "fastapi":
        from .web_api.host import WebServer
        return WebServer(app, host, port, token, webhook_secret)
    return make_legacy_server(app, port, token, webhook_secret, host=host)


def make_legacy_server(app, port, token, webhook_secret="", *, host="127.0.0.1"):
    access = Access(app, host, token, webhook_secret)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            # Do not echo user-controlled URLs or credentials to logs.
            pass

        def send(self, status, value, content_type="application/json; charset=utf-8", extra_headers=None, *, preview=False):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8") if isinstance(value, dict) else value
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            headers = SECURITY_HEADERS | PREVIEW_HEADERS if preview else SECURITY_HEADERS
            for name, value in headers.items():
                self.send_header(name, value)
            for name, header_value in (extra_headers or ()):
                self.send_header(name, header_value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def is_authenticated(self):
            return access.authenticated(self.headers)

        def local_dashboard(self, path):
            return access.local_dashboard(path, direct_peer(self.headers, self.client_address[0]))

        def boundary(self):
            error = boundary_error(self.headers, self.server.server_port)
            if error:
                self.send(403, {"error": error})
            return error is None

        def serve_sse(self, thread_id: str, query: dict, task_id=None):
            stream = live.dashboard_stream(app, thread_id, query, self.headers.get_all("Last-Event-ID", []), task_id)
            first = stream.read()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()

            stream.subscribe()
            try:
                if first:
                    self.wfile.write(first.encode("utf-8"))
                    self.wfile.flush()
                while not stream.done:
                    if stream.due():
                        chunk = stream.read()
                        if chunk:
                            self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                    elif not stream.done:
                        time.sleep(0.05)
            except (KeyError, OSError, DatabaseUnavailable):
                pass
            finally:
                stream.close()

        def send_response(self, code, message=None):
            if hasattr(self, "capacity"):
                self.capacity.status = code
            super().send_response(code, message)

        def do_GET(self):
            self.dispatch(self.get_request)

        def do_POST(self):
            self.dispatch(self.post_request)

        def dispatch(self, action):
            path = urlsplit(self.path).path
            self.capacity = Capacity(app.traffic, self.command, path, "internal")
            try:
                if not self.boundary():
                    return
                if path in ("/api/metrics", "/api/metrics/history", "/api/alerts") and not self.is_authenticated():
                    return self.send(401, {"error": "authentication required"})
                action(path)
            except Overloaded as exc:
                self.send(exc.status, {"error": "capacity unavailable"},
                          extra_headers=[("Retry-After", str(exc.retry_after))])
            finally:
                self.capacity.close()

        def get_request(self, path):
            timeline_path = path == "/api/timeline" or path.startswith("/api/timeline/")
            if ((timeline_path or path.endswith("/stream") or path in ("/api/dependencies", "/api/settings/advanced", "/api/logs"))
                    and not self.local_dashboard(path) and not self.is_authenticated()):
                self.send(401, {"error": "authentication required"})
                return
            self.capacity.admit(self.client_address[0])
            if path == "/health/live":
                return self.send(200, {"live": True})
            if path == "/health/ready":
                ready = app.monitor.ready()
                return self.send(200 if ready else 503, {"ready": ready},
                                 extra_headers=[] if ready else [("Retry-After", "1")])
            if path == "/api/alerts":
                return self.send(200, app.monitor.alerts())
            try:
                if path == "/":
                    query = parse_qs(urlsplit(self.path).query)
                    if "token" in query:
                        provided = query["token"][0]
                        extra = [("Location", "/")]
                        if access.valid_token(provided):
                            extra.append(("Set-Cookie", access.session_cookie_header(clear=False)))
                        self.send(302, b"", "text/plain; charset=utf-8", extra_headers=extra)
                        return
                    self.send(200, WEB_FILE.read_bytes(), "text/html; charset=utf-8")
                elif path == "/preview-frame":
                    self.send(200, WEB_FILE.with_name("preview.html").read_bytes(), "text/html; charset=utf-8",
                              preview=True)
                elif path == "/api/logs":
                    from .application.log_center import read
                    params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    self.send(200, read(app, params, sign=access.cursor_tag))
                elif timeline_path:
                    from .application import timeline
                    parts = path.split("/")
                    operation, identity, headers = "list", None, []
                    if path == "/api/timeline/export":
                        operation = "export"
                        headers.append(("Content-Disposition", "attachment; filename=timeline.json"))
                    elif len(parts) == 5 and parts[4] == "body" and parts[3]:
                        operation, identity = "body", parts[3]
                    elif path != "/api/timeline":
                        return self.send(404, {"error": "timeline not found"})
                    params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    try:
                        data = timeline.read(app, params, sign=access.cursor_tag, authenticated=self.is_authenticated(),
                                             local_dashboard=self.local_dashboard(path), operation=operation,
                                             identity=identity)
                    except timeline.Denied as exc:
                        return self.send(403, {"error": access.error_message(exc)})
                    self.send(200, data, extra_headers=headers)
                elif path == "/api/route-traces":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    self.send(200, queries.traces(app))
                elif path in ("/api/settings/extensions", "/api/settings/hooks/history"):
                    from .extension_catalog import handle
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        return self.send(401, {"error": "authentication required"})
                    peer = direct_peer(self.headers, self.client_address[0])
                    self.send(*handle(app, path.removeprefix("/api/settings/"), local=access.loopback(peer),
                                      github=bool(webhook_secret), query=parse_qs(urlsplit(self.path).query)))
                elif path == "/api/settings/advanced":
                    from .web_api.advanced import handle
                    peer = direct_peer(self.headers, self.client_address[0])
                    allowed = access.loopback(peer) and (self.local_dashboard(path) or self.is_authenticated())
                    self.send(*handle(app, allowed))
                elif path in ("/api/settings/agent-flows", "/api/settings/skills"):
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    self.send(200, operations.skills(app) if path.endswith("/skills") else operations.flows(app))
                elif path == "/api/settings/models":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    from .model_management import settings
                    self.send(200, settings(app.budget_dir, app.engine.config))
                elif path == "/api/status":
                    self.send(200, queries.status(app, self.local_dashboard(path) or self.is_authenticated(),
                                                  bool(webhook_secret)))
                elif path == "/api/projects":
                    self.send(200, {"projects": queries.list_projects(app, parse_qs(urlsplit(self.path).query))})
                elif path == "/api/fs/dirs":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    query = parse_qs(urlsplit(self.path).query)
                    self.send(200, browse_local_directories((query.get("path") or [""])[0]))
                elif path == "/api/recovery/candidates":
                    self.send(200, {"candidates": queries.recovery_candidates(app, parse_qs(urlsplit(self.path).query))})
                elif path.startswith("/api/recovery/choices/"):
                    choice_id = path[len("/api/recovery/choices/"):]
                    query = parse_qs(urlsplit(self.path).query)
                    row = queries.lookup_choice(app, choice_id, query)
                    self.send(200, row if row else {"outcome": "denied", "reason_code": "choice_not_found"})
                elif path == "/api/notifications":
                    query = parse_qs(urlsplit(self.path).query)
                    status_filter = query.get("status", [None])[0]
                    self.send(200, {"notifications": app.store.notifications(status=status_filter)})
                elif path == "/api/memory":
                    query = parse_qs(urlsplit(self.path).query)
                    status_filter = query.get("status", [None])[0]
                    q = query.get("q", [None])[0]
                    self.send(200, {"memories": app.memory.list(status=status_filter, query=q)})
                elif path == "/api/sidebar":
                    self.send(200, queries.sidebar(app, self.local_dashboard("/api/status") or self.is_authenticated()))
                elif path == "/api/tasks":
                    self.send(200, {"tasks": app.with_token_usage(app.store.tasks())})
                elif path == "/api/events":
                    self.send(200, {"events": app.store.events()})
                elif path == "/api/receipts" or path.startswith("/api/receipts/"):
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    query = parse_qs(urlsplit(self.path).query)
                    parts = path.strip("/").split("/")
                    if path != "/api/receipts" and len(parts) != 3:
                        self.send(404, {"error": "not found"})
                        return
                    receipt = queries.receipt(app, query, parts[2] if len(parts) == 3 else None)
                    if receipt is None:
                        self.send(404, {"error": "receipt not found"})
                    else:
                        self.send(200, receipt)
                elif path == "/api/threads":
                    self.send(200, {"threads": app.thread_manager.list()})
                elif path.startswith("/api/threads/") and path.endswith("/jobs"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    app.thread_manager.get(parts[2])
                    self.send(200, {"jobs": app.jobs.list_jobs(thread_id=parts[2])})
                elif path.startswith("/api/threads/") and path.endswith("/stream"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.serve_sse(parts[2], parse_qs(urlsplit(self.path).query, keep_blank_values=True))
                elif path.startswith("/api/threads/") and len(path.split("/")) == 4:
                    self.send(200, app.thread_manager.get(path.split("/")[3]))
                elif path.startswith("/api/tasks/") and path.endswith("/stream"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.serve_sse(check_task(app, parts[2]), parse_qs(urlsplit(self.path).query, keep_blank_values=True), parts[2])
                elif path == "/api/assignments":
                    self.send(200, {"assignments": app.store.assignments()})
                elif path.startswith("/api/assignments/") and path.endswith("/events"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, {"events": app.thread_manager.poll_assignment(parts[2])})
                elif path == "/api/metrics":
                    self.send(200, queries.metrics(app, parse_qs(urlsplit(self.path).query)))
                elif path == "/api/dependencies":
                    self.send(200, app.dependency_probe.snapshot())
                elif path == "/api/metrics/history":
                    self.send(200, {"history": app.rsi.history()})
                elif path == "/api/rsi/experiments":
                    self.send(200, {"experiments": app.rsi.experiments()})
                elif path.startswith("/api/tasks/") and len(path.split("/")) == 4:
                    self.send(200, queries.task_detail(app, path.split("/")[3]))
                else:
                    self.send(404, {"error": "not found"})
            except DatabaseUnavailable:
                self.send(503, {"error": "database temporarily unavailable"}, extra_headers=[("Retry-After", "1")])
            except UserError as exc:
                self.send(400, {"error": access.error_message(exc)})
            except KeyError:
                self.send(404, {"error": "task not found"})
            except Overloaded:
                raise
            except Exception:
                self.send(500, {"error": "internal server error"})

        def body(self, path=""):
            size = body_length(self.headers, path)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise UserError("incomplete request body")
            return raw

        def post_request(self, path):
            webhook = path == "/api/github/webhook"
            auth_session = path == "/api/auth/session"
            if webhook:
                if not webhook_secret:
                    self.send(404, {"error": "GitHub webhook disabled"})
                    return
            elif not auth_session and not self.local_dashboard(path) and not self.is_authenticated():
                self.send(401, {"error": "valid session or X-Super-Agent-Token required"})
                return
            self.capacity.admit(self.client_address[0])
            try:
                raw = self.body(path)
                if webhook:
                    if not access.signed(self.headers, raw):
                        self.send(401, {"error": "invalid GitHub signature"})
                        return
                try:
                    data = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    raise UserError("invalid JSON body") from None
                if not isinstance(data, dict):
                    raise UserError("JSON body must be an object")
                if path == "/api/sidebar/delete":
                    self.send(200, app.store.delete_sidebar_item(data.get("kind"), data.get("id")))
                    return
                if path == "/api/auth/session":
                    provided = data.get("token")
                    if not isinstance(provided, str) or not access.valid_token(provided):
                        self.send(401, {"error": "invalid token"})
                        return
                    self.send(200, {"authenticated": True}, extra_headers=[("Set-Cookie", access.session_cookie_header(clear=False))])
                    return
                if path == "/api/auth/logout":
                    self.send(200, {"authenticated": False}, extra_headers=[("Set-Cookie", access.session_cookie_header(clear=True))])
                    return
                if path in ("/api/settings/plugins", "/api/settings/extensions/check", "/api/settings/hooks"):
                    from .extension_catalog import handle
                    peer = direct_peer(self.headers, self.client_address[0])
                    return self.send(*handle(app, path.removeprefix("/api/settings/"), local=access.loopback(peer),
                                             github=bool(webhook_secret), data=data))
                if path == "/api/settings/advanced":
                    from .web_api.advanced import handle
                    peer = direct_peer(self.headers, self.client_address[0])
                    self.send(*handle(app, access.loopback(peer), data))
                    return
                if path in ("/api/settings/model-library", "/api/settings/models", "/api/settings/agent-flows",
                            "/api/settings/skills", "/api/settings/agent-test",
                            "/api/settings/tokens", "/api/settings/executor-mode"):
                    self.send(200, operations.settings(app, path.rsplit("/", 1)[1], data))
                elif path == "/api/projects":
                    self.send(201, operations.project(app, data, parse_qs(urlsplit(self.path).query)))
                elif path == "/api/fs/pick":
                    if not access.loopback(direct_peer(self.headers, self.client_address[0])):
                        self.send(200, {"unavailable": True})
                    elif queries.scope_actor(app, parse_qs(urlsplit(self.path).query)) is None:
                        raise UserError("请选择可信用户")
                    else:
                        self.send(200, pick_local_folder())
                elif path == "/api/projects/delete":
                    self.send(200, operations.delete_project(app, data))
                elif path == "/api/projects/register":
                    self.send(201, operations.project(app, data, parse_qs(urlsplit(self.path).query), local=True))
                elif path == "/api/events":
                    self.send(*operations.submit(app, data, self.headers))
                elif path == "/api/feishu/events":
                    self.send(*operations.feishu(app, data))
                elif path == "/api/github/poll":
                    self.send(200, operations.poll(app))
                elif path == "/api/evaluator/test":
                    self.send(200, operations.evaluate(app, data))
                elif path == "/api/notifications/dispatch":
                    self.send(200, operations.notify(app))
                elif path.startswith("/api/notifications/") and path.endswith("/retry"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    requeued = app.store.requeue_outbound_delivery(parts[2])
                    app.outbox.dispatch_once()
                    self.send(200, requeued)
                elif path == "/api/metrics/capture":
                    self.send(201, app.rsi.capture())
                elif path == "/api/memory":
                    self.send(*operations.remember(app, data))
                elif path.startswith("/api/memory/") and path.endswith("/approve"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.memory.approve(parts[2]))
                elif path.startswith("/api/memory/") and path.endswith("/reject"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.memory.reject(parts[2]))
                elif path.startswith("/api/memory/") and path.endswith("/revoke"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.memory.revoke(parts[2]))
                elif path.startswith("/api/memory/") and path.endswith("/archive"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.memory.archive(parts[2]))
                elif path.startswith("/api/memory/") and path.endswith("/forget"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.memory.forget(parts[2]))
                elif path == "/api/rsi/experiments":
                    self.send(201, operations.experiment(app, data))
                elif path.startswith("/api/rsi/experiments/") and path.endswith("/evaluate"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 5:
                        self.send(404, {"error": "not found"})
                        return
                    result = app.rsi.evaluate(parts[3], data.get("baseline_metrics"), data.get("variant_metrics"), data.get("notes", ""))
                    self.send(200, result)
                elif webhook:
                    self.send(200, operations.github(app, data, self.headers))
                elif path.startswith("/api/threads/") and path.endswith("/jobs"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(202, operations.start_job(app, parts[2], data))
                elif path.startswith("/api/jobs/") and path.endswith("/cancel"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.jobs.cancel_job(parts[2]))
                elif path.startswith("/api/tasks/") and len(path.split("/")) == 5:
                    _, _, _, task_id, action = path.split("/")
                    if action == "delivery":
                        value = operations.delivery(app, task_id, data)
                        if isinstance(value, bytes):
                            self.send(200, value, "application/zip",
                                      extra_headers=[("Content-Disposition", "attachment; filename=delivery.zip")])
                        else:
                            self.send(200, value)
                    elif action == "cancel":
                        self.send(200, app.engine.cancel(task_id))
                    elif action == "resume" and ("confirmation" in data or "feedback" in data):
                        self.send(200, app.engine.control(task_id, action, confirmation=data.get("confirmation"),
                                                          feedback=data.get("feedback")))
                    elif action in ("pause", "resume"):
                        self.send(200, app.engine.control(task_id, action))
                    elif action == "retry":
                        self.send(200, app.engine.retry(task_id))
                    else:
                        self.send(404, {"error": "not found"})
                else:
                    self.send(404, {"error": "not found"})
            except (ReceiptConflict, ProjectConflict, SettingsConflict) as exc:
                self.send(409, {"error": access.error_message(exc)})
            except ReceiptUnavailable:
                self.send(404, {"error": "receipt not found"})
            except DatabaseUnavailable:
                self.send(503, {"error": "database temporarily unavailable"}, extra_headers=[("Retry-After", "1")])
            except UserError as exc:
                self.send(400, {"error": access.error_message(exc)})
            except KeyError:
                self.send(404, {"error": "task not found"})
            except (TypeError, AttributeError):
                self.send(400, {"error": "malformed event payload"})
            except Overloaded:
                raise
            except Exception:
                self.send(500, {"error": "internal server error"})

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.timeout = 0.5
    return server
