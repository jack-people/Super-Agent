"""Non-blocking background tool/job runner decoupled from the main conversation turn (Section 4.1)."""
from __future__ import annotations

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
from .executors import ConfiguredProcessExecutor, _terminate_process_tree


class BackgroundJobManager:
    """Manage bounded async background jobs per Thread, streaming output and callbacks via ThreadEventBus."""

    MAX_OUTPUT_LINES = 400
    MAX_OUTPUT_BYTES = 65_536

    def __init__(
        self,
        engine,
        config,
        state_dir: Path,
        event_bus: ThreadEventBus,
        *,
        max_jobs_per_thread: int = 4,
        max_total_jobs: int = 16,
    ):
        self.engine = engine
        self.config = config
        self.state_dir = Path(state_dir).resolve()
        self.event_bus = event_bus
        self.max_jobs_per_thread = max_jobs_per_thread
        self.max_total_jobs = max_total_jobs
        self._lock = threading.Lock()
        self._closing = False
        self._jobs: dict[str, dict[str, Any]] = {}
        self._controls: dict[str, dict[str, Any]] = {}

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(job["status"] == "running" for job in self._jobs.values())

    def _persist_job(self, job_snapshot: dict[str, Any]) -> None:
        if hasattr(self.engine.store, "upsert_background_job"):
            try:
                self.engine.store.upsert_background_job(job_snapshot)
            except Exception:
                pass

    def recover_interrupted(self) -> int:
        if hasattr(self.engine.store, "interrupt_running_background_jobs"):
            try:
                return int(self.engine.store.interrupt_running_background_jobs())
            except Exception:
                return 0
        return 0

    def _snapshot(self, job: dict[str, Any]) -> dict[str, Any]:
        copy = dict(job)
        copy["output_lines"] = list(job["output_lines"])
        copy["command"] = list(job["command"])
        return copy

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
        try:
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
                    return None
                return dict(row)
        except Exception:
            return None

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
        executable = ""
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
            executable = exe
            cmd_list = [exe, *command[1:]]
            mode = "process"

        binding = self._binding_for_task(task_id)
        work_dir = self._resolve_cwd(thread, cwd, binding)
        steps = 3 if simulated_steps is None else int(simulated_steps)
        if not 1 <= steps <= 20:
            raise UserError("simulated_steps must be between 1 and 20")

        job_id = uuid.uuid4().hex
        started_at = now()
        job_label = label.strip() or (Path(cmd_list[0]).name if cmd_list else "background-check")
        job_record: dict[str, Any] = {
            "id": job_id,
            "thread_id": thread_id,
            "task_id": task_id or (tickets[-1]["id"] if tickets else None),
            "project_id": (binding or {}).get("project_id") if binding else None,
            "label": job_label,
            "mode": mode,
            "command": list(command) if command else [],
            "cwd": str(work_dir),
            "status": "running",
            "started_at": started_at,
            "finished_at": None,
            "exit_code": None,
            "output_lines": [],
            "output_bytes": 0,
            "error": None,
        }
        cancel_event = threading.Event()
        control: dict[str, Any] = {"cancel_event": cancel_event, "process": None, "thread": None}

        with self._lock:
            if self._closing:
                raise UserError("job manager is shutting down")
            running = [j for j in self._jobs.values() if j["status"] == "running"]
            if len(running) >= self.max_total_jobs:
                raise UserError("too many active background jobs")
            if sum(1 for j in running if j["thread_id"] == thread_id) >= self.max_jobs_per_thread:
                raise UserError("too many active background jobs for this Thread")
            self._jobs[job_id] = job_record
            self._controls[job_id] = control

        self._persist_job(self._snapshot(job_record))
        self.event_bus.publish(thread_id, "job.started", {
            "job_id": job_id,
            "label": job_label,
            "mode": mode,
            "status": "running",
            "started_at": started_at,
        })

        thread_obj = threading.Thread(
            target=self._run_job,
            args=(job_id, thread, tickets, executable, cmd_list, work_dir, float(timeout), steps, bool(notify_thread)),
            name=f"sa-job-{job_id[:8]}",
            daemon=True,
        )
        control["thread"] = thread_obj
        thread_obj.start()
        return self._snapshot(job_record)

    def _append_output(self, job_id: str, thread_id: str, line: str) -> None:
        cleaned = redact_sensitive_text(line.rstrip("\r\n"), max_chars=500)
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["output_bytes"] += len(cleaned.encode("utf-8", errors="replace"))
            if len(job["output_lines"]) < self.MAX_OUTPUT_LINES:
                job["output_lines"].append(cleaned)
            else:
                job["output_lines"].pop(0)
                job["output_lines"].append(cleaned)
        self.event_bus.publish(thread_id, "job.output", {
            "job_id": job_id,
            "line": cleaned,
        })

    def _finish_job(
        self,
        job_id: str,
        thread: dict[str, Any],
        tickets: list[dict[str, Any]],
        status: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
        notify_thread: bool = True,
    ) -> None:
        finished_at = now()
        thread_id = thread["id"]
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job["status"] != "running":
                return
            if self._controls[job_id]["cancel_event"].is_set():
                status, exit_code, error, notify_thread = "cancelled", None, None, False
            job["status"] = status
            job["finished_at"] = finished_at
            job["exit_code"] = exit_code
            job["error"] = error
            tail_lines = list(job["output_lines"][-12:])
            label = job["label"]
            persisted = self._snapshot(job)

        self._persist_job(persisted)
        event_name = f"job.{status}" if status in ("completed", "failed", "cancelled", "timed_out") else "job.completed"
        self.event_bus.publish(thread_id, event_name, {
            "job_id": job_id,
            "label": label,
            "status": status,
            "exit_code": exit_code,
            "error": error,
            "finished_at": finished_at,
        })

        if notify_thread and status in ("completed", "failed", "timed_out") and not self._closing:
            repo = (tickets[-1].get("repository") if tickets else None) or self.config.repository
            actor = (tickets[-1].get("actor") if tickets else None) or self.config.allowed_actors[0]
            thread_key = thread.get("external_key") or f"thread:{thread_id}"
            tail = "\n".join(tail_lines) if tail_lines else "(no output)"
            summary_msg = (
                f"Background job '{label}' ({job_id[:8]}) finished with status={status}"
                + (f", exit_code={exit_code}" if exit_code is not None else "")
                + (f", error={error}" if error else "")
                + f".\nTail output:\n{tail}"
            )
            try:
                self.engine.receive({
                    "source": "manual",
                    "external_id": f"job-done-{job_id}",
                    "repository": repo,
                    "actor": actor,
                    "kind": "ci",
                    "thread_key": thread_key,
                    "text": summary_msg[:11500],
                    "addressed": False,
                })
            except Exception:
                pass

    def _run_job(
        self,
        job_id: str,
        thread: dict[str, Any],
        tickets: list[dict[str, Any]],
        executable: str,
        cmd_list: list[str],
        work_dir: Path,
        timeout: float,
        steps: int,
        notify_thread: bool,
    ) -> None:
        thread_id = thread["id"]
        control = self._controls[job_id]
        cancel_event: threading.Event = control["cancel_event"]

        if not cmd_list:
            delay = min(0.5, float(getattr(self.config, "step_delay", 0.2)))
            for idx in range(1, steps + 1):
                if cancel_event.wait(delay):
                    self._finish_job(job_id, thread, tickets, "cancelled", notify_thread=False)
                    return
                self._append_output(job_id, thread_id, f"[job step {idx}/{steps}] background check completed")
            self._finish_job(job_id, thread, tickets, "completed", exit_code=0, notify_thread=notify_thread)
            return

        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        started = time.monotonic()
        line_q: queue.Queue[str | None] = queue.Queue()
        process: subprocess.Popen | None = None
        reader: threading.Thread | None = None

        try:
            process = subprocess.Popen(
                cmd_list,
                cwd=str(work_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                env=self._build_env(),
                bufsize=1,
                **popen_kwargs,
            )
            with self._lock:
                control["process"] = process

            # Cancellation can arrive before Popen finishes registering the
            # process handle.  Handle that window explicitly instead of
            # allowing the command to run until its first polling iteration.
            if cancel_event.is_set():
                _terminate_process_tree(process)
                self._finish_job(job_id, thread, tickets, "cancelled", notify_thread=False)
                return

            def _read():
                try:
                    assert process.stdout is not None
                    for line in process.stdout:
                        line_q.put(line)
                except Exception:
                    pass
                finally:
                    line_q.put(None)

            reader = threading.Thread(target=_read, name=f"sa-job-io-{job_id[:8]}", daemon=True)
            reader.start()

            eof = False
            while True:
                if cancel_event.is_set():
                    _terminate_process_tree(process)
                    self._finish_job(job_id, thread, tickets, "cancelled", notify_thread=False)
                    return
                if time.monotonic() - started > timeout:
                    _terminate_process_tree(process)
                    self._finish_job(job_id, thread, tickets, "timed_out", error=f"job timed out after {timeout}s", notify_thread=notify_thread)
                    return
                try:
                    item = line_q.get(timeout=0.1)
                    if item is None:
                        eof = True
                    else:
                        self._append_output(job_id, thread_id, item)
                        with self._lock:
                            obytes = self._jobs[job_id]["output_bytes"]
                        if obytes > self.MAX_OUTPUT_BYTES:
                            _terminate_process_tree(process)
                            self._finish_job(job_id, thread, tickets, "failed", error="job exceeded output limit", notify_thread=notify_thread)
                            return
                except queue.Empty:
                    pass

                if eof and process.poll() is not None:
                    break
                if process.poll() is not None and line_q.empty() and eof:
                    break

            rc = process.returncode
            final_status = "completed" if rc == 0 else "failed"
            self._finish_job(
                job_id,
                thread,
                tickets,
                final_status,
                exit_code=rc,
                error=None if rc == 0 else f"exit code {rc}",
                notify_thread=notify_thread,
            )
        except Exception as exc:
            self._finish_job(
                job_id,
                thread,
                tickets,
                "failed",
                error=f"{type(exc).__name__}: {exc}"[:500],
                notify_thread=notify_thread,
            )
        finally:
            if process is not None:
                if process.poll() is None:
                    _terminate_process_tree(process)
                if reader is not None:
                    reader.join(timeout=2.0)
                try:
                    if process.stdout:
                        process.stdout.close()
                except Exception:
                    pass
            with self._lock:
                control["process"] = None

    def list_jobs(self, *, thread_id: str | None = None) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        if hasattr(self.engine.store, "list_background_jobs"):
            try:
                for row in self.engine.store.list_background_jobs(thread_id=thread_id, limit=100):
                    merged[row["id"]] = row
            except Exception:
                pass
        with self._lock:
            for job in self._jobs.values():
                if thread_id is None or job["thread_id"] == thread_id:
                    merged[job["id"]] = self._snapshot(job)
        items = list(merged.values())
        items.sort(key=lambda j: j["started_at"], reverse=True)
        return items

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return self._snapshot(job)
        if hasattr(self.engine.store, "get_background_job"):
            persisted = self.engine.store.get_background_job(job_id)
            if persisted is not None:
                return persisted
        raise KeyError(job_id)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job["status"] != "running":
                return self._snapshot(job)
            control = self._controls[job_id]
            control["cancel_event"].set()
            # Return the requested terminal state immediately.  The worker
            # remains responsible for process cleanup and durable persistence
            # on its next polling boundary; doing either synchronously here can
            # block the HTTP request on OS process-tree tools or a DB lock.
            response = self._snapshot(job)
            response["status"] = "cancelled"
            response["finished_at"] = now()
            response["exit_code"] = None
            response["error"] = None
            return response

    def close(self) -> None:
        with self._lock:
            self._closing = True
            controls = list(self._controls.values())
        for ctrl in controls:
            ctrl["cancel_event"].set()
            proc = ctrl.get("process")
            if proc is not None and proc.poll() is None:
                _terminate_process_tree(proc)
        for ctrl in controls:
            thread_obj = ctrl.get("thread")
            if thread_obj is not None and thread_obj.is_alive():
                # Process-tree termination on Windows can take several
                # seconds when taskkill is waiting on a descendant.  Give the
                # worker enough time to finish its finally block before the
                # caller removes its temporary workspace.
                thread_obj.join(timeout=8.0)
