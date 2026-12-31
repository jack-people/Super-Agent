"""Bounded, one-shot CLI processes. Commands are selected exclusively by the service."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Queue, Empty
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread
import time

from ..domain.errors import UserError

_LIMIT = 16 * 1024 * 1024


def environment():
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "HOME",
               "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "PATHEXT", "COMSPEC",
               "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "LANG", "LC_ALL",
               "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(NO_COLOR="1", TERM="dumb")
    return env


def check(end, cancelled):
    if cancelled and cancelled():
        raise UserError("CLI 请求已取消。")
    if time.monotonic() >= end:
        raise UserError("CLI 请求超时，请检查登录、网络或版本。")


@contextmanager
def process(argv, directory, stdin, stdout, stderr, *, codex=False):
    from ..runtime.executors import _terminate_process_tree
    env = environment()
    if codex and os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    proc = subprocess.Popen(argv, cwd=directory, env=env, shell=False, stdin=stdin, stdout=stdout,
                            stderr=stderr, start_new_session=os.name != "nt",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        yield proc
    finally:
        if proc.poll() is None:
            _terminate_process_tree(proc)
            proc.wait(timeout=4)
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()


def run(argv, body=b"", *, timeout=8, cancelled=None, codex=False, files=None):
    end = time.monotonic() + timeout
    check(end, cancelled)
    with TemporaryDirectory(ignore_cleanup_errors=True) as folder, TemporaryFile() as prompt, \
            TemporaryFile() as out, TemporaryFile() as err:
        for name, content in (files or {}).items():
            target = Path(folder, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        prompt.write(body)
        prompt.seek(0)
        with process(argv, folder, prompt, out, err, codex=codex) as proc:
            while True:
                check(end, cancelled)
                code = proc.poll()
                if sum(os.fstat(s.fileno()).st_size for s in (out, err)) > _LIMIT:
                    raise UserError("CLI 输出超过限制。")
                if code is not None:
                    break
                try:
                    proc.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    pass
            out.seek(0)
            err.seek(0)
            return code, out.read().decode("utf-8", "replace"), err.read().decode("utf-8", "replace")


def rpc(argv, *, codex=False, model=None, prompt=None, timeout=14, cancelled=None):
    """Codex app-server or a locally provisioned, tool-free ACP agent over stdio."""
    end = time.monotonic() + timeout
    check(end, cancelled)
    with TemporaryDirectory(ignore_cleanup_errors=True) as folder, process(
            argv, folder, subprocess.PIPE, subprocess.PIPE, subprocess.DEVNULL, codex=codex) as proc:
        events = Queue()
        chunks = []

        def read():
            remaining = _LIMIT
            try:
                for _ in range(10000):
                    raw = proc.stdout.readline(remaining + 1)
                    remaining -= len(raw)
                    if not raw or remaining < 0:
                        break
                    events.put(json.loads(raw))
            except (ValueError, OSError, RecursionError):
                pass
            finally:
                events.put(None)

        Thread(target=read, daemon=True).start()
        index = 0

        def call(method, params, notify=False):
            nonlocal index
            index += 1
            msg = dict(method=method, params=params)
            if not codex:
                msg["jsonrpc"] = "2.0"
            if not notify:
                msg["id"] = index
            packet = (json.dumps(msg, ensure_ascii=False) + "\n").encode()

            def write():
                try:
                    proc.stdin.write(packet)
                    proc.stdin.flush()
                except (OSError, ValueError):
                    events.put(None)

            thread = Thread(target=write, daemon=True)
            thread.start()
            while thread.is_alive():
                check(end, cancelled)
                thread.join(.1)
            while not notify:
                check(end, cancelled)
                try:
                    event = events.get(timeout=.1)
                except Empty:
                    continue
                if not isinstance(event, dict):
                    raise UserError("CLI 未返回完整的协议响应。")
                if "method" in event:
                    if "id" in event:
                        raise UserError("拒绝 CLI 请求的本地权限或操作。")
                    if event["method"] == "session/update":
                        update = event["params"]["update"]
                        if update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
                            raise UserError("角色 CLI 不可直接执行工具。")
                        if update.get("sessionUpdate") == "agent_message_chunk":
                            chunks.append(update["content"]["text"])
                    continue
                if event.get("id") == index:
                    if "error" in event:
                        raise UserError("CLI 协议调用失败，请检查模型、版本和登录状态。")
                    return event["result"]

        if codex:
            call("initialize", {"clientInfo": {"name": "super_agent", "version": "1.0"}})
            call("initialized", {}, True)
            models = []
            cursor = None
            for _ in range(25):
                page = call("model/list", dict(cursor=cursor, limit=50, includeHidden=False))
                models.extend(x for x in page["data"] if not x.get("hidden"))
                cursor = page.get("nextCursor")
                if not cursor:
                    return models
            raise UserError("模型目录分页异常。")
        call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        session = call("session/new", {"cwd": folder, "mcpServers": []})
        sid = session["sessionId"]
        option = next((o for o in session.get("configOptions", []) if o.get("category") == "model"), None)
        if option:
            choices = [v for g in option["options"] for v in g.get("options", [g])]
            models = [v["value"] for v in choices]
        else:
            models = [v["modelId"] for v in session["models"]["availableModels"]]
        if prompt is None:
            return models
        if model not in models:
            raise UserError("ACP 未提供此模型。")
        if option:
            applied = call("session/set_config_option", dict(sessionId=sid, configId=option["id"], value=model))
            if not any(o["id"] == option["id"] and o["currentValue"] == model for o in applied["configOptions"]):
                raise UserError("ACP 未确认模型选择。")
        else:
            call("session/set_model", dict(sessionId=sid, modelId=model))
        chunks.clear()
        result = call("session/prompt", dict(sessionId=sid, prompt=[dict(type="text", text=prompt)]))
        if result["stopReason"] != "end_turn":
            raise UserError("ACP 回复未完成。")
        return "".join(chunks)
