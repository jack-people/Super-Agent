"""A data-only backend for the isolated lab. Never execute model text, commands or candidate code."""
import base64
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..runtime.delivery_review import _PROBE_ARGV
from ..tools.builtin.filesystem import _CHECK_WRITE_TARGET_SCRIPT
from .bundles import BASE, IMAGE, PROBE
from .impact import TARGET
from .policy import require


class DataSandbox:
    def __init__(self):
        self._files = {}

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        require(image == IMAGE and not env and network_policy == "deny_all", "数据实验禁止网络和环境注入")
        sid = uuid4().hex
        self._files[sid] = {}
        return sid

    def upload_files(self, sid, files):
        for path, raw in files.items():
            require(BASE.get(path) == raw if path in BASE else (
                path == TARGET and len(raw) <= 256 or path == "_sa_independent_case.py" and raw == PROBE.encode()),
                "禁止写入未批准的实验文件")
        self._files[sid].update(files)

    def download_changes(self, sid):
        return {"files": {path: base64.b64encode(raw).decode() for path, raw in self._files[sid].items()},
                "deleted": []}

    def run_command(self, sid, argv, cwd, timeout):
        files = self._files[sid]
        if argv[0] in ("python", "python3") and argv[1:] == ["-I", "-S", "-c", _CHECK_WRITE_TARGET_SCRIPT, TARGET]:
            return {"exit_code": 0, "stdout": json.dumps({"ok": True}), "stderr": ""}
        require(argv == _PROBE_ARGV and files.get("_sa_independent_case.py") == PROBE.encode(),
                "禁止执行任意命令或未冻结的测试")
        with TemporaryDirectory(prefix="rsi-check-") as tmp:
            for rel, raw in files.items():
                path = Path(tmp, rel)
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(raw)
            # Import only the built-in test in a fresh isolated interpreter. No model scripts.
            runner = 'import sys;sys.path.append(".")\n' + _PROBE_ARGV[-1]
            result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", runner],
                                    cwd=tmp, capture_output=True, timeout=min(timeout, 15), env={})
            return {"exit_code": result.returncode, "stdout": result.stdout.decode(errors="replace"),
                    "stderr": result.stderr.decode(errors="replace")}

    def delete_sandbox(self, sid):
        self._files.pop(sid, None)


class TemplateWorker:
    """Fixed, offline model transport for the registered configuration edit only."""
    model = "rsi-offline-worker"

    def __init__(self):
        self.sent = False

    def complete(self, messages, tools=None, **kwargs):
        result = dict(content="已提交候选参数，等待独立验收。", finish_reason="stop", tool_calls=[],
                      prompt_tokens=0, completion_tokens=0)
        if not self.sent:
            self.sent = True
            require(any("batching_wait_ms" in str(m) and "TC01" in str(m) for m in messages),
                    "缺少执行书用例")
            result.update(content="", finish_reason="tool_calls",
                          tool_calls=[dict(id="parameter", name="write_file", arguments=json.dumps({
                              "path": TARGET, "content": json.dumps({"batching_wait_ms": 10}) + "\n"}))])
        return result
