"""Adapters preserving the channel, settings and maintenance protocols."""
from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter, Request, Response

from . import operations, queries, schema
from .schema import query

router = APIRouter(prefix="/api", tags=["integrations"])


@router.post("/feishu/events", response_model=schema.ChannelResult | schema.Error)
def feishu(request: Request, response: Response, data: schema.FeishuEvent):
    response.status_code, result = operations.feishu(request.app.state.runtime, data.model_dump(exclude_unset=True))
    return result


@router.post("/github/webhook", response_model=schema.ChannelResult)
def webhook(request: Request, data: schema.GitHubEvent):
    return operations.github(request.app.state.runtime, data.model_dump(exclude_unset=True), request.headers)


@router.post("/github/poll", response_model=schema.PollResult)
def poll(request: Request, data: dict) -> dict:
    return operations.poll(request.app.state.runtime)


@router.post("/evaluator/test")
def evaluate(request: Request, data: dict) -> dict:
    return operations.evaluate(request.app.state.runtime, data)


def _advanced(request, response, data=None):
    from .advanced import handle
    response.status_code, result = handle(
        request.app.state.runtime, request.state.loopback and request.state.authorized, data)
    return result


@router.get("/settings/advanced")
def advanced(request: Request, response: Response) -> dict:
    return _advanced(request, response)


@router.post("/settings/advanced")
def save_advanced(request: Request, response: Response, data: dict) -> dict:
    return _advanced(request, response, data)


def _extensions(request, response, data=None):
    from ..extension_catalog import handle
    state = request.app.state
    response.status_code, result = handle(
        state.runtime, request.scope["path"].removeprefix("/api/settings/"),
        local=request.state.loopback and request.state.authorized,
        github=bool(state.access.webhook_secret), data=data, query=query(request))
    return result


@router.get("/settings/extensions")
@router.get("/settings/hooks/history")
def extensions(request: Request, response: Response) -> dict:
    return _extensions(request, response)


@router.post("/settings/plugins")
@router.post("/settings/extensions/check")
@router.post("/settings/hooks")
def change_extensions(request: Request, response: Response, data: dict) -> dict:
    return _extensions(request, response, data)


@router.get("/settings/skills")
def skills(request: Request) -> dict:
    return operations.skills(request.app.state.runtime)


@router.post("/settings/skills")
def manage_skill(request: Request, data: dict) -> dict:
    return operations.settings(request.app.state.runtime, "skills", data)


@router.post("/settings/agent-test")
def test_role(request: Request, data: dict) -> dict:
    return operations.settings(request.app.state.runtime, "agent-test", data)


@router.get("/settings/agent-flows")
def flows(request: Request) -> dict:
    return operations.flows(request.app.state.runtime)


@router.post("/settings/agent-flows")
def save_flows(request: Request, data: dict) -> dict:
    return operations.settings(request.app.state.runtime, "agent-flows", data)


@router.get("/settings/models", response_model=schema.ModelSettings)
def models(request: Request) -> dict:
    from ..model_management import settings
    app = request.app.state.runtime
    return settings(app.budget_dir, app.engine.config)


@router.post("/settings/models", response_model=schema.ModelSettings)
def set_roles(request: Request, data: schema.RoleSettings | schema.GroupSettings):
    return operations.settings(request.app.state.runtime, "models", data.model_dump(exclude_unset=True))


@router.post("/settings/model-library",
             response_model=schema.ModelSettings | schema.FoundModels | schema.Confirmation | schema.CliStatus | schema.CliModels)
def library(request: Request, data: schema.LibraryRequest):
    return operations.settings(request.app.state.runtime, "model-library", data.model_dump(exclude_unset=True))


@router.post("/settings/tokens", response_model=schema.TokenLimit)
def tokens(request: Request, data: schema.TokenLimit):
    return operations.settings(request.app.state.runtime, "tokens", data.model_dump())


@router.post("/settings/executor-mode", response_model=schema.ExecutorMode)
def mode(request: Request, data: schema.ExecutorMode):
    return operations.settings(request.app.state.runtime, "executor-mode", data.model_dump())


@router.get("/memory")
def memories(request: Request) -> dict[str, list[dict]]:
    params = query(request)
    return {"memories": request.app.state.runtime.memory.list(
        status=params.get("status", [None])[0], query=params.get("q", [None])[0])}


@router.post("/memory", responses={201: {"model": dict}})
def remember(request: Request, response: Response, data: dict) -> dict:
    response.status_code, result = operations.remember(request.app.state.runtime, data)
    return result


def register_review(action):
    @router.post("/memory/{entry_id}/" + action, name=f"memory_{action}")
    def review(request: Request, entry_id: str, data: dict) -> dict:
        return getattr(request.app.state.runtime.memory, action)(entry_id)


for review_action in ("approve", "reject", "revoke", "archive", "forget"):
    register_review(review_action)


@router.get("/notifications")
def notifications(request: Request) -> dict[str, list[dict]]:
    status = query(request).get("status", [None])[0]
    return {"notifications": request.app.state.runtime.store.notifications(status=status)}


@router.post("/notifications/dispatch")
def notify(request: Request, data: dict) -> dict:
    return operations.notify(request.app.state.runtime)


@router.post("/notifications/{delivery_id}/retry")
def retry(request: Request, delivery_id: str, data: dict) -> dict:
    app = request.app.state.runtime
    requeued = app.store.requeue_outbound_delivery(delivery_id)
    app.outbox.dispatch_once()
    return requeued


@router.get("/metrics")
async def metrics(request: Request) -> dict:
    runtime, params = request.app.state.runtime, query(request)
    if params.get("scope") in (["database"], ["runtime"]):
        return queries.metrics(runtime, params)
    return await run_in_threadpool(queries.metrics, runtime, params)


@router.get("/metrics/history")
def history(request: Request) -> dict[str, list[dict]]:
    return {"history": request.app.state.runtime.rsi.history()}


@router.post("/metrics/capture", status_code=201)
def capture(request: Request, data: dict) -> dict:
    return request.app.state.runtime.rsi.capture()


@router.get("/rsi/experiments")
def experiments(request: Request) -> dict[str, list[dict]]:
    return {"experiments": request.app.state.runtime.rsi.experiments()}


@router.post("/rsi/experiments", status_code=201)
def experiment(request: Request, data: dict) -> dict:
    return operations.experiment(request.app.state.runtime, data)


@router.post("/rsi/experiments/{experiment_id}/evaluate")
def evaluate_experiment(request: Request, experiment_id: str, data: dict) -> dict:
    return request.app.state.runtime.rsi.evaluate(
        experiment_id, data.get("baseline_metrics"), data.get("variant_metrics"), data.get("notes", ""))
