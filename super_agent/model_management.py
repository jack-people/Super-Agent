"""Scoped model preferences. A task selects a backend, never a command, endpoint or credential."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import uuid
from types import SimpleNamespace

from . import model_library as library
from . import model_roles as mapping
from .adapters import codex_cli, cli_registry
from .adapters.vendor_cli import VendorClient
from .domain.errors import ModelSettingsConflict, UserError
from .infrastructure.process_lock import StateLock


ROLES = mapping.LABELS
_PROVIDERS = ("deepseek", "codex")
_CURRENT = ContextVar("model_session", default=None)
_DEFAULT = mapping.DEFAULT


def defaults(config):
    evaluator = config.evaluator_model
    worker = config.executor_model or evaluator
    verifier = config.verifier_model or worker
    values = dict.fromkeys(ROLES, evaluator)
    values.update(executor=worker, context_review=worker, planner=config.planner_model or worker,
                  step_verifier=verifier, test_generator=verifier, verifier=verifier,
                  rsi_planner=config.planner_model or worker, experiment_evaluator=verifier)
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
            or re.search(r"(^|[-_/.:])pro($|[-_/.:])", name.casefold())
            or name.casefold() == config.planner_model.strip().casefold()):
        raise UserError("执行书模式下，初始规划模型与执行、验证模型必须分开，后者不可使用 Pro。")


def _check_cli_identity(config, role, provider, model):
    if (config.planner_model and role in ("planner", "executor", "context_review", "step_verifier",
                                        "test_generator", "verifier", "rsi_planner", "experiment_evaluator")
            and provider == "codex" and not model):
        raise UserError("执行书模式下请填写明确的 Codex 模型 ID，以核对规划隔离。")


def _validate_choice(choice, profiles, *, inherit=False):
    if not isinstance(choice, dict) or choice.keys() != _DEFAULT.keys():
        raise UserError("请提供模型来源和模型名称。")
    selected = choice["provider"]
    if not isinstance(selected, str) or (selected not in _PROVIDERS and not (
            inherit and selected == "inherit") and not profiles.get(selected, {}).get("enabled")):
        raise UserError("模型不可用。停用或删除前，请先修改引用该模型的环节并保存。")
    for provider in _PROVIDERS:
        name = choice[provider]
        if name != "" and not library.valid_model(name):
            raise UserError("模型名只能填写模型 ID，不能填写网址、密钥或命令。")


def validate_roles(roles, config, profiles=None):
    profiles = profiles or {}
    if not isinstance(roles, dict) or roles.keys() - ROLES.keys():
        raise UserError("模型配置包含未知环节。")
    for role, choice in roles.items():
        _validate_choice(choice, profiles, inherit=role == "context_review")
    if config.planner_model:
        for role in ("executor", "context_review", "step_verifier", "test_generator", "verifier", "experiment_evaluator"):
            spec = roles.get(role, _DEFAULT)
            for provider in (*_PROVIDERS, spec["provider"]) if role == "executor" else [spec["provider"]]:
                if provider != "inherit":
                    _check_separation(config, roles, profiles, _name(spec, provider, role, profiles, config))
    return roles


def _resolve(groups, config, profiles):
    mapping.check_shape(groups)
    # A hidden default must not retain an invalid profile or bypass planning isolation.
    for section in ("core", "special"):
        for spec in groups[section].values():
            _validate_choice(spec, profiles, inherit=section == "special")
    independent = bool(config.planner_model)
    if groups["overrides"]:
        validate_roles(mapping.expand(dict(groups, overrides={}), independent), config, profiles)
    for role, spec in groups["overrides"].items():
        _validate_choice(spec, profiles, inherit=role == "context_review")
    return validate_roles(mapping.expand(groups, independent), config, profiles)


def _load(directory, config, profiles):
    """Read only. A flat file is converted in memory and backed up at first write."""
    raw = None
    if directory is not None:
        try:
            raw = (Path(directory) / "model-settings.json").read_bytes()
            data = json.loads(raw)
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as exc:
            raise UserError("模型设置读取失败，请检查状态目录的 model-settings.json。") from exc
    if raw is None:
        return mapping.new_groups(), None, False, None
    if isinstance(data, dict) and "schema_version" in data:
        if (data.keys() != {"schema_version", "generation", "grouped", "groups"}
                or data["schema_version"] != 2 or type(data["grouped"]) is not bool
                or not isinstance(data["generation"], str) or not re.fullmatch("[0-9a-f]{32}", data["generation"])):
            raise UserError("模型设置版本或格式无效。")
        return data["groups"], data["generation"], data["grouped"], None
    validate_roles(data, config, profiles)
    return mapping.import_flat(data, bool(config.planner_model)), None, False, raw


def read_roles(directory, config, profiles=None):
    profiles = library.read(directory) if profiles is None else profiles
    groups, *_ = _load(directory, config, profiles)
    return _resolve(groups, config, profiles)


def _revision(groups, generation, config, profiles):
    # No credentials, key slots, local paths or client objects in the revision.
    snapshot = [groups, generation, defaults(config), bool(config.planner_model),
                {key: [p["version"], p["enabled"], p["name"], p["window"]] for key, p in profiles.items()}]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def settings(directory, config):
    with library.LOCK:
        profiles = library.read(directory)
        groups, generation, _, _ = _load(directory, config, profiles)
        roles = _resolve(groups, config, profiles)
        catalogue = codex_cli.catalog()
        return dict(roles=roles, groups=groups, schema_version=2, owners=mapping.OWNERS,
                    revision=_revision(groups, generation, config, profiles),
                    independent_planner=bool(config.planner_model),
                    labels=ROLES, defaults=defaults(config), codex_available=bool(codex_cli.executable()),
                    codex_models=list(catalogue), profiles=library.public(profiles),
                    cli_adapters=cli_registry.inventory(), codex_windows=catalogue,
                    per_task=config.executor_mode == "direct_model")


@contextmanager
def _writer(directory):
    with library.LOCK:
        try:
            lock = StateLock(Path(directory), "model-settings.lock")
        except UserError as exc:
            raise ModelSettingsConflict("其他进程正在更新模型，请重新读取设置。") from exc
        try:
            yield
        finally:
            lock.close()


def _check_revision(revision, groups, generation, config, profiles):
    if revision != _revision(groups, generation, config, profiles):
        raise ModelSettingsConflict("模型设置已变化，请重新打开设置后再保存。")


def manage(directory, config, action, data, *, revision=None):
    if action in ("inspect", "refresh"):
        if not isinstance(data, dict) or set(data) != {"adapter_id"} or not isinstance(data["adapter_id"], str):
            raise UserError("请只提供 CLI 类型。")
        return (cli_registry.inspect if action == "inspect" else cli_registry.discover)(data["adapter_id"])
    if action in ("discover", "verify", "verify_plan", "verify_tools", "verify_review"):
        return library.probe(directory, action, data)
    if action not in ("save", "remove"):
        raise UserError("不支持的模型操作。")
    with _writer(directory):
        profiles = library.read(directory)
        groups, generation, _, _ = _load(directory, config, profiles)
        if revision is not None:
            _check_revision(revision, groups, generation, config, profiles)
        def validate_profiles(rows):
            _resolve(groups, config, rows)
            key = data.get("id")
            if not key or rows.get(key, {}).get("enabled"):
                return
            # Read the saved roles under the same settings lock as role edits.
            # Frozen tasks retain their independent provider/version checks.
            from .agent_flows import catalog
            saved = catalog(directory)
            users = {a["id"]: a["name"] for a in saved["agents"] if a["provider"] == key}
            if users:
                flows = [f["name"] for f in saved["flows"] if any(
                    n.get("agent") in users for n in f["nodes"])]
                affected = "，涉及工作流「" + "、".join(flows) + "」" if flows else ""
                raise UserError("模型仍由角色「" + "、".join(users.values()) + "」使用" + affected
                                + "。请先在角色库更换模型并保存，再停用或删除。")

        library.update(directory, profiles, action, data, validate_profiles)
        return settings(directory, config)


def _atomic_write(path, data):
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_settings(directory, config, roles=None, *, groups=None, revision=None):
    with _writer(directory):
        profiles = library.read(directory)
        current_groups, generation, grouped, legacy = _load(directory, config, profiles)
        if revision is not None or groups is not None:
            _check_revision(revision, current_groups, generation, config, profiles)
        if groups is None:
            validate_roles(roles, config, profiles)
            if roles.keys() == ROLES.keys() - {"rsi_planner", "experiment_evaluator"}:
                prior = _resolve(current_groups, config, profiles)
                roles = dict(roles, rsi_planner=prior["rsi_planner"], experiment_evaluator=prior["experiment_evaluator"])
            if roles.keys() != ROLES.keys():
                raise UserError("请提供全部模型环节的配置。")
            before = _resolve(current_groups, config, profiles)
            if roles == before and legacy is None:
                return settings(directory, config)
            if grouped:
                if revision is None:
                    raise ModelSettingsConflict("模型已按角色分组，请刷新页面后携带最新版本保存。")
                # Flat edits affect only the changed operations, preserving all inheritance.
                groups = current_groups
                groups["overrides"].update({k: v for k, v in roles.items() if v != before[k]})
            else:
                groups = mapping.import_flat(roles, bool(config.planner_model))
        elif roles is not None:
            raise UserError("请只提交一种模型设置格式。")
        else:
            grouped = True
        resolved = _resolve(groups, config, profiles)
        for role, spec in resolved.items():
            _check_cli_identity(config, role, spec["provider"], spec["codex"])
        if any(row["provider"] == "codex" or profiles.get(row["provider"], {}).get("kind") == "codex"
               for section in groups.values() for row in section.values()) and not codex_cli.executable():
            raise UserError("当前服务未检测到 Codex CLI，请检查安装和 PATH。")
        for spec in resolved.values():
            profile = profiles.get(spec["provider"])
            if profile and profile["kind"] == "cli" and not cli_registry.command(profile["adapter_id"]):
                raise UserError(f"服务端未检测到 {profile['adapter_id']}，请检查安装和服务账号。")
        path = Path(directory) / "model-settings.json"
        if legacy is not None:
            backup = path.parent / "model-settings.v1" / path.name
            if not backup.exists():
                backup.parent.mkdir(exist_ok=True)
                _atomic_write(backup, legacy)
        document = dict(schema_version=2, generation=uuid.uuid4().hex, grouped=grouped, groups=groups)
        _atomic_write(path, json.dumps(document, sort_keys=True, indent=2).encode())
        return settings(directory, config)


class ModelSession:
    def __init__(self, directory, config, task_id=None, *, cancelled=None, deadline=None, ledger=None):
        self.directory = directory
        from .infrastructure import journal
        scope = journal.current()
        self.ledger = ledger or getattr(scope.store if scope else None, "budget_ledger", None)
        if getattr(config, "postgres_budget_ledger_id", "") and (
                not self.ledger or getattr(self.ledger, "id", "") != config.postgres_budget_ledger_id):
            raise UserError("PostgreSQL model session requires the configured budget ledger")
        self.config = config
        with library.LOCK:
            self.profiles = library.read(directory)
            self.groups, *_ = _load(directory, config, self.profiles)
            self.roles = _resolve(self.groups, config, self.profiles)
        self.task_id = task_id
        self.entries = []
        self.cancelled = cancelled
        self.deadline = deadline

    def follows_worker(self):
        return (not self.config.planner_model and "planner" not in self.groups["overrides"]
                and self.groups["special"]["planner"]["provider"] == "inherit")

    def choose(self, role, override=None):
        if role not in ROLES or (override is not None and role != "executor"):
            raise UserError("未知模型环节或不允许的任务级覆盖。")
        row = self.roles[role]
        if role == "context_review" and row["provider"] == "inherit":
            return self.choose("executor")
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
        _check_cli_identity(self.config, role, provider, name)
        if not name and provider == "deepseek":
            name = defaults(self.config)[role]
        if role == "executor":
            _check_separation(self.config, self.roles, self.profiles, name)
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
        record.journal_provider = provider
        record.budget_ledger = self.ledger
        return record

    def store(self, task_id, entries):
        if self.ledger and task_id and entries:
            self.ledger.record(task_id, entries, self.config)
        elif self.directory and task_id and entries:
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
            client.effort = p["effort"]
        elif p["kind"] == "cli":
            client = VendorClient(p["adapter_id"], p["model"], effort=p["effort"],
                                  max_tokens=cfg.executor_max_tokens if worker else cfg.evaluator_max_tokens,
                                  timeout=cfg.executor_llm_timeout if worker else cfg.evaluator_timeout,
                                  cancelled=self.cancelled, deadline=self.deadline, observe=observe)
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
    if choice is not None:
        if (role != "executor" or not isinstance(choice, dict) or not isinstance(choice.get("model"), str)
                or not isinstance(choice.get("provider"), str)):
            raise UserError("任务固定的执行模型无效。")
        _check_cli_identity(config, role, choice["provider"], choice["model"])
        _check_separation(config, ctx.roles, ctx.profiles, choice["model"])
    else:
        choice = ctx.choose(role)
    is_planner = role == "planner"
    observe = ctx.observer(role, choice["provider"]) if is_planner else None
    if choice["provider"] not in _PROVIDERS:
        return ctx.custom_client(choice, worker=True, observe=observe)
    if choice["provider"] == "codex":
        return ctx.codex(choice["model"], worker=True, observe=observe)
    if original and not getattr(original, "profile_id", None) and not isinstance(original, codex_cli.StructuredCliClient) and (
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
