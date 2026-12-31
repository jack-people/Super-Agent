"""OpenSandbox container-isolated Execution Adapter.

Runs untrusted or unattended coding tasks inside a Docker/Kubernetes container
managed by an OpenSandbox server, syncing only the isolated Git worktree back
after strict path-traversal and Mandate read-only checks.

Clients (both implement `OpenSandboxClient`):
- `OpenSandboxSdkClient` (default): wraps the official async `opensandbox` SDK.
- `OpenSandboxHttpClient`: legacy urllib client for a custom /v1 REST deployment.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import base64
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Protocol
import urllib.error
import urllib.request

from .. import __version__
from ..domain.clock import now
from .executors import ConfiguredProcessExecutor, SimulatedExecutor
from .workspace_snapshot import safe_relative_posix_path
from .verification_environment import VerificationEnvironments

_USER_AGENT = f"Super-Agent/{__version__}"
_MAX_UPLOAD_FILES = 2000
_MAX_UPLOAD_BYTES = 20_000_000
_WORKSPACE_LIST_DEPTH = 64


class OpenSandboxClient(Protocol):
    def create_sandbox(
        self,
        *,
        image: str,
        timeout_seconds: int | None,
        env: dict[str, str],
        network_policy: str,
    ) -> str:
        ...

    def upload_files(self, sandbox_id: str, files: dict[str, bytes]) -> None:
        ...

    def run_command(self, sandbox_id: str, argv: list[str], cwd: str, timeout: float | None) -> dict[str, Any]:
        ...

    def download_changes(self, sandbox_id: str) -> dict[str, Any]:
        ...

    def delete_sandbox(self, sandbox_id: str) -> None:
        ...


class OpenSandboxHttpClient:
    """Zero-dependency OpenSandbox HTTP REST client using urllib."""

    def __init__(self, domain: str = "http://127.0.0.1:8080", api_key: str = "", timeout: float = 30.0):
        self.domain = domain.rstrip("/")
        self.api_key = api_key
        self.timeout = float(timeout)

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                 timeout: float | None = None, *, wait_forever: bool = False) -> dict[str, Any]:
        url = f"{self.domain}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
            headers["OPEN-SANDBOX-API-KEY"] = self.api_key
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=None if wait_forever else timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                err_body = ""
            finally:
                exc.close()
            raise RuntimeError(f"OpenSandbox HTTP {exc.code} on {method} {path}: {err_body}") from exc

    def create_sandbox(
        self,
        *,
        image: str,
        timeout_seconds: int | None,
        env: dict[str, str],
        network_policy: str,
    ) -> str:
        resp = self._request("POST", "/v1/sandboxes", {
            "image": image,
            "timeout_seconds": timeout_seconds,
            "env": dict(env),
            "network_policy": network_policy,
        })
        sandbox_id = resp.get("id") or resp.get("sandbox_id")
        if not isinstance(sandbox_id, str) or not sandbox_id.strip():
            raise RuntimeError("OpenSandbox create_sandbox did not return a sandbox id")
        return sandbox_id.strip()

    def upload_files(self, sandbox_id: str, files: dict[str, bytes]) -> None:
        encoded = {
            rel: base64.b64encode(content).decode("ascii")
            for rel, content in files.items()
        }
        self._request("POST", f"/v1/sandboxes/{sandbox_id}/files", {"files": encoded})

    def run_command(self, sandbox_id: str, argv: list[str], cwd: str, timeout: float | None) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/sandboxes/{sandbox_id}/commands/run",
            {"argv": argv, "cwd": cwd, "timeout": timeout},
            timeout=None if timeout is None else max(self.timeout, timeout + 5.0),
            wait_forever=timeout is None,
        )

    def download_changes(self, sandbox_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/sandboxes/{sandbox_id}/changes")

    def delete_sandbox(self, sandbox_id: str) -> None:
        self._request("DELETE", f"/v1/sandboxes/{sandbox_id}")


class OpenSandboxSdkClient:
    """Adapter wrapping the official async `opensandbox` Python SDK.

    The SDK is async-only while Super-Agent executors are synchronous. A single
    background event loop (owned by this client) bridges every coroutine call so
    the SDK's httpx connections stay bound to one loop. No new loop is created
    per request.
    """

    _WORKSPACE = "/workspace"
    _WRITE_BATCH = 100

    def __init__(self, domain: str = "http://127.0.0.1:8080", api_key: str = "", timeout: float = 30.0):
        try:
            from opensandbox.config import ConnectionConfig  # type: ignore
            from opensandbox.models.execd import RunCommandOpts  # type: ignore
            from opensandbox.models.filesystem import DirectoryListEntry, WriteEntry  # type: ignore
            from opensandbox.models.sandboxes import NetworkPolicy  # type: ignore
            from opensandbox import Sandbox  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "opensandbox Python SDK is not installed; install it with `pip install opensandbox`"
            ) from exc

        self._Sandbox = Sandbox
        self._RunCommandOpts = RunCommandOpts
        self._WriteEntry = WriteEntry
        self._DirectoryListEntry = DirectoryListEntry
        self._NetworkPolicy = NetworkPolicy
        self.timeout = float(timeout)
        self._conn = ConnectionConfig(domain=domain, api_key=api_key or None)
        self._instances: dict[str, Any] = {}

        self._loop = asyncio.new_event_loop()
        ready = threading.Event()
        self._loop.call_soon(ready.set)
        self._loop_thread = threading.Thread(
            target=self._run_loop, name="opensandbox-sdk-loop", daemon=True
        )
        self._loop_thread.start()
        if not ready.wait(timeout=5):
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=5)
            if not self._loop_thread.is_alive():
                self._loop.close()
            raise RuntimeError("OpenSandbox SDK background loop failed to start")

        self.verification_environments = VerificationEnvironments(self)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro: Any, timeout: float | None = None, *, wait_forever: bool = False) -> Any:
        """Run a coroutine on the persistent background loop and block for its result."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        if wait_forever:
            return future.result()
        return future.result(timeout=timeout if timeout is not None else max(self.timeout, 300.0))

    def _network_policy(self, value: str) -> Any:
        """Map Super-Agent policy strings to the SDK NetworkPolicy model."""
        default_action = "deny" if str(value or "deny_all").strip() in ("deny_all", "deny") else "allow"
        return self._NetworkPolicy(defaultAction=default_action, egress=[])

    def create_sandbox(self, *, image: str, timeout_seconds: int | None, env: dict[str, str], network_policy: str) -> str:
        from datetime import timedelta

        from opensandbox.exceptions.sandbox import SandboxApiException

        try:
            sb = self._call(
                self._Sandbox.create(
                    image=image,
                    timeout=None if timeout_seconds is None else timedelta(seconds=timeout_seconds),
                    env=dict(env),
                    network_policy=self._network_policy(network_policy),
                    connection_config=self._conn,
                ),
                timeout=None if timeout_seconds is None else max(self.timeout, timeout_seconds + 30.0),
            )
        except SandboxApiException as exc:
            if exc.status_code != 500:
                raise
            raise RuntimeError(
                "OpenSandbox 创建沙箱失败（HTTP 500）。请检查服务端日志、Docker 连接和镜像。"
                "创建结果未知，为避免重复创建，未重发请求。"
            ) from exc
        sid = str(getattr(sb, "id", None) or "")
        if not sid:
            raise RuntimeError("OpenSandbox SDK create did not return a sandbox id")
        self._instances[sid] = sb
        return sid

    def upload_files(self, sandbox_id: str, files: dict[str, bytes]) -> None:
        sb = self._instances[sandbox_id]
        entries = [
            self._WriteEntry(path=f"{self._WORKSPACE}/{rel}", data=content)
            for rel, content in files.items()
            if safe_relative_posix_path(rel) is not None
        ]
        for start in range(0, len(entries), self._WRITE_BATCH):
            self._call(sb.files.write_files(entries[start : start + self._WRITE_BATCH]))

    def run_command(self, sandbox_id: str, argv: list[str], cwd: str, timeout: float | None) -> dict[str, Any]:
        from datetime import timedelta

        sb = self._instances[sandbox_id]
        opts = self._RunCommandOpts(
            working_directory=cwd or self._WORKSPACE,
            timeout=None if timeout is None else timedelta(seconds=timeout),
        )
        execution = self._call(
            sb.commands.run(list(argv), opts=opts),
            timeout=None if timeout is None else max(self.timeout, timeout + 30.0),
            wait_forever=timeout is None,
        )
        stdout = "\n".join(str(getattr(x, "text", "") or "") for x in getattr(execution.logs, "stdout", ()))
        stderr = "\n".join(str(getattr(x, "text", "") or "") for x in getattr(execution.logs, "stderr", ()))
        exit_code = int(getattr(execution, "exit_code", 0) or 0)
        return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr}

    def download_changes(self, sandbox_id: str) -> dict[str, Any]:
        """Read back the workspace tree via the SDK data plane.

        The server has no /changes endpoint; enumerate /workspace and read each
        regular file. Binary-safe (read_bytes + base64) and bounded by the same
        file-count/byte limits used on upload.
        """
        sb = self._instances[sandbox_id]
        listing = self._call(
            # An omitted depth lists immediate children on OpenSandbox 1.3.
            sb.files.list_directory(self._DirectoryListEntry(
                path=self._WORKSPACE, depth=_WORKSPACE_LIST_DEPTH,
            ))
        )
        files: dict[str, str] = {}
        total_bytes = 0
        for info in listing or []:
            raw_path = str(getattr(info, "path", "") or "")
            if not raw_path.startswith(self._WORKSPACE + "/"):
                continue
            rel = raw_path[len(self._WORKSPACE) + 1 :]
            safe_rel = safe_relative_posix_path(rel)
            if safe_rel is None or any(part.casefold() == ".git" for part in safe_rel.parts):
                continue
            entry_type = str(getattr(info, "entry_type", "")).lower()
            if entry_type == "directory" and len(safe_rel.parts) >= _WORKSPACE_LIST_DEPTH:
                raise RuntimeError("OpenSandbox workspace exceeds download depth limit")
            if entry_type != "file":
                continue
            data = self._call(sb.files.read_bytes(raw_path))
            if not isinstance(data, (bytes, bytearray)):
                continue
            total_bytes += len(data)
            if total_bytes > _MAX_UPLOAD_BYTES or len(files) >= _MAX_UPLOAD_FILES:
                raise RuntimeError("OpenSandbox workspace exceeds download file or byte limit")
            files[safe_rel.as_posix()] = base64.b64encode(bytes(data)).decode("ascii")
        return {"files": files, "deleted": []}

    def renew_sandbox(self, sandbox_id: str, seconds: int) -> None:
        from datetime import timedelta
        sb = self._instances.get(sandbox_id)
        if sb is not None:
            self._call(sb.renew(timedelta(seconds=seconds)), timeout=self.timeout)

    def delete_sandbox(self, sandbox_id: str) -> None:
        self.verification_environments.release(sandbox_id)
        sb = self._instances.pop(sandbox_id, None)
        if sb is not None:
            self._call(sb.destroy())

    def close(self) -> None:
        """Stop and close the background loop; called when the executor is torn down."""
        self.verification_environments.close()
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop_thread.join(timeout=5)
        if not self._loop.is_closed():
            self._loop.close()


