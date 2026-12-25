"""Scoped model preferences. A task selects a backend, never a command, endpoint or credential."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
from pathlib import Path
import re
import uuid
from types import SimpleNamespace

from . import model_library as library
from .adapters import codex_cli
from .domain.errors import UserError


ROLES = {
    "executor": "任务执行", "planner": "需求分析与规划", "router": "意图路由与直接答复",
    "tool_planner": "路由工具规划", "context_review": "执行上下文整理", "step_verifier": "步骤验证",
    "test_generator": "生成验收用例", "verifier": "交付验收", "summary": "对话摘要",
    "memory": "后台记忆提取", "watchdog": "运行状态检查",
}
_PROVIDERS = ("deepseek", "codex")
_CURRENT = ContextVar("model_session", default=None)
_DEFAULT = {"provider": "deepseek", "deepseek": "", "codex": ""}


def defaults(config):
    evaluator = config.evaluator_model
    worker = config.executor_model or evaluator
    verifier = config.verifier_model or worker
    values = dict.fromkeys(ROLES, evaluator)
    values.update(executor=worker, context_review=worker, planner=config.planner_model or worker,
                  step_verifier=verifier, test_generator=verifier, verifier=verifier)
    return values


def _name(row, provider, role, profiles, config):
    if provider in profiles:
        return profiles[provider]["model"]
    return row[provider] or (defaults(config)[role] if provider == "deepseek" else "")


def _check_separation(config, roles, profiles, name):
    if not config.planner_model:
        return
    planner = roles.get("planner", _DEFAULT)
    selected = _name(planner, planner["provider"], "planner", profiles, config)
    if ((selected and selected.casefold() == name.casefold())
            or re.search(r"(^|[-_/])pro($|[-_/])", name.casefold())
            or name.casefold() == config.planner_model.casefold()):
        raise UserError("执行书模式下，初始规划模型与执行、验证模型必须分开，后者不可使用 Pro。")


def validate_roles(roles, config, profiles=None):
    profiles = profiles or {}
    if not isinstance(roles, dict) or set(roles) - ROLES.keys():
        raise UserError("模型配置包含未知环节。")
    for role, choice in roles.items():
        if not isinstance(choice, dict) or set(choice) != set(_DEFAULT):
            raise UserError("请提供模型来源和模型名称。")
        selected = choice["provider"]
        if not isinstance(selected, str) or (selected not in _PROVIDERS and not (
                role == "context_review" and selected == "inherit") and not profiles.get(selected, {}).get("enabled")):
            raise UserError("模型不可用。停用或删除前，请先修改引用该模型的环节并保存。")
        for provider in _PROVIDERS:
            name = choice[provider]
            if name != "" and not library.valid_model(name):
                raise UserError("模型名只能填写模型 ID，不能填写网址、密钥或命令。")
    if config.planner_model:
        for role in ("executor", "context_review", "step_verifier", "test_generator", "verifier"):
            spec = roles.get(role, _DEFAULT)
            for provider in (*_PROVIDERS, spec["provider"]) if role == "executor" else [spec["provider"]]:
                if provider == "inherit":
                    continue
                _check_separation(config, roles, profiles, _name(spec, provider, role, profiles, config))
    return roles


def read_roles(directory, config, profiles=None):
    if directory is None:
        return {}
    try:
        raw = (Path(directory) / "model-settings.json").read_text(encoding="utf-8")
        return validate_roles(json.loads(raw), config, library.read(directory) if profiles is None else profiles)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise UserError("模型设置读取失败，请检查状态目录的 model-settings.json。") from exc


def settings(directory, config):
    with library.LOCK:
        profiles = library.read(directory)
        roles = read_roles(directory, config, profiles)
    return dict(roles={role: roles.get(role, dict(_DEFAULT, provider="inherit" if role == "context_review"
                                                else "deepseek")) for role in ROLES},
                labels=ROLES, defaults=defaults(config), codex_available=bool(codex_cli.executable()),
                codex_models=list(codex_cli.catalog()), profiles=library.public(profiles),
                per_task=config.executor_mode == "direct_model")


def manage(directory, config, action, data):
    if action in ("discover", "verify"):
        return library.probe(directory, action, data)
    if action not in ("save", "remove"):
        raise UserError("不支持的模型操作。")
    with library.LOCK:
        profiles = library.read(directory)
        roles = read_roles(directory, config, profiles)
        library.update(directory, profiles, action, data, lambda rows: validate_roles(roles, config, rows))
        return settings(directory, config)


def save_settings(directory, config, roles):
    with library.LOCK:
        return _save_roles(directory, config, roles)


def _save_roles(directory, config, roles):
    validate_roles(roles, config, library.read(directory))
    if set(roles) != set(ROLES):
        raise UserError("请提供全部模型环节的配置。")
    if any(row["provider"] == "codex" for row in roles.values()) and not codex_cli.executable():
        raise UserError("当前服务未检测到 Codex CLI，请检查安装和 PATH。")
    path = Path(directory) / "model-settings.json"
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(roles, sort_keys=True, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return settings(directory, config)


class ModelSession:
    def __init__(self, directory, config, task_id=None, *, cancelled=None, deadline=None):
        self.directory = directory
        self.config = config
        with library.LOCK:
            self.profiles = library.read(directory)
            self.roles = read_roles(directory, config, self.profiles)
        self.task_id = task_id
        self.entries = []
        self.cancelled = cancelled
        self.deadline = deadline

    def choose(self, role, override=None):
        row = self.roles.get(role, _DEFAULT)
        provider = override or row["provider"]
        if provider in self.profiles:
            p = self.profiles[provider]
            if not p["enabled"]:
                raise UserError("所选模型已停用，请更换模型。")
            if role == "executor":
                _check_separation(self.config, self.roles, self.profiles, p["model"])
            return dict(provider=provider, model=p["model"], label=p["name"], version=p["version"])
        if provider not in _PROVIDERS:
            raise UserError("未知执行模型来源。")
        name = row[provider]
        if not name and provider == "deepseek":
            name = defaults(self.config)[role]
        return {"provider": provider, "model": name}

    def observer(self, role, provider):
        def record(usage):
            data = usage if isinstance(usage, dict) else {}
            inputs = data.get("prompt_tokens", data.get("input_tokens", data.get("promptTokenCount")))
            outputs = data.get("completion_tokens", data.get("output_tokens", data.get("candidatesTokenCount")))
            if not (type(inputs) is int and 0 <= inputs < 2**53 and type(outputs) is int and 0 <= outputs < 2**53):
                inputs = outputs = None
            from .infrastructure.capture import attempt_id
            entry = (role, provider, inputs, outputs, attempt_id())
            if self.task_id:
                self.store(self.task_id, [entry])
            else:
                self.entries.append(entry)
        record.journal_role = role
        record.journal_task = self.task_id
        return record

    def store(self, task_id, entries):
        if self.directory and task_id and entries:
            from .runtime.worker_budget import record_model_usage
            record_model_usage(Path(self.directory) / "worker-budget.sqlite", task_id, entries, self.config)

    def codex(self, model, *, worker=False, observe=None):
        cfg = self.config
        return codex_cli.CodexClient(model, max_tokens=cfg.executor_max_tokens if worker else cfg.evaluator_max_tokens,
                                     timeout=cfg.executor_llm_timeout if worker else cfg.evaluator_timeout,
                                     cancelled=self.cancelled, deadline=self.deadline, observe=observe)

    def custom_client(self, choice, *, worker=False, observe=None):
        p = self.profiles.get(choice["provider"])
        if (not p or not p["enabled"] or p["version"] != choice.get("version")
                or p["model"] != choice.get("model")):
            raise UserError("任务选用的模型已停用、移除或连接已改变，请重新确认任务。")
        cfg = self.config
        if p["kind"] == "codex":
            client = self.codex(p["model"], worker=worker, observe=observe)
        else:
            url = p["base_url"] + "/chat/completions"
            key = library.read_key(self.directory, p)
            if worker:
                from .runtime.model_worker import OpenAICompatibleChatClient
                client = OpenAICompatibleChatClient(endpoint=url, model=p["model"], api_key=key,
                    max_tokens=cfg.executor_max_tokens, timeout=cfg.executor_llm_timeout)
            else:
                from .adapters.models import HttpJsonModelGateway
                client = HttpJsonModelGateway(SimpleNamespace(evaluator_endpoint=url, evaluator_model=p["model"],
                    evaluator_api_key_env="", evaluator_timeout=cfg.evaluator_timeout,
                    evaluator_max_tokens=cfg.evaluator_max_tokens, evaluator_json_mode=cfg.evaluator_json_mode))
                client.custom_key = key
            client.usage_observer = observe
        client.profile_id = p["id"]
        client.profile_version = p["version"]
        client.profile_window = p["window"]
        return client


@contextmanager
def model_session(directory, config, task_id=None, **options):
    session = ModelSession(directory, config, task_id, **options)
    token = _CURRENT.set(session)
    try:
        yield session
    finally:
        _CURRENT.reset(token)


def current():
    return _CURRENT.get()


def gateway(config, role, factory, *, session=None):
    ctx = session or current()
    if not ctx:
        return factory(config)
    choice = ctx.choose(role)
    observe = ctx.observer(role, choice["provider"])
    if choice["provider"] not in _PROVIDERS:
        return ctx.custom_client(choice, observe=observe)
    if choice["provider"] == "codex":
        return ctx.codex(choice["model"], observe=observe)
    if choice["model"] and choice["model"] != config.evaluator_model:
        config = replace(config, evaluator_model=choice["model"])
    client = factory(config)
    client.usage_observer = observe
    return client


def worker_client(config, role, original, factory, choice=None):
    ctx = current()
    if not ctx:
        return original or factory(config)
    if role == "context_review" and ctx.roles.get(role, {}).get("provider", "inherit") == "inherit":
        return original
    choice = choice or ctx.choose(role)
    is_planner = role == "planner"
    observe = ctx.observer(role, choice["provider"]) if is_planner else None
    if choice["provider"] not in _PROVIDERS:
        return ctx.custom_client(choice, worker=True, observe=observe)
    if choice["provider"] == "codex":
        return ctx.codex(choice["model"], worker=True, observe=observe)
    if original and not getattr(original, "profile_id", None) and not isinstance(original, codex_cli.CodexClient) and (
            choice["model"] == getattr(original, "model", None) or
            (role == "executor" and choice["model"] == (config.executor_model or config.evaluator_model))):
        return original
    # The v1 planner shares the worker endpoint, but cannot change execution permissions.
    client = factory(config)
    if choice["model"]:
        client.model = choice["model"]
    if observe:
        client.usage_observer = observe
    return client
