"""Authenticated internal timeline. Never expose the journal's raw identifiers or joins."""
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from ..application import timeline
from .schema import StrictModel

router = APIRouter(prefix="/api/timeline", tags=["timeline"])


class Evidence(StrictModel):
    entry_id: str
    revision: int
    status: str
    current_status: str


class Item(StrictModel):
    interaction_id: str
    at: str
    kind: str
    task_id: str | None = None
    thread_id: str | None = None
    receipt_id: str | None = None
    content_state: str
    role: str
    model_role: str
    operation: str
    tool: str
    tool_event_id: str | None = None
    status: str
    turn: int | None = None
    step_id: str | None = None
    summary_only: bool = False
    attempt: int | None = None
    elapsed_ms: int | None = None
    inputs: int | None = None
    outputs: int | None = None
    memories: list[Evidence]


class Usage(StrictModel):
    role: str
    model_role: str
    operation: str
    requests: int
    attempts: int
    tokens: int
    unknown: int


class Check(StrictModel):
    checked_at: str
    exit_code: int


class Page(StrictModel):
    items: list[Item]
    next_cursor: str | None
    usage: list[Usage]
    checks: list[Check]
    status: str
    decision: str | None
    directive_applied: bool
    can_read_body: bool
    can_export: bool


class Content(StrictModel):
    interaction_id: str
    content_state: str
    body: Any


def scope(request: Request, *, task_id: str | None = None, receipt_id: str | None = None, focus_id: str | None = None,
          thread_id: str | None = None, memory_id: str | None = None):
    """Specify exactly one scope. Preserve duplicate and blank parameters for rejection."""
    return {key: request.query_params.getlist(key) for key in request.query_params}


def page(params=Depends(scope), limit: int = Query(25, ge=1, le=50), cursor: str | None = None):
    return params


def read(request, params, operation, identity=None):
    state = request.app.state
    try:
        return timeline.read(state.runtime, params, sign=state.access.cursor_tag,
                             authenticated=request.state.credentials,
                             local_dashboard=request.state.loopback and request.state.authorized,
                             operation=operation, identity=identity)
    except timeline.Denied as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except KeyError:
        return JSONResponse({"error": "timeline not found"}, status_code=404)


@router.get("", response_model=Page, response_model_exclude_unset=True)
def list_interactions(request: Request, params=Depends(page)):
    return read(request, params, "list")


@router.get("/export", response_model=Page, response_model_exclude_unset=True)
def export(request: Request, response: Response, params=Depends(page)):
    """Export one authorized metadata page, never bodies or raw object references."""
    response.headers["Content-Disposition"] = "attachment; filename=timeline.json"
    return read(request, params, "export")


@router.get("/{interaction_id}/body", response_model=Content)
def body(request: Request, interaction_id: str, params=Depends(scope)):
    return read(request, params, "body", interaction_id)
