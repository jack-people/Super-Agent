"""HTTP API with optional direct loopback dashboard access and signed GitHub intake."""
from __future__ import annotations

import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .adapters.github import github_event
from .application.inbox import ReceiptConflict, ReceiptUnavailable
from .application.projects import browse_local_directories
from .core import Application, UserError

MAX_BODY = 65536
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


def make_server(app: Application, port: int, token: str, webhook_secret: str = "", *, host: str = "127.0.0.1"):
    if host not in ("127.0.0.1", "0.0.0.0"):
        raise UserError("host must be 127.0.0.1 or 0.0.0.0")
    session_cookie = hmac.new(b"super-agent-session-v1", token.encode(), hashlib.sha256).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            # Do not echo user-controlled URLs or credentials to logs.
            pass

        def send(self, status, value, content_type="application/json; charset=utf-8", extra_headers=None):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8") if isinstance(value, dict) else value
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for name, header_value in (extra_headers or ()):
                self.send_header(name, header_value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def parse_cookies(self) -> dict[str, str]:
            raw_cookie = self.headers.get("Cookie", "")
            if not raw_cookie:
                return {}
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except CookieError:
                return {}
            return {name: morsel.value for name, morsel in jar.items()}

        def is_cookie_authenticated(self) -> bool:
            cookie_val = self.parse_cookies().get("super_agent_session", "")
            return bool(cookie_val) and hmac.compare_digest(cookie_val.encode(), session_cookie.encode())

        def is_header_authenticated(self) -> bool:
            header_val = self.headers.get("X-Super-Agent-Token", "")
            return bool(header_val) and hmac.compare_digest(header_val.encode(), token.encode())

        def is_authenticated(self) -> bool:
            return self.is_header_authenticated() or self.is_cookie_authenticated()

        def local_dashboard(self, path: str) -> bool:
            # boundary() has already validated Host, Origin and Sec-Fetch-Site.
            if (host != "127.0.0.1" or self.client_address[0] != "127.0.0.1"
                    or not app.engine.config.local_dashboard_access):
                return False
            if path in ("/api/status", "/api/route-traces", "/api/events", "/api/sidebar/delete",
                        "/api/settings/tokens", "/api/settings/models", "/api/settings/model-library"):
                return True
            if path == "/api/receipts" or path.startswith("/api/receipts/"):
                return True
            # Stage E: project selection and recovery candidate reads are part
            # of the same trusted local dashboard surface.
            if path in ("/api/projects", "/api/projects/register", "/api/fs/dirs", "/api/fs/pick") or path.startswith("/api/recovery/"):
                return True
            parts = path.split("/")
            return (len(parts) == 5 and parts[1:3] == ["api", "tasks"]
                    and parts[4] in ("cancel", "pause", "resume", "retry", "delivery"))

        def session_cookie_header(self, clear: bool = False) -> str:
            if clear:
                return "super_agent_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            return f"super_agent_session={session_cookie}; HttpOnly; SameSite=Strict; Path=/"

        def boundary(self):
            expected = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            host = self.headers.get("Host", "").lower()
            if host not in expected:
                self.send(403, {"error": "invalid Host; loopback access only"})
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in expected}:
                self.send(403, {"error": "cross-origin request refused"})
                return False
            sec_fetch_site = self.headers.get("Sec-Fetch-Site")
            if sec_fetch_site and sec_fetch_site.strip().lower() not in {"same-origin", "none"}:
                self.send(403, {"error": "cross-site request refused"})
                return False
            return True

        def _scope_actor(self, query: dict) -> str | None:
            """Stage E: an actor string alone never proves identity. Only accept
            a query actor that belongs to the configured trusted actor set."""
            actor = (query.get("actor") or [""])[0].strip()
            allowed = list(getattr(app.engine.config, "allowed_actors", ()))
            if actor and actor in allowed:
                return actor
            if len(allowed) == 1:
                return allowed[0]
            return None

        def _list_projects(self, query_app, query: dict) -> list[dict]:
            actor = self._scope_actor(query)
            if actor is None:
                return []
            source = (query.get("source") or [None])[0]
            repository = (query.get("repository") or [None])[0]
            try:
                projects = query_app.projects.list_projects(
                    actor, source=source, repository=repository
                )
            except Exception:
                return []
            fields = ("id", "repository", "owner", "kind", "display_name",
                      "binding_version", "status", "created_at", "updated_at")
            return [{key: row[key] for key in fields if key in row} for row in projects]

        def _recovery_candidates(self, query_app, query: dict) -> list[dict]:
            """Read-only, scope-filtered recoverable tasks. At most 5 safe fields."""
            actor = self._scope_actor(query)
            if actor is None:
                return []
            project_id = (query.get("project_id") or [None])[0]
            source = (query.get("source") or [None])[0]
            repository = (query.get("repository") or [None])[0]
            if project_id:
                row = query_app.projects.get_project(project_id, actor, source=source)
                if row is None:
                    return []
            sql = (
                "SELECT t.id AS task_id, t.title, t.status, t.updated_at, t.project_id "
                "FROM tasks t WHERE t.actor=? AND t.status IN "
                "('paused','pausing','blocked','failed','ready_for_review','accepted','queued','running') "
            )
            params: list = [actor]
            if project_id:
                sql += " AND t.project_id=?"
                params.append(project_id)
            if repository:
                sql += " AND t.repository=?"
                params.append(repository)
            sql += " ORDER BY t.updated_at DESC LIMIT 5"
            try:
                with query_app.store.tx(write=False) as db:
                    rows = db.execute(sql, tuple(params)).fetchall()
            except Exception:
                return []
            return [
                {
                    "choice_id": "",
                    "title": str(r["title"] or "")[:80],
                    "stage": r["status"],
                    "task_id": r["task_id"],
                    "project_id": r["project_id"],
                }
                for r in rows
            ]

        def _lookup_choice(self, query_app, choice_id: str, query: dict) -> dict | None:
            actor = self._scope_actor(query)
            if actor is None or not choice_id or len(choice_id) > 128:
                return None
            from .application.recovery import lookup_recovery_choice
            project_id = (query.get("project_id") or [None])[0]
            with app.store.tx(write=False) as db:
                row, err = lookup_recovery_choice(
                    db, choice_id, principal=actor,
                    source=(query.get("source") or ["manual"])[0],
                    event_id="lookup:" + choice_id, current_project_id=project_id,
                )
            if err or row is None:
                return {"outcome": "denied", "reason_code": err or "choice_not_found"}
            return {
                "outcome": "resolved",
                "project_id": row.get("project_id"),
                "target_kind": row.get("target_kind"),
                "target_id": row.get("target_id"),
                "choice_id": choice_id,
            }

        def serve_sse(self, thread_id: str, query: dict):
            snapshot = app.thread_manager.get(thread_id)
            snapshot["jobs"] = app.jobs.list_jobs(thread_id=thread_id)
            once = query.get("once", ["0"])[0] in ("1", "true", "yes")
            max_events_raw = query.get("max_events", [None])[0]
            max_events = int(max_events_raw) if (max_events_raw and max_events_raw.isdigit()) else None

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()

            def _emit(event_name: str, data_obj: dict) -> None:
                payload = f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n"
                self.wfile.write(payload.encode("utf-8"))
                self.wfile.flush()

            sub_q = app.event_bus.subscribe(thread_id)
            try:
                _emit("snapshot", snapshot)
                if once or (max_events is not None and max_events == 0):
                    return
                delivered = 0
                last_ping = time.monotonic()
                while not app.event_bus.is_closed:
                    try:
                        ev = sub_q.get(timeout=0.5)
                    except queue.Empty:
                        if time.monotonic() - last_ping >= 10.0:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            last_ping = time.monotonic()
                        continue
                    if ev is None:
                        break
                    _emit(ev.get("type", "message"), ev)
                    last_ping = time.monotonic()
                    delivered += 1
                    if max_events is not None and delivered >= max_events:
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                app.event_bus.unsubscribe(thread_id, sub_q)

        def do_GET(self):
            if not self.boundary():
                return
            path = urlsplit(self.path).path
            try:
                if path == "/":
                    query = parse_qs(urlsplit(self.path).query)
                    if "token" in query:
                        provided = query["token"][0]
                        extra = [("Location", "/")]
                        if hmac.compare_digest(provided.encode(), token.encode()):
                            extra.append(("Set-Cookie", self.session_cookie_header(clear=False)))
                        self.send(302, b"", "text/plain; charset=utf-8", extra_headers=extra)
                        return
                    self.send(200, WEB_FILE.read_bytes(), "text/html; charset=utf-8")
                elif path == "/api/route-traces":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    traces = app.engine.router.traces.snapshot()
                    for trace in traces:
                        # Receipt delivery is asynchronous and not measured here.
                        trace.pop("receipt_ms", None)
                    self.send(200, {"traces": traces[::-1]})
                elif path == "/api/settings/models":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    from .model_management import settings
                    self.send(200, settings(app.budget_dir, app.engine.config))
                elif path == "/api/status":
                    config = app.engine.config
                    memory_scheduler = getattr(app, "memory_scheduler", None)
                    self.send(200, {"mode": config.executor_mode, "runtime_role": getattr(config, "runtime_role", "all"), "database_backend": app.store.backend, "repository": config.repository,
                                    "executor_modes": app.executor_modes,
                                    "executor_task_tokens": app.get_task_token_limit(),
                                    "model_management": True,
                                    "allowed_actors": list(config.allowed_actors), "workers": config.workers,
                                    "auto_accept": config.auto_accept, "max_attempts": config.max_attempts,
                                    "evaluator_mode": config.evaluator_mode, "evaluator_provider": config.evaluator_provider,
                                    "evaluator_model": config.evaluator_model, "outbound_channels": list(config.outbound_channels),
                                    "batching": app.engine.batching_status(),
                                    "github_webhook_enabled": bool(webhook_secret),
                                    "github_polling_enabled": bool(config.github_polling_enabled),
                                    "feishu_enabled": config.feishu_enabled,
                                    "github_poller": app.github_poller.status(),
                                    "worker_nodes": app.store.list_worker_nodes(),
                                    "workspace_mode": getattr(config, "workspace_mode", "isolated"),
                                    "project_selection_enabled": getattr(config, "workspace_mode", "isolated") == "isolated",
                                    "memory": app.memory.recall_metrics(),
                                    "memory_background": (memory_scheduler.status() if memory_scheduler else {"enabled": False, "running": False}),
                                    "authenticated": self.local_dashboard(path) or self.is_authenticated()})
                elif path == "/api/projects":
                    self.send(200, {"projects": self._list_projects(app, parse_qs(urlsplit(self.path).query))})
                elif path == "/api/fs/dirs":
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    query = parse_qs(urlsplit(self.path).query)
                    self.send(200, browse_local_directories((query.get("path") or [""])[0]))
                elif path == "/api/recovery/candidates":
                    self.send(200, {"candidates": self._recovery_candidates(app, parse_qs(urlsplit(self.path).query))})
                elif path.startswith("/api/recovery/choices/"):
                    choice_id = path[len("/api/recovery/choices/"):]
                    query = parse_qs(urlsplit(self.path).query)
                    row = self._lookup_choice(app, choice_id, query)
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
                    self.send(200, {"tasks": app.with_token_usage(app.store.tasks(sidebar=True)),
                                    "threads": app.store.threads(sidebar=True)})
                elif path == "/api/tasks":
                    self.send(200, {"tasks": app.with_token_usage(app.store.tasks())})
                elif path == "/api/events":
                    self.send(200, {"events": app.store.events()})
                elif path == "/api/receipts" or path.startswith("/api/receipts/"):
                    if not self.local_dashboard(path) and not self.is_authenticated():
                        self.send(401, {"error": "authentication required"})
                        return
                    query = parse_qs(urlsplit(self.path).query)
                    # The trusted dashboard can select configured actors only.
                    # Never fall back to the default for an explicitly invalid actor.
                    actors = query.get("actor", [])
                    actor = self._scope_actor(query)
                    if not actor or (actors and actors != [actor]):
                        self.send(404, {"error": "receipt not found"})
                        return
                    scope = {
                        "actor": actor,
                        "project_id": (query.get("project_id") or [None])[0],
                        "thread_key": (query.get("thread_key") or [None])[0],
                    }
                    if path == "/api/receipts":
                        source = (query.get("source") or [""])[0]
                        external_id = (query.get("external_id") or [""])[0]
                        if not source or not external_id:
                            raise UserError("source and external_id are required")
                        receipt = app.inbox.find(source, external_id, **scope)
                    else:
                        parts = path.strip("/").split("/")
                        if len(parts) != 3:
                            self.send(404, {"error": "not found"})
                            return
                        receipt = app.inbox.get(parts[2], **scope)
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
                    self.serve_sse(parts[2], parse_qs(urlsplit(self.path).query))
                elif path.startswith("/api/threads/") and len(path.split("/")) == 4:
                    self.send(200, app.thread_manager.get(path.split("/")[3]))
                elif path.startswith("/api/tasks/") and path.endswith("/stream"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    task_bundle = app.store.task(parts[2])
                    th = task_bundle.get("thread")
                    if not th:
                        raise KeyError(parts[2])
                    self.serve_sse(th["id"], parse_qs(urlsplit(self.path).query))
                elif path == "/api/assignments":
                    self.send(200, {"assignments": app.store.assignments()})
                elif path.startswith("/api/assignments/") and path.endswith("/events"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, {"events": app.thread_manager.poll_assignment(parts[2])})
                elif path == "/api/metrics":
                    memory_scheduler = getattr(app, "memory_scheduler", None)
                    self.send(200, {**app.rsi.snapshot(),
                                    "memory": app.memory.recall_metrics(),
                                    "memory_background": (memory_scheduler.status() if memory_scheduler else {"enabled": False, "running": False})})
                elif path == "/api/dependencies":
                    self.send(200, app.dependency_probe.snapshot())
                elif path == "/api/metrics/history":
                    self.send(200, {"history": app.rsi.history()})
                elif path == "/api/rsi/experiments":
                    self.send(200, {"experiments": app.rsi.experiments()})
                elif path.startswith("/api/tasks/") and len(path.split("/")) == 4:
                    from .application.progress import report
                    task_id = path.split("/")[3]
                    with app.store.tx(write=False) as db:
                        bundle = app.store.task(task_id)
                        bundle["progress"] = report(db, task_id)
                    app.with_token_usage([bundle["task"]])
                    self.send(200, bundle)
                else:
                    self.send(404, {"error": "not found"})
            except UserError as exc:
                self.send(400, {"error": str(exc)})
            except KeyError:
                self.send(404, {"error": "task not found"})
            except Exception:
                self.send(500, {"error": "internal server error"})

        def body(self):
            if self.headers.get("Transfer-Encoding"):
                raise UserError("Transfer-Encoding is not supported")
            try:
                size = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                raise UserError("invalid Content-Length") from None
            if size < 0 or size > MAX_BODY:
                raise UserError("Content-Length must be between 0 and 65536")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise UserError("Content-Type must be application/json")
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise UserError("incomplete request body")
            return raw

        def do_POST(self):
            if not self.boundary():
                return
            path = urlsplit(self.path).path
            webhook = path == "/api/github/webhook"
            auth_session = path == "/api/auth/session"
            if webhook:
                if not webhook_secret:
                    self.send(404, {"error": "GitHub webhook disabled"})
                    return
            elif not auth_session and not self.local_dashboard(path) and not self.is_authenticated():
                self.send(401, {"error": "valid session or X-Super-Agent-Token required"})
                return
            try:
                raw = self.body()
                if webhook:
                    expected = "sha256=" + hmac.new(webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
                    if not hmac.compare_digest(self.headers.get("X-Hub-Signature-256", "").encode(), expected.encode()):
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
                    if not isinstance(provided, str) or not hmac.compare_digest(provided.encode(), token.encode()):
                        self.send(401, {"error": "invalid token"})
                        return
                    self.send(200, {"authenticated": True}, extra_headers=[("Set-Cookie", self.session_cookie_header(clear=False))])
                    return
                if path == "/api/auth/logout":
                    self.send(200, {"authenticated": False}, extra_headers=[("Set-Cookie", self.session_cookie_header(clear=True))])
                    return
                if path == "/api/settings/model-library":
                    from .model_management import manage
                    if set(data) != {"action", "profile"}:
                        raise UserError("请提供操作类型和模型信息。")
                    self.send(200, manage(app.budget_dir, app.engine.config, data["action"], data["profile"]))
                elif path == "/api/settings/models":
                    from .model_management import save_settings
                    if set(data) != {"roles"}:
                        raise UserError("请仅提供各环节的模型选择。")
                    self.send(200, save_settings(app.budget_dir, app.engine.config, data["roles"]))
                elif path == "/api/settings/tokens":
                    if set(data) != {"executor_task_tokens"}:
                        raise UserError("请仅提供单任务 Token 上限。")
                    self.send(200, {"executor_task_tokens": app.set_task_token_limit(data["executor_task_tokens"])})
                elif path == "/api/settings/executor-mode":
                    self.send(200, {"mode": app.set_executor_mode(data.get("mode"))})
                elif path == "/api/projects":
                    actor = self._scope_actor(parse_qs(urlsplit(self.path).query))
                    if actor is None:
                        raise UserError("a trusted actor is required to create a project")
                    if getattr(app.engine.config, "workspace_mode", "isolated") != "isolated":
                        raise UserError("project creation is disabled in legacy mode")
                    # Only a controlled logical repository name is accepted; no
                    # root path, Git URL or snapshot reference is ever trusted.
                    repository = str(data.get("repository") or "").strip()[:200]
                    display_name = str(data.get("display_name") or "").strip()
                    request_id = str(data.get("request_id") or "").strip()[:120]
                    if not repository or "://" in repository or ".." in repository:
                        raise UserError("repository must be a controlled logical name")
                    created = app.projects.create_managed_project(
                        repository=repository, owner=actor,
                        source="manual", display_name=display_name or repository,
                        request_id=request_id,
                    )
                    self.send(201, {key: created.get(key) for key in
                                    ("id", "repository", "display_name", "status", "binding_version")})
                elif path == "/api/fs/pick":
                    if host != "127.0.0.1" or self.client_address[0] != "127.0.0.1":
                        self.send(200, {"unavailable": True})
                    elif self._scope_actor(parse_qs(urlsplit(self.path).query)) is None:
                        raise UserError("请选择可信用户")
                    else:
                        self.send(200, pick_local_folder())
                elif path == "/api/projects/register":
                    actor = self._scope_actor(parse_qs(urlsplit(self.path).query))
                    if actor is None:
                        raise UserError("a trusted actor is required to create a project")
                    if getattr(app.engine.config, "workspace_mode", "isolated") != "isolated":
                        raise UserError("project creation is disabled in legacy mode")
                    repository = str(data.get("repository") or app.engine.config.repository or "").strip()[:200]
                    display_name = str(data.get("display_name") or "").strip()
                    root_ref = str(data.get("root_ref") or "").strip()
                    if len(root_ref) > 4096:
                        raise UserError("目录路径过长")
                    if not repository or "://" in repository or ".." in repository:
                        raise UserError("repository must be a controlled logical name")
                    created = app.projects.register_local_project(
                        repository=repository, owner=actor, source="manual",
                        display_name=display_name, root_ref=root_ref,
                    )
                    self.send(201, {key: created.get(key) for key in
                                    ("id", "repository", "display_name", "kind", "status", "binding_version")})
                elif path == "/api/events":
                    if data.get("source") != "manual":
                        raise UserError("manual endpoint only accepts source=manual; GitHub requires signed webhook")
                    async_header = self.headers.get("X-Super-Agent-Async", "").strip().lower()
                    if async_header in ("1", "true", "yes"):
                        self.send(202, app.inbox.submit(data))
                    else:
                        self.send(*app.inbox.submit_sync(data))
                elif path == "/api/feishu/events":
                    from .adapters.feishu import FEISHU_THREAD_RE
                    cfg = app.engine.config
                    if not cfg.feishu_enabled:
                        self.send(404, {"error": "Feishu input disabled"})
                        return
                    if data.get("source") != "feishu":
                        raise UserError("Feishu endpoint only accepts source=feishu")
                    target = FEISHU_THREAD_RE.fullmatch(str(data.get("thread_key") or ""))
                    if target is None or target.group(1) not in cfg.feishu_allowed_chats:
                        raise UserError("Feishu chat is outside the authorized scope")
                    self.send(200, app.engine.receive(data))
                elif path == "/api/github/poll":
                    self.send(200, app.github_poller.poll_once())
                elif path == "/api/evaluator/test":
                    from .domain.events import validate_event
                    cfg = app.engine.config
                    sample = validate_event({
                        "source": data.get("source", "manual"),
                        "external_id": data.get("external_id", "dry-run-probe"),
                        "repository": data.get("repository", cfg.repository),
                        "actor": data.get("actor", cfg.allowed_actors[0]),
                        "kind": data.get("kind", "issue"),
                        "text": data.get("text", "Dry-run router evaluation probe"),
                        "addressed": data.get("addressed", True),
                    })
                    ev_dec = app.engine.router.evaluator.evaluate(sample, cfg, thread_context=None)
                    self.send(200, {
                        "dry_run": True,
                        "decision": ev_dec.decision,
                        "reason": ev_dec.reason,
                        "model": getattr(ev_dec, "model", ""),
                        "confidence": getattr(ev_dec, "confidence", 1.0),
                        "requested_permissions": list(getattr(ev_dec, "requested_permissions", ())),
                        "clarification_prompt": getattr(ev_dec, "clarification_prompt", ""),
                        "final_answer": getattr(ev_dec, "final_answer", ""),
                        "structured_plan": getattr(ev_dec, "structured_plan", ""),
                    })
                elif path == "/api/notifications/dispatch":
                    processed = app.outbox.dispatch_once()
                    self.send(200, {
                        "ok": True,
                        "processed_outbox": processed,
                        "delivered_count": len(app.store.notifications(status="delivered")),
                        "pending_count": len(app.store.notifications(status="pending")),
                        "dead_letter_count": len(app.store.notifications(status="dead_letter")),
                    })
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
                    if data.get("decision"):
                        res = app.memory.commit_decision(
                            repository=data.get("repository"),
                            kind=data.get("kind", "lesson"),
                            title=data.get("title", ""),
                            content=data.get("content", ""),
                            tags=data.get("tags", ""),
                            project_id=data.get("project_id"),
                            owner_id=data.get("owner_id"),
                            scope=data.get("scope", "project"),
                            subject_id=data.get("subject_id"),
                            memory_key=data.get("memory_key", ""),
                            source_event_seq=data.get("source_event_seq", 0),
                            evidence_refs=data.get("evidence_refs") or [],
                            action=data.get("decision"),
                            expected_interaction_id=data.get("expected_interaction_id"),
                        )
                        self.send(200, res)
                        return
                    res = app.memory.propose(
                        repository=data.get("repository"),
                        kind=data.get("kind", "lesson"),
                        title=data.get("title"),
                        content=data.get("content"),
                        tags=data.get("tags", ""),
                        source_ticket_id=data.get("source_ticket_id"),
                        source_thread_id=data.get("source_thread_id"),
                        approve=bool(data.get("approve", False)),
                        project_id=data.get("project_id"),
                        owner_id=data.get("owner_id"),
                        scope=data.get("scope", "project"),
                        subject_id=data.get("subject_id"),
                        memory_key=data.get("memory_key", ""),
                        source_event_seq=data.get("source_event_seq", 0),
                        evidence_refs=data.get("evidence_refs") or [],
                    )
                    self.send(201, res)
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
                    experiment_id = app.rsi.propose(
                        data.get("name"), data.get("hypothesis"),
                        data.get("baseline_version", "v0.1"), data.get("variant", {}),
                    )
                    self.send(201, {"id": experiment_id, "status": "proposed", "automatic_rollout": False})
                elif path.startswith("/api/rsi/experiments/") and path.endswith("/evaluate"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 5:
                        self.send(404, {"error": "not found"})
                        return
                    result = app.rsi.evaluate(parts[3], data.get("baseline_metrics"), data.get("variant_metrics"), data.get("notes", ""))
                    self.send(200, result)
                elif webhook:
                    delivery = self.headers.get("X-GitHub-Delivery", "")
                    if not delivery or len(delivery) > 200:
                        raise UserError("valid X-GitHub-Delivery required")
                    normalized = github_event(data, delivery, self.headers.get("X-GitHub-Event", ""))
                    self.send(200, app.engine.receive(normalized) if normalized else {"decision": "ignored", "reason": "unsupported action, event or bot sender"})
                elif path.startswith("/api/threads/") and path.endswith("/jobs"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    raw_cmd = data.get("command") or ()
                    if not isinstance(raw_cmd, (list, tuple)):
                        raise UserError("command must be a list of strings")
                    with app.engine.execution_operation():
                        job = app.jobs.start_job(
                            parts[2],
                            label=data.get("label") or "",
                            command=raw_cmd,
                            cwd=data.get("cwd"),
                            timeout=data.get("timeout", 60.0),
                            simulated_steps=data.get("simulated_steps"),
                            notify_thread=bool(data.get("notify_thread", True)),
                            task_id=data.get("task_id"),
                        )
                    self.send(202, job)
                elif path.startswith("/api/jobs/") and path.endswith("/cancel"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send(404, {"error": "not found"})
                        return
                    self.send(200, app.jobs.cancel_job(parts[2]))
                elif path.startswith("/api/tasks/") and len(path.split("/")) == 5:
                    _, _, _, task_id, action = path.split("/")
                    if action == "delivery":
                        with app.engine.execution_operation():
                            value = app.delivery.handle(task_id, data)
                        if isinstance(value, bytes):
                            self.send(200, value, "application/zip",
                                      extra_headers=[("Content-Disposition", "attachment; filename=delivery.zip")])
                        else:
                            self.send(200, value)
                    elif action == "cancel":
                        self.send(200, app.engine.cancel(task_id))
                    elif action in ("pause", "resume"):
                        self.send(200, app.engine.control(task_id, action))
                    elif action == "retry":
                        self.send(200, app.engine.retry(task_id))
                    else:
                        self.send(404, {"error": "not found"})
                else:
                    self.send(404, {"error": "not found"})
            except ReceiptConflict as exc:
                self.send(409, {"error": str(exc)})
            except ReceiptUnavailable:
                self.send(404, {"error": "receipt not found"})
            except UserError as exc:
                self.send(400, {"error": str(exc)})
            except KeyError:
                self.send(404, {"error": "task not found"})
            except (TypeError, AttributeError):
                self.send(400, {"error": "malformed event payload"})
            except Exception:
                self.send(500, {"error": "internal server error"})

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.timeout = 0.5
    return server
