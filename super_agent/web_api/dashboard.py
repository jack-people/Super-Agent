"""Dashboard, local authentication and project selection."""
from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from .. import server
from ..application.projects import browse_local_directories
from ..domain.errors import UserError
from . import operations, queries
from .schema import Login, Session, Sidebar, Status, query

router = APIRouter(tags=["dashboard"])


@router.get("/", response_class=HTMLResponse, responses={302: {"description": "Remove login token"}})
def home(request: Request):
    params = query(request)
    if "token" in params:
        access = request.app.state.access
        headers = {"Location": "/"}
        if access.valid_token(params["token"][0]):
            headers["Set-Cookie"] = access.session_cookie_header()
        return Response(status_code=302, media_type="text/plain", headers=headers)
    return HTMLResponse(server.WEB_FILE.read_bytes())


@router.get("/preview-frame", response_class=HTMLResponse)
def preview_frame():
    return HTMLResponse(server.WEB_FILE.with_name("preview.html").read_bytes())


@router.post("/api/auth/session", response_model=Session)
def login(request: Request, response: Response, data: Login):
    access = request.app.state.access
    if not access.valid_token(data.token):
        return JSONResponse({"error": "invalid token"}, status_code=401)
    response.headers["Set-Cookie"] = access.session_cookie_header()
    return {"authenticated": True}


@router.post("/api/auth/logout", response_model=Session)
def logout(request: Request, response: Response, data: dict):
    response.headers["Set-Cookie"] = request.app.state.access.session_cookie_header(clear=True)
    return {"authenticated": False}


@router.get("/api/status", response_model=Status)
def status(request: Request):
    state = request.app.state
    return queries.status(state.runtime, request.state.authorized, bool(state.access.webhook_secret))


@router.get("/api/dependencies")
def dependencies(request: Request) -> dict:
    return request.app.state.runtime.dependency_probe.snapshot()


@router.get("/api/logs")
def logs(request: Request) -> dict:
    from ..application.log_center import read
    params = request.query_params
    return read(request.app.state.runtime, {k: params.getlist(k) for k in params},
                sign=request.app.state.access.cursor_tag)


@router.get("/api/route-traces")
def traces(request: Request) -> dict[str, list[dict]]:
    return queries.traces(request.app.state.runtime)


@router.get("/api/sidebar", response_model=Sidebar)
def sidebar(request: Request):
    app = request.app.state.runtime
    local = request.state.loopback and app.engine.config.local_dashboard_access
    return queries.sidebar(app, request.state.credentials or local)


@router.post("/api/sidebar/delete")
def delete(request: Request, data: dict) -> dict:
    return request.app.state.runtime.store.delete_sidebar_item(data.get("kind"), data.get("id"))


@router.get("/api/projects")
def projects(request: Request) -> dict[str, list[dict]]:
    return {"projects": queries.list_projects(request.app.state.runtime, query(request))}


@router.post("/api/projects", status_code=201)
def create_project(request: Request, data: dict) -> dict:
    return operations.project(request.app.state.runtime, data, query(request))


@router.post("/api/projects/delete")
def delete_project(request: Request, data: dict) -> dict:
    return operations.delete_project(request.app.state.runtime, data)


@router.post("/api/projects/register", status_code=201)
def register_project(request: Request, data: dict) -> dict:
    return operations.project(request.app.state.runtime, data, query(request), local=True)


@router.get("/api/fs/dirs")
def directories(request: Request) -> dict:
    return browse_local_directories(query(request).get("path", [""])[0])


@router.post("/api/fs/pick")
def pick(request: Request, data: dict) -> dict:
    if not request.state.loopback:
        return {"unavailable": True}
    if queries.scope_actor(request.app.state.runtime, query(request)) is None:
        raise UserError("请选择可信用户")
    return server.pick_local_folder()


@router.get("/api/recovery/candidates")
def recovery_candidates(request: Request) -> dict[str, list[dict]]:
    return {"candidates": queries.recovery_candidates(request.app.state.runtime, query(request))}


@router.get("/api/recovery/choices/{choice_id}")
def choice(request: Request, choice_id: str) -> dict:
    row = queries.lookup_choice(request.app.state.runtime, choice_id, query(request))
    return row or {"outcome": "denied", "reason_code": "choice_not_found"}
