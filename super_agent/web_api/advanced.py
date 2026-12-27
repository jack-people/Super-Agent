"""Local administrator editing of the startup file. Never accept a path over HTTP."""
from contextlib import nullcontext
from dataclasses import asdict, fields, replace
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import tempfile
from typing import get_args, get_origin, get_type_hints

from ..config import Config, DIRECT_MODEL_SANDBOX_START_POLICIES
from ..domain.errors import SettingsConflict, UserError
from ..infrastructure.process_lock import StateLock
from ..roles import ROLES
from .config_labels import GROUPS

TYPES = get_type_hints(Config)
DEFAULTS = asdict(Config())
LABELS = {key: (group, title) for group, items in GROUPS.items() for key, title in items.items()}
OPTIONS = {
    "executor_mode": ("simulation", "local_process", "agy_cli", "opensandbox", "direct_model"),
    "evaluator_mode": ("rules", "model_gateway"),
    "evaluator_provider": ("openai_compatible", "anthropic", "gemini"),
    "runtime_role": ROLES,
    "memory_background_mode": ("shadow", "active"),
    "memory_background_source": ("journal", "context"),
    "direct_model_sandbox_start": DIRECT_MODEL_SANDBOX_START_POLICIES,
    "opensandbox_network_policy": ("deny_all", "allow_llm_only", "unrestricted"),
    "workspace_mode": ("isolated", "legacy"),
    "dashboard_source": ("manual", "github", "feishu"),
}
# Only values read at admission/observation time, never executor construction options.
TRAFFIC = {key for key in TYPES if key.startswith("http_")} | {"model_failure_threshold", "model_cooldown_seconds"}
INBOX = {"inbox_max_pending", "inbox_client_max_pending", "inbox_project_max_pending"}
MONITOR = {"monitor_error_percent", "monitor_latency_ms", "monitor_queue_age_seconds"}
LIVE = TRAFFIC | INBOX | MONITOR
# May contain embedded credentials, private arguments or arbitrary nested data.
PRIVATE = {"executor_command", "registered_projects", "mcp_servers", "github_api_base",
           "evaluator_endpoint", "executor_endpoint", "opensandbox_domain"}


def _type(key):
    hint = TYPES[key]
    nullable = type(None) in get_args(hint)
    base = get_args(hint)[0] if nullable else hint
    return {tuple: list}.get(get_origin(base), get_origin(base) or base), nullable


def _check(key, value):
    kind, nullable = _type(key)
    if value is None and nullable:
        return
    if type(value) is not kind and not (kind is float and type(value) is int):
        raise UserError(f"{key} 的类型不正确")
    if isinstance(value, str) and "\0" in value:
        raise UserError(f"{key} 含无效字符")
    if key in OPTIONS and value not in OPTIONS[key]:
        raise UserError(f"{key} 的选项无效")


def _encode(values):
    return (json.dumps(values, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")


def _revision(raw):
    return hashlib.sha256(raw).hexdigest()


def _write(path, payload):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class AdvancedSettings:
    def __init__(self, path, startup, role=None, port=None, *, admin=""):
        self.path = Path(path).absolute()
        self.existed = self.path.exists()
        self.startup = startup.copy()
        self.overrides = {k: v for k, v in (("runtime_role", role), ("api_v1_port", port)) if v is not None}
        self.admin = admin

    def _read(self):
        if self.path.is_symlink() or not self.path.name.lower().endswith(".local.json"):
            raise UserError("为保护模板，请用 config.local.json 或 *.local.json 启动服务。")
        if not self.existed and not self.path.exists():
            return {}, _revision(b"")
        raw = self.path.read_bytes()
        values = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
            raise UserError("配置文件结构已变化，请先检查启动文件。")
        return values, _revision(raw)

    def _view(self, app, values, revision):
        rows = []
        for field in fields(Config):
            key = field.name
            group, title = LABELS.get(key, ("其他", key))
            kind, nullable = _type(key)
            default = DEFAULTS[key]
            value = values.get(key, default)
            if key in TRAFFIC:
                active = getattr(app.traffic.config, key)
            elif key in MONITOR:
                active = getattr(app.monitor.cfg, key)
            elif key in INBOX:
                active = getattr(app.engine.config, key)
            else:
                active = self.startup.get(key, default)
            rows.append(dict(key=key, title=title, group=group, kind=kind.__name__, nullable=nullable,
                             options=OPTIONS.get(key), default=default, private=key in PRIVATE,
                             value=None if key in PRIVATE else value, configured=key in values,
                             differs=value != active, override=key in self.overrides, live=key in LIVE))
        return dict(revision=revision, fields=rows, file=self.path.name)

    def edit(self, app, data):
        if data is None:
            return self._view(app, *self._read())
        if (not isinstance(data, dict) or data.keys() != {"revision", "changes"}
                or not isinstance(data["changes"], dict) or not data["changes"]
                or data["changes"].keys() - DEFAULTS.keys()):
            raise UserError("请提交有效的配置项和版本。")
        changes = data["changes"]
        for key, value in changes.items():
            _check(key, value)
        try:
            lock = StateLock(self.path.parent, "." + self.path.name + ".lock")
        except UserError as exc:
            raise SettingsConflict("另一位管理员正在保存，请重新加载。") from exc
        try:
            values, revision = self._read()
            if data["revision"] != revision:
                raise SettingsConflict("文件已更新，请重新加载后核对改动。")
            values.update(changes)
            # Validate exactly the configuration the next start will consume.
            Config(**values)
            if self.overrides:
                Config(**(values | self.overrides))
            payload = _encode(values)
            live = {k: v for k, v in changes.items() if k in LIVE}
            # Prepare every replacement before committing the file. Retain counters,
            # scheduler state and any simulation/real executor selection.
            with app.engine.execution_mode_change() if live.keys() & INBOX else nullcontext():
                traffic = replace(app.traffic.config, **live)
                monitor = replace(app.monitor.cfg, **live)
                if live.keys() & INBOX:
                    configs = {name: replace(cfg, **live) for name, cfg in app._executor_configs.items()}
                if self._read()[1] != revision:
                    raise SettingsConflict("文件已更新，请重新加载后核对改动。")
                _write(self.path, payload)
                self.existed = True
                app.traffic.config = traffic
                app.monitor.cfg = monitor
                if live.keys() & INBOX:
                    app._executor_configs = configs
                    app.engine.config = configs[app.engine.config.executor_mode]
            return self._view(app, values, _revision(payload))
        finally:
            lock.close()


def handle(app, authorized, tokens, data=None):
    editor = getattr(app, "advanced", None)
    if not authorized:
        return 403, {"error": "仅已授权的本机控制台可用。"}
    if not editor or not re.fullmatch(r"[a-zA-Z0-9_-]{24,256}", editor.admin):
        return 403, {"error": "请在启动服务前设置独立的 SUPER_AGENT_ADMIN_TOKEN（24 至 256 位字母、数字、短横线或下划线）。"}
    if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), editor.admin.encode()):
        return 403, {"error": "请核对管理员令牌。"}
    try:
        return 200, editor.edit(app, data)
    except UserError:
        raise
    except OSError:
        raise UserError("无法读写本地配置，请检查文件与目录权限。") from None
    except (ValueError, OverflowError, TypeError, AttributeError, RecursionError):
        raise UserError("配置格式无效，请检查数值、列表和对象结构。") from None
