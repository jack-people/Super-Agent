"""Local model profiles. Only public metadata and opaque IDs may enter a task."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from threading import RLock
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from .adapters import codex_cli, cli_registry
from .adapters.vendor_cli import VendorClient
from .adapters.models import chat_token_limit_field
from .domain.errors import UserError

LOCK = RLock()
PROFILE_ID = re.compile(r"custom-[0-9a-f]{32}")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,119}")
_FIELDS = {"id", "name", "kind", "base_url", "model", "enabled", "window"}
_CLI_FIELDS = {"adapter_id", "effort"}
_SECRET_FIELDS = {"key", "clear_key"}


def valid_model(value):
    return (isinstance(value, str) and bool(MODEL_ID.fullmatch(value)) and ".." not in value
            and not value.lower().startswith(("sk-", "http:", "https:")))


def base_url(value):
    if (not isinstance(value, str) or not value or len(value) > 500 or not value.isascii()
            or re.search(r"[\s\\?#@\x00-\x1f\x7f]", value)):
        raise UserError("请填写纯 API 地址，不能包含密钥、查询参数或账号。")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise UserError("API 地址或端口无效。") from None
    if (not host or port == 0 or not re.fullmatch(r"[a-zA-Z0-9.:\-]+", host)
            or not re.fullmatch(r"[/a-zA-Z0-9_.-]*", parsed.path) or ".." in parsed.path
            or re.search(r"(?i)(?:^|/)sk-", parsed.path)):
        raise UserError("API 地址无效，请填写服务的 Base URL。")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and host in ("127.0.0.1", "::1", "localhost")):
        raise UserError("远程服务请使用 HTTPS，HTTP 仅支持本机回环地址。")
    return value.rstrip("/").removesuffix("/chat/completions")


def cli_fields(data):
    kind = data.get("kind")
    adapter = data.get("adapter_id", "codex" if kind == "codex" else "")
    effort = data.get("effort", "")
    if (not isinstance(adapter, str) or not isinstance(effort, str)
            or (kind == "api" and (adapter or effort))
            or (kind == "codex" and adapter != "codex")
            or (kind == "cli" and (adapter == "codex" or adapter not in cli_registry.VENDORS))
            or (effort and effort not in cli_registry.EFFORTS.get(adapter, []))):
        raise UserError("CLI 类型或推理强度无效。")
    return dict(adapter_id=adapter, effort=effort)


def _profile(data, *, discovery=False):
    if not isinstance(data, dict) or set(data) - _FIELDS - _SECRET_FIELDS - _CLI_FIELDS:
        raise UserError("自定义模型的字段无效。")
    name, kind, model = data.get("name", ""), data.get("kind"), data.get("model", "")
    if kind not in ("api", "codex", "cli"):
        raise UserError("请选择兼容 API 或 CLI。")
    options = cli_fields(data)
    if not discovery and not valid_model(model):
        raise UserError("请填写有效的模型 ID。")
    if not isinstance(name, str) or len(name) > 60 or not name.isprintable() or re.search(r"(?i)\bsk-|://", name):
        raise UserError("请填写简短的模型显示名，不能包含地址或凭据。")
    if kind == "codex" and (data.get("base_url") or data.get("key") or (data.get("enabled", True) and not codex_cli.executable())):
        raise UserError("Codex 需要本机已安装的 CLI，不能指定网址或 API Key。")
    if kind == "cli":
        if data.get("base_url") or data.get("key"):
            raise UserError("CLI 使用服务账号登录，请勿填写接口地址或密钥。")
        if not cli_registry.command(options["adapter_id"]) and data.get("enabled", True):
            raise UserError("服务端未检测到此 CLI，可先关闭启用开关保存配置。")
    url = base_url(data.get("base_url")) if kind == "api" else ""
    window, enabled = data.get("window", 0), data.get("enabled", True)
    if type(window) is not int or not (window == 0 or 1024 <= window <= 2**31 - 1) or type(enabled) is not bool:
        raise UserError("上下文窗口留空为自动，手动设置时请填写至少 1024 的整数。")
    return dict(kind=kind, name=name.strip() or model, model=model, base_url=url, window=window, enabled=enabled, **options)


def _dpapi(data, *, decrypt=False):
    """Protect keys for the current Windows account, without a separate master key."""
    import ctypes as ct
    from ctypes import wintypes

    class Blob(ct.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ct.c_void_p)]

    source = ct.create_string_buffer(data)
    buf = Blob(len(data), ct.addressof(source))
    result = Blob()
    api = ct.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ct.byref(buf), None, None, None, None, 1, ct.byref(result)):
        raise UserError("无法使用当前 Windows 账户保护或读取密钥，请重新填写。")
    try:
        return ct.string_at(result.data, result.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(result.data))


def _key_path(directory, profile):
    slot = profile["slot"]
    if not re.fullmatch(r"[a-f0-9]{32}", slot):
        raise UserError("模型凭据引用无效。")
    owner = f"{Path(directory).resolve()}\0{profile['id']}\0{profile['base_url']}\0{slot}"
    filename = hashlib.sha256(owner.encode()).hexdigest() + ".key"
    return Path.home() / ".super-agent" / "model-keys" / filename


def _write_key(directory, profile, key):
    path = _key_path(directory, profile)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = key.encode("ascii")
    if os.name == "nt":
        raw = _dpapi(raw)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def read_key(directory, profile):
    if not profile.get("slot"):
        return ""
    try:
        raw = _key_path(directory, profile).read_bytes()
        return (_dpapi(raw, decrypt=True) if os.name == "nt" else raw).decode("ascii")
    except (OSError, ValueError):
        raise UserError("当前服务账户无法读取此模型的密钥，请重新填写。") from None


def read(directory):
    if directory is None:
        return {}
    try:
        rows = json.loads((Path(directory) / "model-library.json").read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError
        profiles = {}
        for p in rows:
            if (not isinstance(p, dict) or set(p) - _CLI_FIELDS != _FIELDS | {"slot", "version"}
                    or not PROFILE_ID.fullmatch(p["id"]) or p["kind"] not in ("api", "codex", "cli")
                    or not valid_model(p["model"]) or type(p["enabled"]) is not bool):
                raise ValueError
            if p["kind"] == "api" and base_url(p["base_url"]) != p["base_url"]:
                raise ValueError
            if p["kind"] != "api" and (p["slot"] or p["base_url"]):
                raise ValueError
            p.update(cli_fields(p))
            profiles[p["id"]] = p
        return profiles
    except FileNotFoundError:
        return {}
    except (KeyError, ValueError, TypeError, OSError):
        raise UserError("读取自定义模型失败，请检查状态目录的 model-library.json。") from None


def public(profiles):
    return [dict({k: p[k] for k in _FIELDS | _CLI_FIELDS}, has_key=bool(p["slot"])) for p in profiles.values()]


def _draft(profiles, data, discovery=False):
    profile = _profile(data, discovery=discovery)
    identifier = data.get("id", "")
    if not isinstance(identifier, str) or (identifier and identifier not in profiles):
        raise UserError("模型已不存在，请刷新设置。")
    old = profiles.get(identifier, {})
    key = data.get("key", "")
    clear = data.get("clear_key", False)
    if (not isinstance(key, str) or not re.fullmatch(r"[!-~]{0,4096}", key)
            or type(clear) is not bool or (key and clear)):
        raise UserError("密钥格式无效，清除密钥时请留空。")
    if key and any(key in profile[field] for field in ("name", "model", "base_url")):
        raise UserError("密钥只能填写在 API Key 输入框中。")
    if profile["kind"] != "api" and old.get("slot") and not clear:
        raise UserError("转换为 CLI 前请明确清除原密钥。")
    slot = old.get("slot", "") if not clear else ""
    if slot and profile["base_url"] != old["base_url"] and not key:
        raise UserError("地址已变化，请重新填写密钥或明确清除原密钥。")
    if key:
        slot = uuid.uuid4().hex
    changed = any(profile[k] != old.get(k) for k in ("kind", "base_url", "model", "adapter_id", "effort"))
    profile.update(id=identifier or "custom-" + uuid.uuid4().hex, slot=slot,
                   version=uuid.uuid4().hex if changed else old["version"])
    return profile, key, old


def _backup(directory):
    """One snapshot before the initial write in the extended model library format."""
    root = Path(directory)
    dest = root / "model-settings.pre-cli"
    if dest.exists():
        return
    snapshot = {name: (root / name).read_text(encoding="utf-8") if (root / name).exists() else None
                for name in ("model-library.json", "model-settings.json")}
    tmp = dest.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def update(directory, profiles, action, data, validate):
    if not isinstance(data, dict):
        raise UserError("请提供模型配置。")
    if action == "remove":
        if (not isinstance(data, dict) or set(data) != {"id"} or not isinstance(data["id"], str)
                or data["id"] not in profiles):
            raise UserError("请选择要删除的自定义模型。")
        old = profiles.pop(data["id"])
        profile, key = {}, ""
    else:
        extra = data.get("additional_models", [])
        if (not isinstance(extra, list) or len(extra) > 63 or not all(valid_model(m) for m in extra)
                or (extra and (data.get("id") or data.get("kind") not in ("cli", "codex")))):
            raise UserError("仅新建 CLI 时可批量添加有效模型。")
        data = {k: v for k, v in data.items() if k != "additional_models"}
        profile, key, old = _draft(profiles, data)
        if any(p["id"] != profile["id"] and p["name"].casefold() == profile["name"].casefold()
               for p in profiles.values()) or profile["name"].casefold() in {"deepseek", "codex"}:
            raise UserError("模型名称已存在，请使用其他显示名。")
        profiles[profile["id"]] = profile
        for model in dict.fromkeys(extra):
            if model == profile["model"]:
                continue
            adapter = profile["adapter_id"]
            if any(p["adapter_id"] == adapter and p["model"] == model and p["effort"] == profile["effort"]
                   for p in profiles.values()):
                raise UserError("批量选择中已有相同的 CLI 模型，请取消已保存的项。")
            name = (adapter + " · " + model)[:60]
            if any(p["name"].casefold() == name.casefold() for p in profiles.values()):
                raise UserError("批量添加的模型名称重复，请单独设置名称。")
            item, _, _ = _draft(profiles, dict(data, model=model, name=name))
            profiles[item["id"]] = item
        if len(profiles) > 64:
            raise UserError("最多保存 64 个模型。")
    validate(profiles)
    _backup(directory)
    path = Path(directory) / "model-library.json"
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(list(profiles.values()), ensure_ascii=False, indent=2), encoding="utf-8")
        if key:
            _write_key(directory, profile, key)
        try:
            tmp.replace(path)
        except OSError:
            if key:
                _key_path(directory, profile).unlink(missing_ok=True)
            raise
        if old.get("slot") and old["slot"] != profile.get("slot"):
            _key_path(directory, old).unlink(missing_ok=True)
    finally:
        tmp.unlink(missing_ok=True)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_request(request, timeout):
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def _cli_check(client, action):
    """One synthetic turn. A suggested action is only checked, never dispatched."""
    if action == "verify":
        return bool(client.complete_text("Reply OK.", "Connection test.", max_tokens=64).strip())
    if action == "verify_plan":
        schema = {"type": "object", "properties": {"plan": {"type": "string"}},
                  "required": ["plan"], "additionalProperties": False}
        reply = client.complete([{"role": "user", "content": "Return a plan containing only the text OK."}],
                                response_schema=schema)
        return json.loads(reply["content"]) == {"plan": "OK"}
    if action == "verify_tools":
        tools = [{"type": "function", "function": {"name": "check_status",
                  "description": "Synthetic test, takes no arguments.",
                  "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]
        reply = client.complete([{"role": "user", "content": "Request check_status once with no arguments."}], tools)
        calls = reply["tool_calls"]
        return len(calls) == 1 and calls[0]["name"] == "check_status" and json.loads(calls[0]["arguments"]) == {}
    if action == "verify_review":
        value = client.complete_text("This is a synthetic operation check. Never execute tools.",
                                     'Return exactly {"op":"report"} as the operation.', verification=True)
        return json.loads(value) == {"op": "report"}
    return False


def probe(directory, action, data):
    """Never send task data or return raw remote responses, URLs or authorization headers."""
    profile, key, old = _draft(read(directory), data, discovery=action == "discover")
    if profile["kind"] in ("codex", "cli"):
        adapter = profile["adapter_id"]
        if action == "discover":
            if adapter == "codex":
                return {"models": list(codex_cli.catalog())}
            return cli_registry.discover(adapter)
        from .runtime.model_worker import ModelWorkerError
        try:
            client = (codex_cli.CodexClient(profile["model"], timeout=40, max_tokens=64)
                      if adapter == "codex" else VendorClient(adapter, profile["model"], timeout=40, max_tokens=64))
            client.effort = profile["effort"]
            passed = _cli_check(client, action)
        except ModelWorkerError as exc:
            # Both CLI transports map child output to fixed diagnostics.
            raise UserError(f"{adapter} 验证失败。{exc}") from None
        except Exception:
            raise UserError(f"{adapter} 验证失败，请检查服务端登录、版本与模型权限。") from None
        if not passed:
            raise UserError("CLI 未通过所选能力检查，请核对模型及版本。")
        return {"ok": True}
    if action not in ("discover", "verify"):
        raise UserError("角色协议检查仅适用于 CLI。")
    if profile["slot"] and not key:
        key = read_key(directory, old)
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    url = profile["base_url"]
    payload = None
    if action == "discover":
        url += "/models"
    else:
        url += "/chat/completions"
        headers["Content-Type"] = "application/json"
        payload = json.dumps({"model": profile["model"], chat_token_limit_field(url): 64,
                              "messages": [{"role": "user", "content": "Reply with OK."}]}).encode()
    try:
        with open_request(Request(url, data=payload, headers=headers), 15) as response:
            raw = response.read(2_097_153)
        if len(raw) > 2_097_152:
            raise ValueError
        result = json.loads(raw)
        if action == "discover":
            names = sorted({r["id"] for r in result["data"] if isinstance(r, dict)
                            and valid_model(r.get("id")) and (not key or key not in r["id"])})
            if not names:
                raise UserError("服务未返回可选模型，请手动填写模型 ID。")
            return {"models": names[:500]}
        reply = result["choices"][0]["message"]["content"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError
        return {"ok": True}
    except HTTPError as exc:
        exc.close()
        raise UserError(f"服务返回 HTTP {exc.code}，请检查地址、密钥和模型权限。") from None
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        raise UserError("连接或响应格式异常，请检查服务地址与接口兼容性。") from None
