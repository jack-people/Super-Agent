"""Allowlisted local model transports and metadata. Never execute user-supplied argv."""
import json
import os
from pathlib import Path
import re
import subprocess

from ..domain.errors import UserError
from . import cli_process, codex_cli


# Stable identifiers are independent of API preset names.
VENDORS = {
    "codex": ("OpenAI · Codex CLI", "codex", "codex login", "https://developers.openai.com/codex/cli/"),
    "agy": ("Google · Antigravity CLI（反重力）", "agy", "agy", "https://antigravity.google/docs/cli/"),
    "claude": ("Anthropic · Claude Code", "claude", "claude", "https://code.claude.com/docs/en/quickstart"),
    "copilot": ("GitHub · Copilot CLI", "copilot", "copilot", "https://docs.github.com/en/copilot/how-tos/copilot-cli"),
    "qwen": ("阿里 · Qwen Code", "qwen", "qwen", "https://qwenlm.github.io/qwen-code-docs/"),
    "kimi": ("月之暗面 · Kimi Code CLI", "kimi", "kimi", "https://www.kimi.com/code/docs/"),
    "gemini": ("Google · Gemini CLI", "gemini", "gemini", "https://geminicli.com/docs/"),
    "acp": ("自定义 · ACP CLI", "", "", "https://agentclientprotocol.com/protocol/v1/session-config-options"),
}
EFFORTS = {
    "codex": ["low", "medium", "high", "xhigh"],
    "agy": ["none", "low", "medium", "high", "xhigh", "max"],
    "claude": ["low", "medium", "high", "max"],
}
_NODE_ENTRY = {
    "gemini": "@google/gemini-cli/dist/index.js", "qwen": "@qwen-code/qwen-code/cli.js",
    "claude": "@anthropic-ai/claude-code/cli.js", "copilot": "@github/copilot/index.js",
}
_ERRORS = (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError,
           RecursionError, subprocess.SubprocessError)


def command(key):
    if key not in VENDORS:
        raise UserError("未知 CLI 类型。")
    if key == "codex":
        binary = codex_cli.executable()
        return [binary] if binary else []
    if key == "acp":
        target = Path(os.environ.get("SUPER_AGENT_ACP_EXECUTABLE", ""))
        if (target.is_absolute() and target.is_file() and os.access(target, os.X_OK)
                and (os.name != "nt" or target.suffix.lower() == ".exe")):
            return [str(target)]
        return []
    name = VENDORS[key][1]
    paths = [Path(d) for d in os.get_exec_path() if os.path.isabs(d)]
    if os.name == "nt":
        paths.extend(Path(os.environ[k]) / sub for k, sub in (
            ("LOCALAPPDATA", "agy/bin"), ("USERPROFILE", ".local/bin"), ("APPDATA", "npm"))
                     if os.path.isabs(os.environ.get(k, "")))
    else:
        paths.append(Path.home() / ".local/bin")
    for folder in paths:
        binary = folder / (name + ".exe" if os.name == "nt" else name)
        if binary.is_file() and os.access(binary, os.X_OK) and folder.name.lower() != "copilot-shim":
            return [str(binary)]
    # Do not pass task inputs through .cmd, .ps1 or a shell.
    if os.name == "nt" and key in _NODE_ENTRY:
        node = next((p / "node.exe" for p in paths if (p / "node.exe").is_file()), None)
        for folder in paths:
            script = folder / "node_modules" / _NODE_ENTRY[key]
            if node and script.is_file():
                return [str(node), str(script)]
    return []


def inventory():
    return [dict(id=k, name=name, command=exe, login=login, docs=docs, installed=bool(command(k)),
                 efforts=EFFORTS.get(k, []), discovery=True)
            for k, (name, exe, login, docs) in VENDORS.items()]


def failure(stderr):
    lower = stderr.lower()
    if any(v in lower for v in ("sign in", "not logged", "login required", "authentication required", "401")):
        return "CLI 尚未登录或登录已过期，请在服务账号下完成登录。"
    if any(v in lower for v in ("unknown flag", "unknown option", "unrecognized", "not defined")):
        return "当前 CLI 版本不支持所需参数，请检查版本。"
    if any(v in lower for v in ("forbidden", "403", "model not found", "invalid model")):
        return "模型不存在或当前账号没有访问权限。"
    if any(v in lower for v in ("timeout", "connection", "network", "dial tcp")):
        return "CLI 无法连接服务，请检查网络。"
    return "CLI 请求失败，请检查版本、登录状态和模型权限。"


