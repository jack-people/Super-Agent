"""Read-only task inputs and disposable offline execution for the Verifier."""
import hashlib
import json
import time
from uuid import uuid4

from .. import model_management
from ..application.execution_book import digest
from ..infrastructure import capture
from .acceptance import excerpt
from .contract_runner import _archive
from .verification_environment import acquire, toolkit
from .workspace_snapshot import safe_relative_posix_path


class CleanupError(RuntimeError):
    pass


def shareable(path):
    rel = safe_relative_posix_path(path)
    return bool(rel and rel.as_posix() == path and not any(
        part.startswith(".env") or part in {"config.local.json", "id_rsa", "id_ed25519", ".ssh", ".aws"}
        or part.endswith((".pem", ".key", ".pfx", ".p12")) for part in path.lower().split("/")))


def serial(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def redact(value):
    if isinstance(value, str):
        return excerpt(value, 0)
    if isinstance(value, list):
        return [redact(x) for x in value]
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    return value


def page(text, offset):
    if type(offset) is not int or not 0 <= offset <= len(text):
        raise ValueError("invalid offset")
    return dict(text=text[offset:offset + 12000], length=len(text), offset=offset)


def manifest(files, baseline):
    return {p: "removed" if p not in files else "added" if p not in baseline else
            "unchanged" if files[p] == baseline[p] else "modified"
            for p in sorted(files.keys() | baseline.keys()) if shareable(p)}


class Tools:
    def __init__(self, config, client, files, baseline, authorized, cancelled, identity, version):
        self.config, self.client = config, client
        self.authorized, self.cancelled = authorized, cancelled
        self.files = {p: raw for p, raw in files.items() if shareable(p)}
        self.baseline = {p: raw for p, raw in baseline.items() if shareable(p)}
        self.index = manifest(self.files, self.baseline)
        self.identity, self.version = identity, version
        self.records = {}
        self.session_id = uuid4().hex
        self.deadline = getattr(model_management.current(), "deadline", None)

    def check(self):
        if self.cancelled() or self.deadline is not None and time.monotonic() >= self.deadline:
            raise InterruptedError

    def _run(self, request):
        if not self.authorized:
            raise PermissionError("checks.run unavailable")
        argv = request.get("argv")
        if "python" in request:
            if argv is not None or not isinstance(request["python"], str):
                raise ValueError("supply python source or argv")
            argv = ["python", "-B", "-c", toolkit() + request["python"]]
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and "\0" not in x for x in argv):
            raise ValueError("expected nonempty argv array of strings")
        timeout = request.get("timeout", 90)
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("timeout must be positive seconds")
        extra = request.get("files", {})
        if not isinstance(extra, dict) or any(not shareable(p) or p in self.files or not isinstance(t, str)
                                              for p, t in extra.items()):
            raise ValueError("use new relative paths for temporary text files")
        pictures = request.get("screenshots", [])
        if not isinstance(pictures, list) or any(not isinstance(p, str) or not shareable(p)
                                                 or p in self.files or p in extra for p in pictures):
            raise ValueError("use new relative paths for JPEG screenshots")
        self.check()
        sid = acquire(self.config, self.client)
        try:
            self.check()
            self.client.upload_files(sid, {**self.files, **{p: t.encode() for p, t in extra.items()}})
            self.check()
            if self.deadline is not None:
                timeout = min(timeout, max(1, self.deadline - time.monotonic()))
            response = self.client.run_command(sid, argv, "/workspace", timeout)
            if type(response.get("exit_code")) is not int:
                raise ValueError("missing exit code")
            result = dict(exit_code=response["exit_code"], network_policy="deny_all",
                          image=self.config.opensandbox_image)
            for stream in ("stdout", "stderr"):
                raw = str(response.get(stream) or "")
                result[stream + "_sha256"] = hashlib.sha256(raw.encode()).hexdigest()
                result[stream] = excerpt(raw, 0)
            if pictures:
                self.check()
                images = self.client.download_changes(sid)["files"]
                result["screens"] = {}
                for path in pictures:
                    try:
                        shot = {"screens": {path: images[path]}}
                        _archive(shot)
                        result["screens"].update(shot["screens"])
                    except (KeyError, ValueError, OSError):
                        result["screens"][path] = {"error": "missing or invalid JPEG"}
            return result
        finally:
            try:
                self.client.delete_sandbox(sid)
            except Exception as exc:
                raise CleanupError from exc

    def _dispatch(self, action):
        op = action["op"]
        offset = action.get("offset", 0)
        if op == "list":
            return page(serial(self.index), offset)
        if op == "read":
            path = action["path"]
            source = self.baseline if action.get("baseline") else self.files
            if path not in source:
                raise ValueError("path unavailable")
            data = source[path]
            return dict(page(excerpt(data.decode("utf-8", "replace"), 0), offset),
                        sha256=hashlib.sha256(data).hexdigest())
        if op == "run":
            return self._run(action)
        raise ValueError("unknown operation")

    def perform(self, action):
        self.check()
        ref = "E" + str(1 + sum(k.startswith("E") for k in self.records))
        tool = capture.Tool("verification.run", action, model=False)
        tool.start()
        cleanup = False
        try:
            result = self._dispatch(action)
        except InterruptedError:
            tool.finish({"error": "cancelled"}, "unknown")
            raise
        except Exception as exc:
            cleanup = isinstance(exc, CleanupError)
            result = {"error": type(exc).__name__}
            if isinstance(exc, (ValueError, PermissionError)):
                result["detail"] = excerpt(str(exc), 300)
        tool.finish(result)
        row = dict(id=ref, session=self.session_id, request=redact(action),
                   result=result, snapshot_sha256=self.identity, version=self.version)
        row["digest"] = digest(row)
        self.records[ref] = row
        if cleanup:
            raise CleanupError
        self.check()
        return row