_safe_relative_posix_path = safe_relative_posix_path


class OpenSandboxExecutor(ConfiguredProcessExecutor):
    """Executes coding commands inside an isolated OpenSandbox container, syncing changes to a Git worktree."""

    name = "opensandbox"

    def __init__(self, config, client: OpenSandboxClient | None = None):
        super().__init__(config)
        api_key = os.environ.get(getattr(config, "opensandbox_api_key_env", "OPEN_SANDBOX_API_KEY"), "").strip()
        # Default to the official SDK client. The legacy urllib client speaks a
        # non-existent /v1 REST contract and is retained only for backwards
        # compatibility with custom deployments.
        self.client: OpenSandboxClient = client or OpenSandboxSdkClient(
            domain=getattr(config, "opensandbox_domain", "http://127.0.0.1:8080"),
            api_key=api_key,
            timeout=max(30.0, config.task_timeout or 0),
        )

    def _resolve_executable(self, config):
        # Container command binary lives inside the container image, not necessarily on the Windows host.
        return config.executor_command[0] if config.executor_command else "python"

    def _build_env(self) -> dict[str, str]:
        # Strict container isolation: NEVER pass host PATH/USERPROFILE/APPDATA or ambient tokens;
        # only forward variables explicitly whitelisted in `executor_env_passthrough`.
        allow = set(getattr(self.config, "executor_env_passthrough", ()))
        env = {k: os.environ[k] for k in allow if k in os.environ}
        if Path(self.executable).name == "aider":
            # CLI bookkeeping is runtime state, not a project edit. Keep the
            # defaults outside /workspace, which is synced back and checked
            # against the task's Mandate. Explicit history settings still win.
            env.setdefault("AIDER_INPUT_HISTORY_FILE", "/tmp/super-agent-aider.input.history")
            env.setdefault("AIDER_CHAT_HISTORY_FILE", "/tmp/super-agent-aider.chat.history.md")
        return env

    def _prepare_aider(self, sandbox_id: str, argv: list[str]) -> list[str]:
        """Build a disposable source index without exposing the host Git database."""
        setup = self.client.run_command(
            sandbox_id, ["git", "init", "--quiet"], "/workspace", 30,
        )
        if setup.get("exit_code") != 0:
            raise RuntimeError("Aider sandbox source index initialization failed")
        setup = self.client.run_command(
            sandbox_id, ["git", "add", "--all", "--", "."], "/workspace", 30,
        )
        if setup.get("exit_code") != 0:
            raise RuntimeError("Aider sandbox source indexing failed")
        # --no-git disabled both file discovery and the repository map. All Git
        # state here is container-local and excluded from synchronization.
        argv = [arg for arg in argv if arg not in ("--no-git", "--git")]
        return argv + ["--git", "--no-auto-commits", "--no-dirty-commits", "--no-gitignore"]

    def _aider_context(self, repo_worktree, bundle):
        """Attach bounded, restored source files already approved for this sandbox."""
        paths = subprocess.run(
            [self.git, "-C", str(repo_worktree), "ls-files", "-z", "--modified", "--others", "--exclude-standard"],
            capture_output=True, timeout=15, check=True,
        ).stdout.decode("utf-8", "replace").split("\0")
        selected = []
        remaining = 64000
        for path in sorted(set(paths)):
            content = bundle.get(path)
            if (not content or len(content) > remaining or len(path) > 300 or b"\0" in content
                    or any(ord(c) < 32 for c in path) or not safe_relative_posix_path(path)
                    or Path(path).suffix.lower() not in {".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css",
                                                        ".java", ".rs", ".go", ".cpp", ".c", ".h", ".vue", ".rb"}):
                continue
            selected.append("/workspace/" + path)
            remaining -= len(content)
            if len(selected) == 12:
                break
        return selected

    def _collect_upload_files(self, repo_worktree: Path) -> dict[str, bytes]:
        src_root = repo_worktree.resolve()
        bundle: dict[str, bytes] = {}
        total_bytes = 0
        for root_str, dirs, files in os.walk(src_root, followlinks=False):
            dirs[:] = [d for d in dirs if d.casefold() != ".git" and not (Path(root_str) / d).is_symlink()]
            cur_dir = Path(root_str)
            rel_dir = cur_dir.relative_to(src_root)
            for fname in files:
                src_file = cur_dir / fname
                if fname.casefold() == ".git" or src_file.is_symlink():
                    continue
                if len(bundle) >= _MAX_UPLOAD_FILES:
                    raise RuntimeError(f"worktree exceeds OpenSandbox file limit ({_MAX_UPLOAD_FILES})")
                data = src_file.read_bytes()
                total_bytes += len(data)
                if total_bytes > _MAX_UPLOAD_BYTES:
                    raise RuntimeError(f"worktree exceeds OpenSandbox byte limit ({_MAX_UPLOAD_BYTES})")
                rel_posix = (rel_dir / fname).as_posix()
                bundle[rel_posix] = data
        return bundle

    def _apply_sandbox_changes(self, repo_worktree: Path, changes: dict[str, Any]) -> list[str]:
        dst_root = repo_worktree.resolve()
        rejected: list[str] = []
        files_map = changes.get("files") if isinstance(changes, dict) else {}
        if isinstance(files_map, dict):
            for rel_str, b64_val in files_map.items():
                safe_rel = _safe_relative_posix_path(rel_str)
                if safe_rel is None:
                    rejected.append(str(rel_str))
                    continue
                dst_file = (dst_root / safe_rel).resolve()
                if not dst_file.is_relative_to(dst_root) or dst_file.is_symlink():
                    rejected.append(str(rel_str))
                    continue
                try:
                    raw_bytes = base64.b64decode(b64_val, validate=True) if isinstance(b64_val, str) else b""
                except Exception:
                    rejected.append(str(rel_str))
                    continue
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                dst_file.write_bytes(raw_bytes)

        deleted_list = changes.get("deleted") if isinstance(changes, dict) else []
        if isinstance(deleted_list, list):
            for rel_str in deleted_list:
                safe_rel = _safe_relative_posix_path(rel_str)
                if safe_rel is None:
                    rejected.append(str(rel_str))
                    continue
                dst_file = (dst_root / safe_rel).resolve()
                if not dst_file.is_relative_to(dst_root):
                    rejected.append(str(rel_str))
                    continue
                if dst_file.is_file() and not dst_file.is_symlink():
                    dst_file.unlink()
        return rejected

    def _task_deadline(self) -> float:
        seconds = self.config.task_timeout
        return float("inf") if seconds is None else time.monotonic() + seconds

    def _release_sandbox(self, sandbox_id: str) -> None:
        try:
            from .startup_timing import mark_timing
            mark_timing("release_start")
            self.client.delete_sandbox(sandbox_id)
            mark_timing("sandbox_released")
        except Exception as exc:
            mark_timing("release_failed")
            if self.config.opensandbox_timeout_seconds is None:
                logging.getLogger(__name__).error(
                    "Sandbox %s has no expiry and needs manual cleanup (%s)", sandbox_id, type(exc).__name__
                )

    @contextmanager
    def _command_heartbeat(self, heartbeat):
        # Synchronous SDK calls can outlast the watchdog's heartbeat window.
        done = threading.Event()
        interval = min(10.0, self.config.heartbeat_timeout / 3)
        deadline = self._task_deadline()

        def pulse():
            while not done.wait(interval) and time.monotonic() < deadline:
                try:
                    heartbeat()
                except Exception as exc:
                    logging.getLogger(__name__).warning("Sandbox heartbeat failed (%s)", type(exc).__name__)

        thread = threading.Thread(target=pulse, name="sandbox-command-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        writable = "workspace.write" in self._effective_permissions(task)
        repo_worktree, branch = self._prepare_worktree(task, workspace)
        prompt = self._build_prompt(task, workspace=workspace)
        is_aider = Path(self.executable).name == "aider"
        if is_aider and writable:
            prompt += ("\nImplement the authorized local changes in this invocation. Use the existing sources "
                       "in /workspace. If external publication is unavailable or unspecified, complete the "
                       "local implementation, include run and verification instructions, and leave deployment "
                       "pending. Do not deploy or claim publication.")
        argv = [self.executable] + [
            a.replace("{workspace}", "/workspace")
             .replace("{task_id}", task["id"])
             .replace("{prompt}", prompt)
            for a in self.config.executor_command[1:]
        ]
        env = self._build_env()
        upload_bundle = self._collect_upload_files(repo_worktree)
        image = getattr(self.config, "opensandbox_image", "python:3.12-slim")
        net_policy = getattr(self.config, "opensandbox_network_policy", "deny_all")
        sb_timeout = self.config.opensandbox_timeout_seconds

        sandbox_id = self.client.create_sandbox(
            image=image,
            timeout_seconds=sb_timeout,
            env=env,
            network_policy=net_policy,
        )
        rejected_paths: list[str] = []
        returncode = 1
        stdout = ""
        stderr = ""

        try:
            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            self.client.upload_files(sandbox_id, upload_bundle)
            if is_aider:
                argv = self._prepare_aider(sandbox_id, argv)
                if task.get("resume_required") and writable:
                    argv.extend(self._aider_context(repo_worktree, upload_bundle))
            try:
                heartbeat(output_bytes=64, force_progress=True)
            except TypeError:
                heartbeat()

            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}

            if not task.get("continuation_wave") and getattr(cancelled, "pausing", lambda: False)():
                return {"status": "queued", "result": task.get("result"), "workspace": str(workspace)}
            with self._command_heartbeat(heartbeat):
                cmd_res = self.client.run_command(sandbox_id, argv, "/workspace", self.config.task_timeout)
            returncode = int(cmd_res.get("exit_code", 0) or 0)
            stdout = str(cmd_res.get("stdout") or "")[-self.OUTPUT_LIMIT:]
            stderr = str(cmd_res.get("stderr") or "")[-self.OUTPUT_LIMIT:]

            (workspace / "executor.stdout.log").write_text(stdout, encoding="utf-8", errors="replace")
            (workspace / "executor.stderr.log").write_text(stderr, encoding="utf-8", errors="replace")

            try:
                heartbeat(output_bytes=len(stdout) + len(stderr), force_progress=True)
            except TypeError:
                heartbeat()

            changes = self.client.download_changes(sandbox_id)
            if is_aider:
                # Aider's repository-map cache is disposable runtime state.
                changes["files"] = {
                    key: value for key, value in changes.get("files", {}).items()
                    if not key.startswith(".aider.tags.cache.") or key in upload_bundle
                }
            rejected_paths = self._apply_sandbox_changes(repo_worktree, changes)
        finally:
            self._release_sandbox(sandbox_id)

        git_changes = self._collect_git_changes(repo_worktree)
        if (is_aider and writable and task.get("resume_required") and git_changes["changed_files"]
                and self._collect_upload_files(repo_worktree) == upload_bundle):
            # An inherited dirty worktree alone is not evidence of progress in this round.
            git_changes.update(changed_files=[], diff_stat="", diff_preview="")
        violation = self._enforce_mandate_after_run(task, workspace, repo_worktree, branch, returncode, stdout, stderr, git_changes)
        if violation is not None:
            return violation

        no_implementation = (
            returncode == 0 and is_aider and not git_changes["changed_files"]
            and writable
        )
        completion_error = (
            "Aider 已运行，但本轮没有产生可验收的文件变更。"
            if no_implementation else None
        )
        report = {
            "mode": self.name,
            "task_id": task["id"],
            "attempt": task["attempt"],
            "return_code": returncode,
            "completion_error": completion_error,
            "sandbox_id": sandbox_id,
            "sandbox_image": image,
            "network_policy": net_policy,
            "rejected_paths": rejected_paths,
            "stdout": stdout,
            "stderr": stderr,
            "changed_files": git_changes["changed_files"],
            "diff_stat": git_changes["diff_stat"],
            "diff_preview": git_changes["diff_preview"],
            "worktree": str(repo_worktree),
            "branch": branch,
            "notice": completion_error or "OpenSandbox 执行结果已同步回独立 Git Worktree，请结合日志与差异核验。",
            "generated_at": now(),
        }
        if task.get("continuation_wave"):
            report["continuation_wave"] = int(task["continuation_wave"])
        if task.get("parent_conversation_id"):
            report["parent_conversation_id"] = task["parent_conversation_id"]

        summary = (
            f"OpenSandbox 容器执行完成（变更 {len(git_changes['changed_files'])} 项），已在独立 Git Worktree 等待人工审查。"
            if returncode == 0
            else f"OpenSandbox 容器执行失败（exit={returncode}），请查看执行日志。"
        )
        if completion_error:
            summary = completion_error
        elif returncode == 0 and not git_changes["changed_files"]:
            summary = "OpenSandbox 执行结束，未产生文件变更；请核对执行报告中的分析和检查结果。"
        extra_meta = {
            "worktree": str(repo_worktree),
            "branch": branch,
            "changed_files": git_changes["changed_files"],
            "sandbox_id": sandbox_id,
            "block_reason": "no_file_changes" if no_implementation else None,
        }
        if returncode == 0:
            self._maybe_capture_snapshot(task, repo_worktree, git_changes, report, extra_meta,
                                         include_unchanged=True)
        result = SimulatedExecutor._write_report(
            workspace,
            task,
            report,
            summary,
            extra_meta=extra_meta,
        )
        result["status"] = "blocked" if completion_error else ("ready_for_review" if returncode == 0 else "failed")
        result["error"] = completion_error or (None if returncode == 0 else f"opensandbox exit code {returncode}")
        return result
