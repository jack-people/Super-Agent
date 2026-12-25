"""Typed internal contracts. Domain validation also serves non-HTTP callers."""
from typing import Annotated, Literal
from urllib.parse import parse_qs

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field


def query(request: Request):
    # The original API uses the first nonblank value and checks duplicate actors.
    return parse_qs(request.scope["query_string"].decode("latin-1"))


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True)


class Error(StrictModel):
    error: str


class Session(StrictModel):
    authenticated: bool


class Login(StrictModel):
    token: str


class Status(Session):
    mode: str
    runtime_role: str
    database_backend: str
    repository: str
    executor_modes: list[str]
    executor_task_tokens: int
    model_management: bool
    allowed_actors: list[str]
    workers: int
    auto_accept: bool
    max_attempts: int
    evaluator_mode: str
    evaluator_provider: str
    evaluator_model: str
    outbound_channels: list[str]
    batching: dict
    github_webhook_enabled: bool
    github_polling_enabled: bool
    feishu_enabled: bool
    github_poller: dict
    worker_nodes: list[dict]
    workspace_mode: str
    project_selection_enabled: bool
    memory: dict
    memory_background: dict


class Sidebar(StrictModel):
    tasks: list[dict]
    threads: list[dict]


ShortText = Annotated[str, Field(min_length=1, max_length=200)]


class ManualEvent(StrictModel):
    model_config = ConfigDict(extra="allow")
    source: Literal["manual"]
    external_id: ShortText
    repository: ShortText
    actor: ShortText
    kind: Literal["issue", "comment", "ci"]
    text: str = Field(min_length=1, max_length=12000)
    addressed: bool
    expected_revision: int | None = Field(default=None, ge=0)
    thread_key: str | None = Field(default=None, min_length=1, max_length=300)
    read_only: bool | None = None


class Decision(StrictModel):
    # Decision-specific fields (task, answer, directives, ...) vary by Router outcome.
    model_config = ConfigDict(extra="allow")
    decision: str
    duplicate: bool


class Receipt(Decision):
    receipt_id: str
    external_id: str
    source: str
    actor: str
    status: Literal["processing", "completed", "failed"]
