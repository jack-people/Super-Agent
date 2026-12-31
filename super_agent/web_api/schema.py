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
    executor_task_tokens: int | None
    budget_requires_approval: bool
    model_management: bool
    dashboard_actor: str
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


class FeishuEvent(ManualEvent):
    source: Literal["feishu"]
    thread_key: str = Field(min_length=1, max_length=300)
    feishu_parent_id: str | None = Field(default=None, pattern=r"^om_[A-Za-z0-9_-]{1,157}$")


class GitHubEvent(StrictModel):
    # Webhooks evolve independently. Keep additional fields for the shared normalizer.
    model_config = ConfigDict(extra="allow")
    repository: dict = Field(default_factory=dict)
    sender: dict = Field(default_factory=dict)
    action: str | None = None


class ChannelResult(StrictModel):
    model_config = ConfigDict(extra="allow")
    decision: str


class PollResult(StrictModel):
    polled: int
    accepted: int
    continued: int
    reopened: int
    clarify: int
    ignored: int
    rejected: int
    duplicates: int
    errors: list[str]


class Setting(StrictModel):
    model_config = ConfigDict(extra="forbid")


class Choice(Setting):
    provider: ShortText
    deepseek: str
    codex: str


Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ModelGroups(Setting):
    core: dict[str, Choice]
    special: dict[str, Choice]
    overrides: dict[str, Choice]


class RoleSettings(Setting):
    roles: dict[str, Choice]
    revision: Revision | None = None


class GroupSettings(Setting):
    groups: ModelGroups
    revision: Revision


class ProfileInput(Setting):
    id: str = ""
    name: str = Field(default="", max_length=60)
    kind: Literal["api", "codex", "cli"] = "api"
    adapter_id: str = ""
    effort: str = ""
    additional_models: list[str] = Field(default_factory=list, max_length=63)
    model: str = ""
    base_url: str = Field(default="", max_length=500)
    enabled: bool = True
    window: int = Field(default=0, ge=0, le=2**31-1)
    key: str = Field(default="", repr=False, max_length=4096, json_schema_extra={"writeOnly": True})
    clear_key: bool = False


class LibraryRequest(Setting):
    action: Literal["save", "remove", "discover", "verify", "inspect", "refresh",
                    "verify_plan", "verify_tools", "verify_review"]
    profile: ProfileInput
    revision: Revision | None = None


class PublicProfile(StrictModel):
    id: str
    name: str
    kind: Literal["api", "codex", "cli"]
    adapter_id: str
    effort: str
    model: str
    base_url: str
    enabled: bool
    window: int
    has_key: bool


class CliAdapter(StrictModel):
    id: str
    name: str
    command: str
    login: str
    docs: str
    installed: bool
    efforts: list[str]
    discovery: bool


class CliStatus(StrictModel):
    installed: bool
    login_state: Literal["yes", "no", "unknown"]
    version: str


class CliModels(StrictModel):
    models: list[str]
    source: Literal["cache", "live", "manual"]
    notice: str


class ModelSettings(StrictModel):
    cli_adapters: list[CliAdapter]
    codex_windows: dict[str, int | None]
    schema_version: Literal[2]
    groups: ModelGroups
    revision: Revision
    owners: dict[str, str]
    independent_planner: bool
    roles: dict[str, Choice]
    labels: dict[str, str]
    defaults: dict[str, str]
    codex_available: bool
    codex_models: list[str]
    profiles: list[PublicProfile]
    per_task: bool


class FoundModels(StrictModel):
    models: list[str]


class Confirmation(StrictModel):
    ok: bool


class TokenLimit(Setting):
    executor_task_tokens: int = Field(ge=0, le=2**53-1)


class ExecutorMode(Setting):
    mode: ShortText


class DeliveryRequest(Setting):
    action: Literal["list", "file", "diff", "accept", "zip", "export", "folder", "restore", "run",
                    "request", "console", "tests", "stop", "recheck"]
    previous: str = Field(default="", pattern="^(?:[0-9a-f]{32})?$")
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    path: str = Field(default="", max_length=4096)
    session: str = ""
    method: Literal["GET", "POST"] = "GET"
    body: str = Field(default="", max_length=24576)
    stdin: str = Field(default="", max_length=512)


class FileInfo(StrictModel):
    name: str
    kind: str
    size: int | None


class TestResult(StrictModel):
    exit_code: int
    output: str
    checked_at: str | None = None


class Manifest(StrictModel):
    files: list[FileInfo]
    excluded: int
    baseline: str
    entries: list[str]
    test_dirs: list[str]
    runnable: bool
    check: TestResult | None


class Preview(StrictModel):
    html: str
    session: str
    entry: str = ""
    assets: dict[str, str] = Field(default_factory=dict)


class PreviewReply(StrictModel):
    status: int
    body: str


class FileText(StrictModel):
    text: str


class Published(StrictModel):
    path: str
    opened: bool
    files: int
    excluded_files: int = Field(default=0, ge=0)


class Accepted(StrictModel):
    status: Literal["accepted"]


class Rechecking(StrictModel):
    status: Literal["rechecking"]
    run_id: str


DeliveryResult = Manifest | FileText | Preview | PreviewReply | Published | TestResult | Accepted | Confirmation | Rechecking
