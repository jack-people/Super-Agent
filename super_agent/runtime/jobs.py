"""Non-blocking background tool/job runner decoupled from the main conversation turn (Section 4.1)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
from typing import Any
import uuid

from ..application.context_builder import redact_sensitive_text
from ..application.event_bus import ThreadEventBus
from ..domain.clock import now
from ..domain.errors import UserError
from ..infrastructure.job_leases import JobLeases, LostJobLease
from ..roles import COORDINATION
from .executors import ConfiguredProcessExecutor, _terminate_process_tree


logger = logging.getLogger(__name__)


class BackgroundJobManager:
    """Manage bounded async background jobs per Thread, streaming output and callbacks via ThreadEventBus."""

    MAX_OUTPUT_BYTES = 65_536

    def __init__(
        self,
        engine,
        config,
        state_dir: Path,
        event_bus: ThreadEventBus,
        *,
        inbox,
        max_jobs_per_thread: int = 4,
        max_total_jobs: int = 16,
    ):
        self.engine = engine
        self.config = config
        self.state_dir = Path(state_dir).resolve()
        self.event_bus = event_bus
        self.max_jobs_per_thread = max_jobs_per_thread
        self.max_total_jobs = max_total_jobs
        self.inbox = inbox
        self.leases = JobLeases(engine.store, config, event_bus)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._controls = {}
        self.thread = None

    def has_active_jobs(self) -> bool:
        with self._lock:
            return bool(self._controls)

    def start(self):
        if self.config.runtime_role not in COORDINATION:
            return
        with self._lock:
            if self.thread or self._stop.is_set():
                return
            self.thread = threading.Thread(target=self._recover_loop, name="sa-job-recovery", daemon=True)
            self.thread.start()

    def _recover_loop(self):
        while not self._stop.is_set():
            try:
                self.recover_interrupted()
                for _ in range(8):
                    if self._stop.is_set() or not self.leases.relay_one(self.inbox):
                        break
                    self.inbox.signal.set()
            except Exception as exc:
                logger.warning("Background job recovery paused (%s)", type(exc).__name__)
            self._stop.wait(min(2, self.config.job_lease_seconds / 3))

    def recover_interrupted(self) -> int:
        if self.config.runtime_role not in COORDINATION:
            return 0
        recovered = 0
        for _ in range(self.max_total_jobs):
            if self._stop.is_set():
                break
            claim = self.leases.claim_expired()
            if not claim:
                break
            lease, job = claim
            if (job["mode"] != "simulation" or job["command"] or not job["total_steps"]
                    or not 0 <= job["completed_steps"] <= job["total_steps"] <= 20):
                # A lost process handle cannot prove whether a command already had side effects.
                self.leases.finish(lease, "needs_review", error="Execution outcome unknown after lease loss")
            elif job["cancel_requested"]:
                self.leases.finish(lease, "cancelled")
            else:
                self._launch(lease, job)
            recovered += 1
        return recovered

    def _allowed_roots(self, binding: dict[str, Any] | None = None) -> list[Path]:
        roots = [(self.state_dir / "workspaces").resolve()]
        if binding and binding.get("repo_root"):
            repo_root = Path(binding["repo_root"]).expanduser().resolve()
            if repo_root.is_dir():
                roots.append(repo_root)
            workspace_ref = str(binding.get("workspace_ref") or "")
            if workspace_ref:
                run_root = Path(workspace_ref).expanduser().resolve().parent.parent
                if run_root.is_dir():
                    roots.append(run_root)
            # A bound job never inherits the global workspace root.
            return roots
        if getattr(self.config, "workspace_mode", "isolated") == "isolated":
            # Unbound background jobs run only in the state-scoped workspaces dir;
            # they must not silently adopt the host/global repository as cwd (T28).
            return roots
        ws_root = (getattr(self.config, "workspace_root", "") or "").strip()
        if ws_root:
            roots.append(Path(ws_root).expanduser().resolve())
        return roots

    def _resolve_cwd(
        self,
        thread: dict[str, Any],
        cwd: str | None,
        binding: dict[str, Any] | None = None,
    ) -> Path:
        allowed = self._allowed_roots(binding)
        if cwd is not None:
            if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
                raise UserError("job cwd must be a valid path string")
            target = Path(cwd).expanduser().resolve()
            if not any(target == root or target.is_relative_to(root) for root in allowed):
                raise UserError("job cwd must stay within authorized workspace roots")
            if not target.exists() or not target.is_dir():
                raise UserError("job cwd directory does not exist")
            return target

        # Bound jobs default to their own scoped run directory, never to a stale
        # Thread last_worktree that could belong to a different project.
        if binding and binding.get("workspace_ref"):
            run = Path(binding["workspace_ref"]).expanduser().resolve()
            run_root = run.parent.parent
            if run_root.exists() and run_root.is_dir():
                return run_root

        last_wt = (thread.get("last_worktree") or "").strip()
        if last_wt and not binding:
            cand = Path(last_wt).resolve()
            if cand.exists() and cand.is_dir() and any(cand == r or cand.is_relative_to(r) for r in allowed):
                return cand

        default_ws = (self.state_dir / "workspaces").resolve()
        default_ws.mkdir(parents=True, exist_ok=True)
        return default_ws

    def _binding_for_task(self, task_id: str | None) -> dict[str, Any] | None:
        """Read a task's trusted execution binding; never derive scope from a path."""
        if not task_id:
            return None
        with self.engine.store.tx(write=False) as db:
            row = db.execute(
                "SELECT b.* FROM execution_bindings b WHERE b.task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            project = db.execute(
                "SELECT status FROM projects WHERE id=?", (row["project_id"],)
            ).fetchone()
            if project is None or project["status"] != "active":
                raise UserError("Background job project is not active")
            return dict(row)

    def _build_env(self) -> dict[str, str]:
        allow = set(ConfiguredProcessExecutor.DEFAULT_ENV_ALLOW)
        allow.update(getattr(self.config, "executor_env_passthrough", ()))
        return {k: os.environ[k] for k in allow if k in os.environ}

    def start_job(
        self,
        thread_id: str,
        *,
        label: str = "",
        command: list[str] | tuple[str, ...] = (),
        cwd: str | None = None,
        timeout: float = 60.0,
        simulated_steps: int | None = None,
        notify_thread: bool = True,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        thread_bundle = self.engine.store.thread(thread_id)
        thread = thread_bundle["thread"]
        tickets = thread_bundle.get("tickets") or []

        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= float(timeout) <= 3600:
            raise UserError("job timeout must be between 1 and 3600 seconds")
        if label and (not isinstance(label, str) or len(label) > 200):
            raise UserError("job label must be at most 200 characters")

        cmd_list: list[str] = []
        mode = "simulation"
        if command:
            if getattr(self.config, "executor_mode", "simulation") == "simulation":
                raise UserError("process background jobs require a non-simulation executor_mode")
            if (
                not isinstance(command, (list, tuple))
                or len(command) > 40
                or any(not isinstance(arg, str) or not arg or len(arg) > 2000 or "\x00" in arg for arg in command)
            ):
                raise UserError("job command must be a list of at most 40 non-empty strings")
            exe = shutil.which(command[0]) or (command[0] if Path(command[0]).is_file() else None)
            if not exe:
                raise UserError("job executable was not found")
            cmd_list = [exe, *command[1:]]
            mode = "process"

        latest = tickets[-1] if tickets else {}
        if task_id and tickets:
            latest = next((ticket for ticket in tickets if ticket["id"] == task_id), None)
            if latest is None:
                raise UserError("Background job task does not belong to this Thread")
        task_id = task_id or latest.get("id")
        binding = self._binding_for_task(task_id)
        work_dir = self._resolve_cwd(thread, cwd, binding)
        steps = 3 if simulated_steps is None else int(simulated_steps)
        if not 1 <= steps <= 20:
            raise UserError("simulated_steps must be between 1 and 20")

        # The durable claim and event must commit before dispatching any command.
        job = {
            "id": uuid.uuid4().hex, "thread_id": thread_id, "task_id": task_id,
            "project_id": (binding or {}).get("project_id"),
            "label": label.strip() or (Path(cmd_list[0]).name if cmd_list else "background-check"),
            "mode": mode, "command": list(command), "cwd": str(work_dir), "started_at": now(),
            "total_steps": steps if not cmd_list else None,
            "callback_actor": latest.get("actor") or self.config.allowed_actors[0],
            "callback_thread": thread.get("external_key") or f"thread:{thread_id}",
            "callback_state": "enabled" if notify_thread else "off",
        }
        with self._lock:
            if self._stop.is_set():
                raise UserError("job manager is shutting down")
            lease, snapshot = self.leases.create(job, self.max_total_jobs, self.max_jobs_per_thread)
            self._launch(lease, snapshot, cmd_list, float(timeout))
        return snapshot

    def _launch(self, lease, job, command=(), timeout=0):
        with self._lock:
            if self._stop.is_set():
                return
            wake = threading.Event()
            thread = threading.Thread(target=self._run_job, args=(lease, job, command, timeout, wake),
                                      name="sa-job-" + lease.job_id[:8], daemon=True)
            self._controls[lease] = (thread, wake)
            try:
                thread.start()
            except BaseException:
                self._controls.pop(lease, None)
                raise

    def _run_job(self, lease, job, command, timeout, wake):
        try:
            if self.leases.heartbeat(lease):
                result = ("cancelled",)
            elif command:
                result = self._process(lease, job["cwd"], command, timeout, wake)
            else:
                result = self._simulate(lease, job, wake)
            if result is not None and self.leases.finish(lease, *result):
                # The committed callback stays pending if this process dies here.
                if not self.thread and self.config.runtime_role in COORDINATION:
                    if self.leases.relay_one(self.inbox):
                        with self._lock:
                            if not self._stop.is_set():
                                self.inbox.wake()
        except LostJobLease:
            pass
        except Exception as exc:
            # Never overwrite uncertain commits. The recovery loop checks the database again.
            logger.warning("Background job stopped before confirmation (%s)", type(exc).__name__)
        finally:
            with self._lock:
                self._controls.pop(lease, None)

    def _simulate(self, lease, job, wake):
        delay = min(0.5, float(self.config.step_delay))
        steps = job["total_steps"]
        for idx in range(job["completed_steps"] + 1, steps + 1):
            wake.wait(delay)
            if self._stop.is_set():
                return None
            if self.leases.heartbeat(lease):
                return ("cancelled",)
            line = f"[job step {idx}/{steps}] background check completed"
            if self.leases.output(lease, line, idx) is None:
                return ("cancelled",)
        return "completed", 0

    @staticmethod
    def _stop_process(process, status, error=None):
        _terminate_process_tree(process)
        if process.poll() is None:
            return "needs_review", None, "Process exit not confirmed"
        return status, None, error

    def _process(self, lease, cwd, command, timeout, wake):
        kwargs = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                  if os.name == "nt" else {"start_new_session": True})
        started = time.monotonic()
        if self._stop.is_set():
            return "interrupted", None, "Stopped before process launch"
        try:
            process = subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                shell=False, env=self._build_env(), bufsize=1, **kwargs)
        except OSError as exc:
            return "failed", None, type(exc).__name__
        lines = queue.Queue(maxsize=128)
        done = threading.Event()

        def put(item):
            while not done.is_set():
                try:
                    lines.put(item, timeout=0.1)
                    return
                except queue.Full:
                    pass

        def read():
            try:
                with process.stdout as stream:
                    for line in iter(lambda: stream.readline(4096), ""):
                        if done.is_set():
                            break
                        put(line)
            finally:
                put(None)

        reader = threading.Thread(target=read, daemon=True, name="sa-job-io-" + lease.job_id[:8])
        try:
            reader.start()
            eof = False
            next_check = started
            while True:
                if self._stop.is_set():
                    return self._stop_process(process, "interrupted", "Host shutdown")
                if wake.is_set() or time.monotonic() >= next_check:
                    wake.clear()
                    if self.leases.heartbeat(lease):
                        return self._stop_process(process, "cancelled")
                    next_check = time.monotonic() + min(1, self.config.job_lease_seconds / 3)
                if time.monotonic() - started > timeout:
                    return self._stop_process(process, "timed_out", f"job timed out after {timeout}s")
                try:
                    item = lines.get(timeout=0.1)
                    if item is None:
                        eof = True
                    else:
                        line = redact_sensitive_text(item.rstrip("\r\n"), max_chars=500)
                        size = self.leases.output(lease, line)
                        if size is None:
                            return self._stop_process(process, "cancelled")
                        if size > self.MAX_OUTPUT_BYTES:
                            return self._stop_process(process, "failed", "job exceeded output limit")
                except queue.Empty:
                    pass
                if eof and process.poll() is not None:
                    rc = process.returncode
                    return ("completed", 0) if rc == 0 else ("failed", rc, f"exit code {rc}")
        finally:
            done.set()
            if process.poll() is None:
                _terminate_process_tree(process)
            if reader.is_alive():
                reader.join(timeout=1)

    def list_jobs(self, *, thread_id: str | None = None) -> list[dict[str, Any]]:
        return self.engine.store.list_background_jobs(thread_id=thread_id, limit=100)

    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self.engine.store.get_background_job(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.leases.cancel(job_id)
        with self._lock:
            for lease, (_, wake) in self._controls.items():
                if lease.job_id == job_id:
                    wake.set()
        return job

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            controls = list(self._controls.values())
        for _, wake in controls:
            wake.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=3)
        for thread, _ in controls:
            thread.join(timeout=8)
