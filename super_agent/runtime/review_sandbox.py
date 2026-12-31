"""Run reviewed snapshot entries only in short-lived, offline OpenSandbox instances."""
import base64
import json
from pathlib import PurePosixPath
import secrets
from threading import BoundedSemaphore, Lock, Timer

from ..domain.errors import UserError
from .verification_environment import acquire
from .tool_artifacts import ToolArtifacts

# Code and user inputs never become host commands. Only the sandbox's loopback
# HTTP listener is reachable, and redirects and arbitrary headers are not forwarded.
_BRIDGE = r"""
import base64, http.client, json, os, subprocess, sys, time
req = json.loads(base64.b64decode(sys.argv[1]))
if 'argv' in req:
    subprocess.Popen(req['argv'], cwd=req['cwd'], env=dict(os.environ, HOST='127.0.0.1', PORT='8000'),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
for attempt in range(40 if 'argv' in req else 1):
    try:
        conn = http.client.HTTPConnection('127.0.0.1', 8000, timeout=5)
        conn.request(req['method'], req['path'], req['body'].encode(), {'Content-Type':'application/json'})
        response = conn.getresponse()
        body = response.read(262145)
        if len(body) > 262144:
            raise ValueError()
        print(json.dumps({'status':response.status, 'body':body.decode('utf-8')}))
        break
    except ConnectionRefusedError:
        time.sleep(.1)
else:
    raise RuntimeError('No HTTP listener')
"""


def test_dirs(files):
    return sorted({str(PurePosixPath(path).parent) for path in files
                   if PurePosixPath(path).match("test*.py")})


def entries(files):
    return sorted((p for p in files if p.endswith((".html", ".py", ".js"))
                   and not PurePosixPath(p).name.startswith(("test", "__"))),
                  key=lambda p: (PurePosixPath(p).name not in ("index.html", "web.py", "server.py", "app.py"), p))


def static_preview(files, path):
    """Only accepts the web subset screened by ToolArtifacts.entries."""
    if path not in entries(files) or not path.endswith(".html"):
        raise UserError("所选网页未通过交付快照检查。")
    if len(files) > 512 or sum(map(len, files.values())) > 8_000_000:
        raise UserError("网页预览超过 512 个文件或 8 MB 的限制。")
    assets = {name: base64.b64encode(raw).decode("ascii") for name, raw in files.items()
              if not name.lower().endswith(".html")}
    return {"html": files[path].decode("utf-8-sig"), "entry": path, "assets": assets, "session": ""}


class ReviewSandbox:
    def __init__(self):
        self.sessions = {}
        self.lock = Lock()
        self.slots = BoundedSemaphore(3)

    def _start(self, executor, files):
        if executor.name not in ("opensandbox", "direct_model") or not self.slots.acquire(blocking=False):
            raise UserError("需要可用的 OpenSandbox 实例，请先关闭其他预览。")
        client = executor.client
        sid = None
        try:
            sid = acquire(executor.config, client, timeout=330)
            client.upload_files(sid, files)
            return client, sid
        except Exception:
            self._destroy(client, sid)
            raise UserError("无法初始化隔离环境，请检查 OpenSandbox 服务和镜像。") from None

    def _destroy(self, client, sid):
        try:
            if sid:
                client.delete_sandbox(sid)
        except Exception:
            pass  # server-side timeout also reaps disconnected sessions
        finally:
            self.slots.release()

    def tests(self, executor, files):
        dirs = test_dirs(files)
        if not dirs or len(dirs) > 6:
            raise UserError("需要包含 1 至 6 个 Python 测试目录的快照。")
        client, sid = self._start(executor, files)
        try:
            output = []
            code = 0
            for folder in dirs:
                directory = PurePosixPath("/workspace") / folder
                cwd = directory.parent if directory.name == "tests" else directory
                result = client.run_command(sid, ["python", "-m", "unittest", "discover", "-s",
                                                  str(directory), "-p", "test*.py", "-v"], str(cwd), 30)
                code = code or int(result["exit_code"])
                output.append((str(result.get("stdout", "")) + "\n" + str(result.get("stderr", "")))[-8000:])
            return code, "\n".join(output)[-16000:]
        except Exception:
            raise UserError("隔离测试未完成，请检查超时或运行环境。") from None
        finally:
            self._destroy(client, sid)

    @staticmethod
    def _http(client, sid, request):
        payload = base64.b64encode(json.dumps(request, ensure_ascii=False).encode()).decode()
        result = client.run_command(sid, ["python", "-I", "-c", _BRIDGE, payload], "/workspace", 12)
        if result["exit_code"]:
            raise UserError("预览服务未响应。请确认入口能在容器内监听 8000 端口，且依赖已就绪。")
        try:
            data = json.loads(result["stdout"])
            if type(data["status"]) is int and isinstance(data["body"], str) and len(data["body"]) <= 262144:
                return {"status": data["status"], "body": data["body"]}
        except (KeyError, TypeError, ValueError):
            pass
        raise UserError("预览服务响应无效或过大。")

    def start(self, executor, files, path, owner):
        if path not in entries(files):
            raise UserError("请选择快照中的可预览文件。")
        if path.endswith(".html"):
            return static_preview(files, path)
        client, sid = self._start(executor, files)
        try:
            page = self._http(client, sid, dict(ToolArtifacts.entry_command(files, path), method="GET", path="/", body=""))
            if page["status"] != 200:
                raise UserError("预览首页未返回成功状态。")
            key = secrets.token_hex(24)
            timer = Timer(300, self.stop, args=(key, owner))
            timer.daemon = True
            with self.lock:
                self.sessions[key] = (owner, client, sid, timer, Lock())
            timer.start()
            return {"html": page["body"], "session": key}
        except Exception:
            self._destroy(client, sid)
            raise

    def request(self, key, owner, data):
        with self.lock:
            entry = self.sessions.get(key)
        if not entry or entry[0] != owner:
            raise UserError("预览已过期，请重新运行。")
        _, client, sid, _, mutex = entry
        path, method, body = data.get("path"), data.get("method"), data.get("body", "")
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or len(path) > 2048 or any(ord(c) < 32 or c == "\\" for c in path)
                or method not in ("GET", "POST") or not isinstance(body, str) or len(body.encode()) > 24576):
            raise UserError("预览只允许应用内的 GET 和 POST 请求。")
        with mutex:
            return self._http(client, sid, {"method": method, "path": path, "body": body})

    def stop(self, key, owner):
        with self.lock:
            entry = self.sessions.get(key)
            if not entry or entry[0] != owner:
                return
            del self.sessions[key]
        _, client, sid, timer, mutex = entry
        timer.cancel()
        with mutex:
            self._destroy(client, sid)

    def close(self):
        with self.lock:
            sessions = list(self.sessions.items())
        for key, entry in sessions:
            self.stop(key, entry[0])