def inspect(key):
    argv = command(key)
    state = dict(installed=bool(argv), login_state="unknown", version="")
    if not argv or key == "acp":
        return state
    try:
        code, out, err = cli_process.run(argv + ["--version"], codex=key == "codex")
        version = re.search(r"(?<!\d)\d+\.\d+\.\d+(?:[-.][a-zA-Z0-9.]+)?", out[:250])
        if code == 0 and version:
            state["version"] = version[0][:48]
        status = {"codex": ["login", "status"], "claude": ["auth", "status"]}.get(key)
        if key == "agy":
            _, help_text, _ = cli_process.run(argv + ["--help"])
            if re.search(r"(?m)^\s*login\s", help_text):
                _, detail, _ = cli_process.run(argv + ["help", "login"])
                if "--status" in detail:
                    status = ["login", "--status"]
        if status:
            rc, _, _ = cli_process.run(argv + status, codex=key == "codex")
            state["login_state"] = {0: "yes", 1: "no"}.get(rc, "unknown")
    except _ERRORS:
        raise UserError("CLI 检测失败，请检查执行权限和版本。") from None
    return state


def _agy_ids(raw):
    raw = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    if raw.lstrip().startswith(("[", "{")):
        data = json.loads(raw)
        rows = data if isinstance(data, list) else data["models"]
        return [r.get("id") or r.get("slug") or r.get("model") if isinstance(r, dict) else r for r in rows]
    result = []
    for line in raw.splitlines():
        # Match IDs, never construct slugs by guessing from display labels.
        values = re.findall(r"(?<![\w./-])(?:gemini|claude|gpt|antigravity|grok|qwen|deepseek|kimi|oai)-[a-z0-9_.-]+", line)
        if values:
            result.extend(values)
        else:
            match = re.search(r"(?:--model\s+|(?:[Ii][Dd]|[Ss]lug):\s*)([\w./:-]+)", line)
            if match:
                result.append(match[1])
    return result


def _advertised_models(argv):
    """Only attempt a directory command explicitly advertised by this installed CLI."""
    code, help_text, err = cli_process.run(argv + ["--help"])
    if code:
        raise UserError(failure(err))
    help_text += "\n" + err
    if re.search(r"(?m)^\s*--list-models\b", help_text):
        args = ["--list-models"]
    elif re.search(r"(?im)^\s*models\s+(?:list|show|display)\b", help_text):
        args = ["models"]
    else:
        return []
    rc, raw, err = cli_process.run(argv + args, timeout=16)
    if rc:
        raise UserError(failure(err + raw))
    return _agy_ids(raw)


def discover(key):
    from ..model_library import valid_model
    argv = command(key)
    if not argv:
        raise UserError("服务端未检测到此 CLI，请检查安装位置和服务账号。")
    try:
        if key == "codex":
            rows = cli_process.rpc(argv + ["app-server", "--listen", "stdio://"], codex=True)
            names = [v.get("model") or v.get("id") for v in rows]
        elif key == "agy":
            rc, out, err = cli_process.run(argv + ["models"], timeout=18)
            if rc:
                raise UserError(failure(err + out))
            names = _agy_ids(out)
        elif key == "acp":
            names = cli_process.rpc(argv)
        else:
            names = _advertised_models(argv)
            if not names:
                return dict(models=[], source="manual", notice="当前版本没有可读取的模型目录。")
        models = list(dict.fromkeys(v for v in names if valid_model(v)))[:500]
        if not models:
            raise UserError("CLI 未返回可解析的模型 ID，请手动填写。")
        return dict(models=models, source="live", notice="")
    except (_ERRORS + (UserError,)) as exc:
        reason = str(exc) if isinstance(exc, UserError) else "无法解析当前 CLI 的目录。"
        if key == "codex" and (cache := codex_cli.catalog()):
            return dict(models=list(cache), source="cache", notice=reason + " 已显示本地缓存。")
        raise UserError(reason) from None
