"""Execution adapters. Simulation is the default; local process execution is explicit opt-in."""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from ..application.context_builder import (
    BudgetSection,
    ContextBudget,
    estimate_tokens,
    extract_event_excerpt,
    redact_sensitive_text,
    spill_large_context_artifact,
    tokens_to_char_budget,
)
from ..domain.clock import now
from ..domain.errors import UserError
from ..domain.mandates import effective_permission_ceiling, verify_mandate
from .workspace_binding import (
    ensure_no_reparse_components,
    verified_linked_worktree,
    WorkspaceBindingError,
    binding_from_task,
    read_repo_head,
    resolve_task_binding,
    commit_spec,
)
from .delivery_storage import StorageLimit
from .workspace_snapshot import WorkspaceSnapshotIncomplete, WorkspaceSnapshotStore


class WorktreePathError(UserError):
    """A Git worktree path cannot be used safely on this platform."""


# Windows git still relies on MAX_PATH for worktree metadata even when Python
# accepts extended paths. Leave headroom for `.git/worktrees/<id>` and branch
# names; POSIX uses a much larger ceiling.
WORKTREE_PATH_LIMIT = 240 if os.name == "nt" else 3000


def ensure_worktree_paths(*paths: Path | str | None) -> None:
    """Fail with an actionable diagnostic before git sees an unusable path."""
    for raw in paths:
        if raw is None:
            continue
        value = str(raw)
        if len(value) > WORKTREE_PATH_LIMIT:
            raise WorktreePathError(
                "Git worktree path is too long "
                f"({len(value)} characters, limit {WORKTREE_PATH_LIMIT}); "
                "choose a shorter, dedicated workspace root (for example <project>/out) "
                "and retry. No worktree was created."
            )


class WorktreeLockTimeout(RuntimeError):
    """A busy repository can be deferred independently during maintenance."""


@contextmanager
def _worktree_git_lock(source_repo: Path, timeout: float = 120.0, *, maintenance=False):
    """Serialize Git worktree metadata mutations for one source repository.

    Concurrent ``git worktree add`` calls create and prune the same
    ``.git/worktrees/<basename>`` administrative directories. Git can observe a
    half-created ``commondir`` file and fail with ``failed to read
    .git/worktrees/.../commondir``. A per-repository advisory lock removes the
    race while keeping worktree paths unchanged.
    """
    git_dir = source_repo / ".git"
    if git_dir.is_dir():
        lock_path = git_dir / "super-agent-worktree.lock"
    else:
        digest = hashlib.sha256(str(source_repo.resolve()).encode("utf-8")).hexdigest()[:16]
        lock_path = Path(tempfile.gettempdir()) / f"super-agent-worktree-{digest}.lock"
    start = time.monotonic()
    deadline = start + timeout
    handle = None
    locked = False
    try:
        while True:
            try:
                if handle is None:
                    handle = open(lock_path, "a+b")
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                now = time.monotonic()
                if now >= deadline:
                    raise WorktreeLockTimeout(
                        "timed out waiting for git worktree lock on source repository"
                    )
                # Prefer a waiting checkout over another background sweep.
                # After a bounded delay, give maintenance a normal chance to
                # advance even under sustained arrivals. No change to exclusion.
                interval = 0.05 if now - start >= 2 else (0.15 if maintenance else 0.012)
                time.sleep(min(interval, deadline - now))
        yield
    finally:
        if locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        if handle is not None:
            handle.close()


# Session-level failures that are safe to retry once without --resume. Anything
# else (tool side effects, timeouts, budget exhaustion, cancellation) must not be
# blindly replayed; see Phase D T19.
_AGY_SESSION_ERROR_MARKERS = (
    "session not found", "conversation not found", "invalid session",
    "session expired", "conversation expired", "unknown session", "resume failed",
    "no such conversation", "session id", "conversation id", "conversation id not found",
)


def is_safe_agy_session_failure(error: str) -> bool:
    """Return True only for explicit session/conversation-unavailable errors."""
    text = str(error or "").lower()
    return any(marker in text for marker in _AGY_SESSION_ERROR_MARKERS)


def _emit_heartbeat(heartbeat, *, output_bytes: int = 0, force_progress: bool = False) -> None:
    try:
        heartbeat(output_bytes=output_bytes, force_progress=force_progress)
    except TypeError:
        heartbeat()


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Terminate a subprocess and all descendant processes across Windows and POSIX."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        taskkill = shutil.which("taskkill")
        if taskkill:
            try:
                subprocess.run(
                    [taskkill, "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True, text=True, timeout=5, shell=False,
                    encoding="utf-8", errors="replace",
                )
            except subprocess.TimeoutExpired:
                # taskkill can hang while a descendant is exiting.  Fall back
                # to the parent handle instead of propagating the timeout and
                # preventing job cleanup/application shutdown.
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                process.kill()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


class SimulatedExecutor:
    name = "simulation"

    def __init__(self, config):
        self.config = config

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        workspace.mkdir(parents=True, exist_ok=bool(task.get("reuse_existing_workspace")))
        started = time.monotonic()
        stages = (
            "Analyze request (simulation)",
            "Prepare reproduction checklist (simulation)",
            "Prepare review artifact (simulation)",
        )
        def _absorb_live_inbox() -> None:
            if poll_inbox is None:
                return
            live = poll_inbox()
            if live:
                task.setdefault("live_followups", []).extend(live)
                task.setdefault("simulation_stages", []).append(
                    f"Absorbed {len(live)} live follow-up event(s) mid-execution"
                )

        for index, stage in enumerate(stages, start=1):
            if index <= task.get("checkpoint_stage", 0):
                continue
            if stopping.wait(self.config.step_delay):
                return {"status": "queued", "workspace": str(workspace)}
            if cancelled():
                return {"status": "cancelled", "workspace": str(workspace)}
            if getattr(cancelled, "pausing", lambda: False)():
                return {"status": "queued", "stage": index - 1, "workspace": str(workspace)}
            if self.config.task_timeout is not None and time.monotonic() - started > self.config.task_timeout:
                raise TimeoutError("simulation task budget exceeded")
            _emit_heartbeat(heartbeat, output_bytes=index * 64, force_progress=True)
            _absorb_live_inbox()
            # The simulation has no long-running subprocess; this is its progress record.
            task.setdefault("simulation_stages", []).append(stage)
        _absorb_live_inbox()
        report = {
            "mode": "simulation", "task_id": task["id"], "attempt": task["attempt"],
            "repository": task["repository"], "request": task["text"],
            "notice": "未调用模型、未读取或修改目标仓库、未执行测试、未创建 PR。此产物仅验证任务调度闭环，不代表修复完成。",
            "checklist": ["在隔离环境确认复现步骤", "定位相关模块并记录证据", "实施最小修改并运行测试", "由人审查差异与测试证据"],
            "generated_at": now(),
        }
        if task.get("follow_up_events"):
            report["follow_up_count"] = len(task["follow_up_events"])
        if task.get("live_followups"):
            report["live_followups"] = [
                {
                    "seq": ev.get("seq"),
                    "kind": ev.get("kind"),
                    "excerpt": extract_event_excerpt(str(ev.get("payload") or ""), kind=str(ev.get("kind") or "comment"), max_chars=240)["text"],
                }
                for ev in task["live_followups"]
            ]
        if task.get("continuation_wave"):
            report["continuation_wave"] = int(task["continuation_wave"])
        summary = "模拟流程结束，待人工查看；没有实际修复或测试。"
        if task.get("live_followups"):
            summary = f"模拟流程结束（运行中实时吸收了 {len(task['live_followups'])} 条追问），待人工查看。"
        return self._write_report(workspace, task, report, summary)

    @staticmethod
    def _write_report(workspace, task, report, summary, extra_meta: dict | None = None):
        encoded = json.dumps(report, ensure_ascii=False, indent=2)
        target = workspace / "report.json"
        temporary = workspace / "report.json.tmp"
        temporary.write_bytes(encoded.encode("utf-8"))
        from ..infrastructure.execution_lease import publication
        with publication():
            temporary.replace(target)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        meta = {"summary": summary, "artifact": str(target), "sha256": digest, "mode": report["mode"]}
        if extra_meta:
            for key, value in extra_meta.items():
                if value is not None:
                    meta[key] = value
        result = json.dumps(meta, ensure_ascii=False)
        return {"status": "ready_for_review", "result": result, "workspace": str(workspace)}


class ConfiguredProcessExecutor:
    """Explicitly configured external Agent CLI adapter; not an OS security sandbox.

    It creates an isolated Git worktree branch, runs one fixed argv (never through a shell),
    captures bounded output and git diff/status, and leaves changes for human review.
    It never commits, pushes, merges, or deploys. The process still runs under the local
    Windows user's OS account unless wrapped in a separate OS/container sandbox.
    """
    name = "local_process"
    OUTPUT_LIMIT = 32_000
    DIFF_PREVIEW_LIMIT = 16_000
    DEFAULT_ENV_ALLOW = (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
        "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "COMSPEC", "PATHEXT",
        "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    )

    def __init__(self, config):
        self.config = config
        # Optional trusted store for resolving bindings on tasks that were not
        # enriched by the Dispatcher. Never infer scope from a path.
        self.store = None
        self.repo = Path(config.workspace_root).expanduser().resolve()
        if not self.repo.exists() or not self.repo.is_dir():
            raise UserError("workspace_root must point to an existing local Git repository")
        git = shutil.which("git")
        if not git:
            raise UserError("Git was not found on PATH")
        self.git = git
        check = subprocess.run([git, "-C", str(self.repo), "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, timeout=10, shell=False)
        if check.returncode != 0:
            raise UserError("workspace_root is not a Git repository")
        self.executable = self._resolve_executable(config)
        if not self.executable:
            raise UserError("configured executor executable was not found")
        art_dir = (getattr(config, "artifact_store_dir", "") or "").strip()
        self.snapshot_store: WorkspaceSnapshotStore | None = (
            self._snapshots(Path(art_dir), storage_id=config.shared_storage_id
                                   if getattr(config, "cross_node_enabled", False) else "") if art_dir else None
        )

    def _snapshots(self, path, storage_id=""):
        return WorkspaceSnapshotStore(path, storage_id=storage_id,
                                      policies=getattr(self.config, "delivery_storage", {}),
                                      floor_mb=getattr(self.config, "monitor_disk_min_mb", 0))

    def set_snapshot_dir(self, path: Path) -> None:
        self.snapshot_store = self._snapshots(Path(path))

    def _binding(self, task):
        binding = binding_from_task(task, verify=False, git_bin=self.git)
        if binding is not None:
            return binding
        # A project task without an enriched binding must never silently fall back
        # to the global repo. Resolve it from trusted store state when available,
        # otherwise fail closed (T18/T28).
        if not str(task.get("project_id") or "").strip():
            return None
        store = getattr(self, "store", None)
        if store is None:
            raise RuntimeError("workspace binding unavailable for project task")
        try:
            return resolve_task_binding(
                task, store, self.config, git_bin=self.git, persist=False
            )
        except WorkspaceBindingError as exc:
            raise RuntimeError(f"workspace binding unavailable: {exc}") from exc

    def _repo_for(self, task) -> Path:
        """Authoritative source repository for this task, never the process global."""
        binding = self._binding(task)
        if binding is not None:
            return Path(binding.repo_root).expanduser().resolve()
        return self.repo

    def _maybe_capture_snapshot(
        self,
        task,
        repo_worktree: Path,
        git_changes: dict,
        report: dict,
        extra_meta: dict,
        *,
        include_unchanged: bool = False,
    ) -> None:
        if self.snapshot_store is None or not (git_changes.get("changed_files") or
                                               include_unchanged and getattr(self.snapshot_store, "storage_id", "")):
            return
        try:
            binding = self._binding(task)
            snap = self.snapshot_store.capture(
                repo_worktree,
                self.git,
                ticket_id=task["id"],
                attempt=int(task.get("attempt", 1)),
                project_id=binding.project_id if binding else "",
                binding_version=binding.binding_version if binding else 0,
                base_commit=binding.base_commit if binding else "",
                request_id=f"{task['id']}:{task.get('assignment_id') or 'attempt-' + str(task.get('attempt', 0))}",
                include_unchanged=include_unchanged,
            )
            if snap:
                report["snapshot_id"] = snap["snapshot_id"]
                report["snapshot_uri"] = snap["uri"]
                report["snapshot_sha256"] = snap["sha256"]
                extra_meta["snapshot_id"] = snap["snapshot_id"]
                extra_meta["snapshot_uri"] = snap["uri"]
                extra_meta["snapshot_sha256"] = snap["sha256"]
            else:
                report["snapshot_resumable"] = False
                extra_meta["snapshot_resumable"] = False
        except (WorkspaceSnapshotIncomplete, StorageLimit) as exc:
            # Never record a partial bundle as a resumable recovery point.
            report["snapshot_error"] = str(exc)
            report["snapshot_resumable"] = False
            extra_meta["snapshot_error"] = str(exc)
            extra_meta["snapshot_resumable"] = False
        except Exception as exc:
            reason = f"capture_failed:{type(exc).__name__}"
            report["snapshot_error"] = reason
            report["snapshot_resumable"] = False
            extra_meta["snapshot_error"] = reason
            extra_meta["snapshot_resumable"] = False

    def _resolve_executable(self, config):
        cmd0 = config.executor_command[0]
        return shutil.which(cmd0) or (cmd0 if Path(cmd0).is_file() else None)

    def _effective_permissions(self, task) -> tuple[str, ...]:
        mandate = task.get("mandate")
        if isinstance(mandate, dict):
            repo_scope = task.get("repository") or self.config.repository
            check = verify_mandate(mandate, repository=repo_scope, executor_mode=self.config.executor_mode)
            if not check.valid:
                raise UserError(f"Mandate rejected execution: {check.reason}")
            if self.config.executor_mode == "direct_model" and self.config.worker_permissions is not None:
                ceiling = effective_permission_ceiling(self.config)
                return tuple(p for p in check.permissions if p in ceiling)
            return check.permissions
        return effective_permission_ceiling(self.config)

    def _rollback_unauthorized_writes(self, repo_worktree: Path) -> None:
        subprocess.run(
            [self.git, "-C", str(repo_worktree), "checkout", "--", "."],
            capture_output=True, text=True, timeout=15, shell=False,
        )
        subprocess.run(
            [self.git, "-C", str(repo_worktree), "clean", "-fd"],
            capture_output=True, text=True, timeout=15, shell=False,
        )

    def _overlay_previous_worktree(self, prev_worktree: Path, target_worktree: Path) -> int:
        """Safely carry uncommitted Thread changes onto a fresh worktree without touching main.

        Leaves `prev_worktree` untouched as an immutable audit snapshot, rejects symlinks,
        and enforces strict path confinement inside `target_worktree`.
        """
        if not prev_worktree.exists() or not prev_worktree.is_dir():
            return 0
        src_root = prev_worktree.resolve()
        dst_root = target_worktree.resolve()
        status_proc = subprocess.run(
            [self.git, "-C", str(src_root), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        if status_proc.returncode != 0 or not status_proc.stdout.strip():
            return 0

        overlaid = 0
        for root_str, dirs, files in os.walk(src_root, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git" and not (Path(root_str) / d).is_symlink()]
            cur_dir = Path(root_str)
            rel_dir = cur_dir.relative_to(src_root)
            for fname in files:
                src_file = cur_dir / fname
                if fname.casefold() == ".git" or src_file.is_symlink():
                    continue
                rel_path = rel_dir / fname
                dst_file = (dst_root / rel_path).resolve()
                if not dst_file.is_relative_to(dst_root):
                    continue
                if dst_file.exists() and not dst_file.is_symlink():
                    try:
                        if src_file.read_bytes() == dst_file.read_bytes():
                            continue
                    except OSError:
                        continue
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file, follow_symlinks=False)
                overlaid += 1

        deleted_proc = subprocess.run(
            [self.git, "-C", str(src_root), "ls-files", "--deleted"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        if deleted_proc.returncode == 0:
            for rel_line in deleted_proc.stdout.splitlines():
                rel_line = rel_line.strip()
                if not rel_line:
                    continue
                candidate = (dst_root / rel_line).resolve()
                if candidate.is_relative_to(dst_root) and candidate.is_file() and not candidate.is_symlink():
                    candidate.unlink()
                    overlaid += 1
        return overlaid

    def _spill_threshold(self) -> int:
        return int(getattr(self.config, "context_spill_threshold_chars", 2400))

    def _spill_hint(self, workspace: Path | None, filename: str, redacted_full: str) -> str:
        spilled = spill_large_context_artifact(
            workspace,
            filename,
            redacted_full,
            threshold_chars=self._spill_threshold(),
        )
        if spilled is None:
            return ""
        return f"\n[Full sanitized payload saved at: {spilled}]"

    def _worker_budget_alloc(self, task, *, resume_delta_only: bool = False) -> dict[str, int]:
        total = int(getattr(self.config, "worker_context_token_budget", 6000))
        available = max(600, total - 260)
        task_text = str(task.get("text") or "")
        follow_ups = task.get("follow_up_events") or []
        router_plan = str(task.get("router_plan") or "").strip()
        history = [] if resume_delta_only else (task.get("thread_history") or [])
        thread_summary = "" if resume_delta_only else str(task.get("thread_summary") or "").strip()
        proj_mem = None if resume_delta_only else task.get("project_memory")

        follow_desired = 0
        if follow_ups:
            follow_desired = max(250, sum(estimate_tokens(str(ev.get("payload") or "")) for ev in follow_ups[-8:]))

        hist_desired = 0
        if len(history) > 1 or thread_summary:
            hist_desired = max(
                200,
                estimate_tokens(thread_summary) + sum(estimate_tokens(str(ev.get("payload") or "")) for ev in history[-8:]),
            )

        mem_desired = 0
        if isinstance(proj_mem, dict) and (
            proj_mem.get("markdown_excerpt") or proj_mem.get("memories") or proj_mem.get("related_tickets")
        ):
            mem_desired = max(200, estimate_tokens(json.dumps(proj_mem, ensure_ascii=False)))

        return ContextBudget(available).allocate([
            BudgetSection("task_text", priority=1, desired_tokens=max(400, estimate_tokens(task_text)), min_tokens=400, max_tokens=3600),
            BudgetSection("follow_up_events", priority=2, desired_tokens=follow_desired, min_tokens=250, max_tokens=1600),
            BudgetSection("router_plan", priority=3, desired_tokens=estimate_tokens(router_plan) if router_plan else 0, min_tokens=150, max_tokens=700),
            BudgetSection("thread_history", priority=4, desired_tokens=hist_desired, min_tokens=150, max_tokens=1400),
            BudgetSection("project_memory", priority=5, desired_tokens=mem_desired, min_tokens=150, max_tokens=1200),
        ])

    def _format_task_text_section(self, task, *, workspace: Path | None = None, token_budget: int = 1600) -> str:
        raw_text = str(task.get("text") or "")
        kind = str(task.get("event_kind") or "issue")
        max_chars = max(400, tokens_to_char_budget(token_budget, raw_text))
        ex = extract_event_excerpt(raw_text, kind=kind, max_chars=max_chars)
        body = ex["text"]
        if ex["truncated"]:
            if ex["signals"]:
                body += "\n[Key signals: " + ", ".join(ex["signals"]) + "]"
            body += self._spill_hint(workspace, "task_input.txt", ex["redacted_full"])
        elif len(ex["redacted_full"]) > self._spill_threshold() and workspace is not None:
            body += self._spill_hint(workspace, "task_input.txt", ex["redacted_full"])
        return body

    def _format_followup_block(
        self,
        follow_ups: list[dict],
        *,
        workspace: Path | None = None,
        token_budget: int = 900,
    ) -> list[str]:
        if not follow_ups or token_budget <= 0:
            return []
        recent = follow_ups[-8:]
        per_item_chars = max(280, tokens_to_char_budget(max(200, token_budget // len(recent))))
        lines: list[str] = []
        for idx, item in enumerate(recent):
            kind = str(item.get("kind") or "comment")
            raw_txt = ""
            try:
                payload = json.loads(item.get("payload") or "{}")
                if isinstance(payload, dict):
                    raw_txt = str(payload.get("text") or "")
                else:
                    raw_txt = str(item.get("payload") or "")
            except (ValueError, TypeError):
                raw_txt = str(item.get("payload") or "")
            ex = extract_event_excerpt(raw_txt, kind=kind, max_chars=per_item_chars)
            seq_tag = item.get("seq", idx + 1)
            hint = self._spill_hint(workspace, f"followup_seq_{seq_tag}.txt", ex["redacted_full"]) if ex["truncated"] else ""
            lines.append(f"- [{kind}] {ex['text']}{hint}")
        return lines

    def _format_continuity_section(
        self,
        task,
        *,
        workspace: Path | None = None,
        budget_alloc: dict[str, int] | None = None,
    ) -> str:
        alloc = budget_alloc or self._worker_budget_alloc(task)
        sections: list[str] = []

        router_plan = (task.get("router_plan") or "").strip()
        if router_plan and alloc.get("router_plan", 0) > 0:
            plan_chars = max(200, tokens_to_char_budget(alloc["router_plan"], router_plan))
            sections.append(f"[Router Execution Plan]\n{redact_sensitive_text(router_plan, max_chars=plan_chars)}")

        thread_summary = str(task.get("thread_summary") or "").strip()
        history = task.get("thread_history") or []
        hist_budget = alloc.get("thread_history", 0)
        if (len(history) > 1 or thread_summary) and hist_budget > 0:
            hist_parts: list[str] = []
            if thread_summary:
                hist_parts.append(f"Earlier summary: {redact_sensitive_text(thread_summary, max_chars=500)}")
            lines: list[str] = []
            recent_hist = history[-8:]
            per_item_chars = max(180, tokens_to_char_budget(max(120, int(hist_budget * 0.7) // max(1, len(recent_hist)))))
            for item in recent_hist:
                kind = str(item.get("kind") or "comment")
                raw_txt = ""
                actor = ""
                try:
                    payload = json.loads(item.get("payload") or "{}")
                    if isinstance(payload, dict):
                        raw_txt = str(payload.get("text") or "")
                        actor = str(payload.get("actor") or "")
                except (ValueError, TypeError):
                    pass
                ex = extract_event_excerpt(raw_txt, kind=kind, max_chars=per_item_chars)
                lines.append(f"- #{item.get('seq')} [{kind}] ({actor}): {ex['text']}")
            while len(lines) > 2 and estimate_tokens("\n".join(hist_parts + lines)) > hist_budget:
                lines.pop(0)
            hist_parts.extend(lines)
            sections.append("[Thread Conversation History]\n" + "\n".join(hist_parts))

        follow_ups = task.get("follow_up_events") or []
        if follow_ups and alloc.get("follow_up_events", 0) > 0:
            fu_lines = self._format_followup_block(
                follow_ups,
                workspace=workspace,
                token_budget=alloc["follow_up_events"],
            )
            if fu_lines:
                sections.append(
                    "[New In-Flight Thread Follow-Up Events (Must Address Before Completing)]\n" + "\n".join(fu_lines)
                )

        proj_mem = task.get("project_memory")
        mem_budget = alloc.get("project_memory", 0)
        if isinstance(proj_mem, dict) and mem_budget > 0:
            md = str(proj_mem.get("markdown_excerpt") or "").strip()
            memories = list(proj_mem.get("memories") or [])[:5]
            related = list(proj_mem.get("related_tickets") or [])[:3]
            md_chars = max(240, tokens_to_char_budget(int(mem_budget * 0.45), md))
            mem_lines: list[str] = []
            if md:
                mem_lines.append(f"Conventions (PROJECT_MEMORY.md):\n{redact_sensitive_text(md, max_chars=md_chars)}")
            entry_lines = [f"- [{m.get('kind')}] {m.get('title')}: {m.get('content')}" for m in memories]
            ticket_lines = [f"- [Past Ticket {t.get('ticket_id')}] {t.get('title')}: {t.get('summary')}" for t in related]
            while estimate_tokens("\n".join(mem_lines + entry_lines + ticket_lines)) > mem_budget:
                if ticket_lines:
                    ticket_lines.pop()
                elif entry_lines:
                    entry_lines.pop()
                else:
                    break
            mem_lines.extend(entry_lines)
            mem_lines.extend(ticket_lines)
            if mem_lines:
                sections.append("[Project Memory & Related Past Work]\n" + "\n".join(mem_lines))

        if not sections:
            return ""
        return "\n" + "\n\n".join(sections) + "\n"

    def _build_prompt(self, task, workspace: Path | None = None) -> str:
        perms = self._effective_permissions(task)
        alloc = self._worker_budget_alloc(task, resume_delta_only=False)
        task_body = self._format_task_text_section(task, workspace=workspace, token_budget=alloc["task_text"])
        continuity = self._format_continuity_section(task, workspace=workspace, budget_alloc=alloc)
        if "workspace.write" not in perms:
            return (
                "You are executing one authorized Super-agent READ-ONLY task. Work only inside the current Git worktree. "
                "MANDATE RESTRICTION: workspace.write is NOT granted. Do NOT modify, create, or delete any files. "
                "Do not commit, push, merge, deploy, change permissions, or access secrets. "
                "Inspect the codebase and return a clear diagnosis and evidence report.\n\n"
                f"Task: {task['title']}\n\n{task_body}\n{continuity}"
            )
        return (
            "You are executing one authorized Super-agent coding task. Work only inside the current Git worktree. "
            "Do not access other repositories or user files. Do not commit, push, merge, deploy, change permissions, "
            "or access secrets. Make the smallest change needed, run only the checks configured for this repository, "
            "and report changed files, evidence, and test results. Leave all changes uncommitted for human review.\n\n"
            f"Task: {task['title']}\n\n{task_body}\n{continuity}"
        )

    def _sanitize_arg_for_executable(self, arg: str) -> str:
        # Windows cmd.exe truncates `%*` batch arguments at the first literal newline.
        if os.name == "nt" and Path(self.executable).suffix.lower() in (".cmd", ".bat"):
            return arg.replace("\r\n", " \\n ").replace("\n", " \\n ").replace("\r", " \\n ")
        return arg

    def _build_argv(self, task, repo_worktree: Path, prompt: str) -> tuple[list[str], bool]:
        """Return (argv, send_prompt_via_stdin)."""
        uses_prompt_placeholder = any("{prompt}" in a for a in self.config.executor_command[1:])
        safe_prompt = self._sanitize_arg_for_executable(prompt)
        argv = [self.executable] + [
            a.replace("{workspace}", str(repo_worktree))
             .replace("{task_id}", task["id"])
             .replace("{prompt}", safe_prompt)
            for a in self.config.executor_command[1:]
        ]
        return argv, not uses_prompt_placeholder

    def _build_env(self) -> dict[str, str]:
        allow = set(self.DEFAULT_ENV_ALLOW)
        allow.update(getattr(self.config, "executor_env_passthrough", ()))
        return {k: os.environ[k] for k in allow if k in os.environ}

    def _collect_git_changes(self, repo_worktree: Path) -> dict[str, object]:
        status_proc = subprocess.run(
            [self.git, "-C", str(repo_worktree), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        if status_proc.returncode:
            raise RuntimeError("Unable to verify Git workspace changes")
        changed_files = [line.strip() for line in status_proc.stdout.splitlines() if line.strip()][:200]
        if not changed_files:
            return {"changed_files": [], "diff_stat": "", "diff_preview": ""}
        diff_stat_proc = subprocess.run(
            [self.git, "-C", str(repo_worktree), "diff", "--stat"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        diff_proc = subprocess.run(
            [self.git, "-C", str(repo_worktree), "diff"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, shell=False,
        )
        return {
            "changed_files": changed_files,
            "diff_stat": diff_stat_proc.stdout[-8000:],
            "diff_preview": diff_proc.stdout[:self.DIFF_PREVIEW_LIMIT],
        }

    @staticmethod
    def _inspection_report(task, report, meta):
        # Never publish a temporary path for a clean, report-only inspection.
        if (task.get("_temporary_tree") and task.get("_inspection") and meta.get("changed_files") == []
                and not meta.get("conversation_id") and not meta.get("snapshot_id")
                and not task.get("resume_required")):
            for item in (report, meta):
                item.pop("worktree", None)
                item.pop("branch", None)
                item["base_commit"] = task["base_commit"]
            report["notice"] = "只读检查结果已保存在报告中，临时工作树可在检查后回收。"

    def _finalize_report(self, task, workspace: Path, repo_worktree: Path, branch: str,
                         returncode: int, stdout: str, stderr: str, git_changes: dict) -> dict:
        report = {
            "mode": self.name,
            "task_id": task["id"],
            "attempt": task["attempt"],
            "return_code": returncode,
            "stdout": stdout[-self.OUTPUT_LIMIT:],
            "stderr": stderr[-self.OUTPUT_LIMIT:],
            "changed_files": git_changes["changed_files"],
            "diff_stat": git_changes["diff_stat"],
            "diff_preview": git_changes["diff_preview"],
            "worktree": str(repo_worktree),
            "branch": branch,
            "notice": "本地进程执行器不是完整 OS/容器安全沙箱；结果未经人工审查，不会自动提交或推送。",
            "generated_at": now(),
        }
        if task.get("continuation_wave"):
            report["continuation_wave"] = int(task["continuation_wave"])
        if task.get("parent_conversation_id"):
            report["parent_conversation_id"] = task["parent_conversation_id"]
        extra_meta = {
            "worktree": str(repo_worktree),
            "branch": branch,
            "changed_files": git_changes["changed_files"],
        }
        if returncode == 0:
            self._maybe_capture_snapshot(task, repo_worktree, git_changes, report, extra_meta,
                                         include_unchanged=True)
            self._inspection_report(task, report, extra_meta)
        result = SimulatedExecutor._write_report(
            workspace, task, report,
            "只读检查已完成，详见报告。" if "worktree" not in extra_meta else
            "外部执行器已结束，变更留在独立 Git Worktree 中等待人工审查。" if returncode == 0 else "外部执行器返回非零状态，等待分析。",
            extra_meta=extra_meta,
        )
        result["status"] = "ready_for_review" if returncode == 0 else "failed"
        result["error"] = None if returncode == 0 else f"executor exit code {returncode}"
        return result

    def _discard_worktree(self, source_repo: Path, repo_worktree: Path, branch: str,
                          base_commit: str = "") -> None:
        """Roll back a failed preparation only while its new tree is still pristine."""
        from .worktree_lifecycle import Preserve, check, git, registration, release_branches
        try:
            with _worktree_git_lock(source_repo):
                tree = repo_worktree.absolute()
                registration(source_repo, tree, branch, detached=base_commit)
                if not branch:
                    # A checkout collision leaves a detached tree without an index.
                    # Only its administrative pointer may be present.
                    check({p.name for p in tree.iterdir()} == {".git"}, "populated")
                    git(source_repo, "worktree", "remove", "--force", str(tree))
                    return
                expected = base_commit or read_repo_head(source_repo, git_bin=self.git)
                check(read_repo_head(tree, git_bin=self.git) == expected, "moved")
                check(not git(tree, "status", "--porcelain", "--ignored", "--untracked-files=all",
                              "--ignore-submodules=none"), "changed")
                git(source_repo, "worktree", "remove", str(tree))
                release_branches(source_repo, {branch: expected})
        except (Preserve, WorkspaceBindingError, OSError, ValueError, subprocess.SubprocessError, RuntimeError):
            # A partial restore, locked tree or moved ref must be inspected, never
            # recursively deleted as a fallback after Git rejects removal.
            return

    def _prepare_worktree(self, task, workspace: Path) -> tuple[Path, str]:
        from ..infrastructure.execution_lease import current, require
        session = current()
        if session:
            with session.store.tx() as db:
                require(db)
                row = db.execute("SELECT workspace FROM tasks WHERE id=?", (session.task,)).fetchone()
                if (task["id"] != session.task or task.get("assignment_id") != session.assignment
                        or row["workspace"] != str(workspace)):
                    raise WorkspaceBindingError("execution workspace does not belong to this assignment")
        reuse_existing = bool(task.get("reuse_existing_workspace"))
        repo_worktree = workspace / "repo"
        binding = self._binding(task)
        bound = binding is not None
        source_repo = Path(binding.repo_root).expanduser().resolve() if bound else self._repo_for(task)
        # Detect unusable paths before git writes anything. Raw git errors such
        # as "$GIT_DIR too big" or "Filename too long" do not tell the operator
        # which configured root to shorten.
        ensure_worktree_paths(source_repo, repo_worktree)
        if bound:
            resolved_workspace = ensure_no_reparse_components(workspace)
            ensure_no_reparse_components(repo_worktree)
            if resolved_workspace == source_repo or resolved_workspace.is_relative_to(source_repo):
                raise WorkspaceBindingError("task workspace cannot be inside project repository")
        # Reuse is allowed for legacy tasks, and for bound tasks only after proving the
        # existing worktree still belongs to the same project repository (no cross-project
        # worktree reuse and no silent global-dir switch).
        if reuse_existing and repo_worktree.exists():
            if bound:
                branch = verified_linked_worktree(
                    source_repo, repo_worktree, ticket_id=task["id"], git_bin=self.git,
                    expected_branch=str(task.get("previous_branch") or ""),
                )
                if read_repo_head(repo_worktree, git_bin=self.git) != binding.base_commit:
                    raise WorkspaceBindingError("task worktree HEAD does not match fixed base_commit")
                return repo_worktree, branch
            branch_proc = subprocess.run(
                [self.git, "-C", str(repo_worktree), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, shell=False,
            )
            branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else "HEAD"
            return repo_worktree, branch
        # Claim verified the object before dispatch. Git resolves the same
        # typed revision under the repo lock, without an extra cat-file.
        base_commit = commit_spec(binding.base_commit) if bound else "HEAD"
        workspace.mkdir(parents=True, exist_ok=reuse_existing)
        suffix = f"{int(time.time() * 1000) % 1_000_000:06d}"
        branch = f"sa/{task['id'][:12]}-{task['attempt']}-{suffix}"
        # Avoid the repeated linked-tree scans of 'worktree add -b' on
        # long-lived projects. Populate the checkout once, creating a fresh
        # branch without forcing an existing ref. Keep both steps serialized.
        # Legacy HEAD may move, so retain its single-command semantics.
        options = ["--no-checkout", "--detach"] if bound else ["-b", branch]
        created = False
        try:
            metrics = getattr(session, "worker_metrics", None)
            started = time.perf_counter()
            with _worktree_git_lock(source_repo):
                if metrics:
                    metrics.record("git_wait", started)
                    started = time.perf_counter()
                add = subprocess.run(
                    [self.git, "-C", str(source_repo), "worktree", "add", "--quiet", *options,
                     str(repo_worktree), base_commit],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, shell=False,
                )
                if add.returncode:
                    raise RuntimeError(f"git worktree creation failed: {add.stderr[-2000:]}")
                created = True
                if bound:
                    checkout = subprocess.run(
                        [self.git, "-C", str(repo_worktree), "checkout", "--quiet", "-b", branch, base_commit],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, shell=False,
                    )
                    if checkout.returncode:
                        raise RuntimeError(f"git worktree checkout failed: {checkout.stderr[-2000:]}")
            if metrics:
                metrics.record("git_create", started)
        except Exception:
            if created:
                # A branch-name collision must never remove the existing ref.
                self._discard_worktree(source_repo, repo_worktree, "", binding.base_commit if bound else "")
            raise
        maintenance = getattr(session, "worktrees", None)
        if bound and maintenance:
            task["_temporary_tree"] = maintenance.register(task, binding, repo_worktree, branch)
        try:
            prev_wt = task.get("previous_worktree")
            prev_wt_path = Path(prev_wt) if prev_wt else None
            shared = getattr(getattr(self, "config", None), "cross_node_enabled", False)
            local_source = bool(not shared and prev_wt_path and prev_wt_path.is_dir())
            if bound and local_source:
                try:
                    verified_linked_worktree(
                        source_repo, prev_wt_path, ticket_id=str(task.get("resume_source") or task["id"]),
                        git_bin=self.git, expected_branch=str(task.get("previous_branch") or ""),
                    )
                    if read_repo_head(prev_wt_path, git_bin=self.git) != binding.base_commit:
                        local_source = False
                except Exception:
                    local_source = False
            restored = self._overlay_previous_worktree(prev_wt_path, repo_worktree) if local_source else 0
            if local_source and (restored or not task.get("resume_required")):
                return repo_worktree, branch
            if task.get("previous_snapshot_id") and self.snapshot_store is not None:
                restore_kwargs: dict[str, object] = {}
                if bound:
                    restore_kwargs = {
                        "expected_project_id": binding.project_id,
                        "expected_base_commit": binding.base_commit,
                        "expected_ticket_id": str(task.get("resume_source") or task["id"]),
                        "expected_binding_version": binding.binding_version,
                    }
                    digest = str(task.get("previous_snapshot_digest") or "")
                    if digest:
                        restore_kwargs["expected_digest"] = digest
                    request_id = str(task.get("resume_request_id") or "")
                    if request_id:
                        restore_kwargs["expected_request_id"] = request_id
                if shared:
                    if not task.get("previous_snapshot_digest") or not task.get("resume_source"):
                        raise RuntimeError("missing trusted shared snapshot source")
                    restore_kwargs.update(expected_ticket_id=task["resume_source"],
                                          expected_digest=task["previous_snapshot_digest"],
                                          expected_head=read_repo_head(repo_worktree, git_bin=self.git))
                self.snapshot_store.restore(task["previous_snapshot_id"], repo_worktree, **restore_kwargs)
            elif task.get("resume_required"):
                raise RuntimeError("The selected task's worktree or snapshot is unavailable; no fresh implementation was started.")
        except Exception:
            self._discard_worktree(source_repo, repo_worktree, branch, binding.base_commit if bound else "")
            raise
        return repo_worktree, branch

    def _enforce_mandate_after_run(
        self,
        task,
        workspace: Path,
        repo_worktree: Path,
        branch: str,
        returncode: int,
        stdout: str,
        stderr: str,
        git_changes: dict,
    ) -> dict | None:
        perms = self._effective_permissions(task)
        if "workspace.write" not in perms and git_changes["changed_files"]:
            violated = list(git_changes["changed_files"])
            self._rollback_unauthorized_writes(repo_worktree)
            report = {
                "mode": self.name,
                "task_id": task["id"],
                "attempt": task["attempt"],
                "return_code": returncode,
                "mandate_violation": True,
                "violated_files": violated,
                "permissions": list(perms),
                "changed_files": [],
                "worktree": str(repo_worktree),
                "branch": branch,
                "stdout": stdout,
                "stderr": stderr,
                "notice": "检测到超出只读 Mandate 的文件写入，确定性核心已自动回滚全部变更并将任务阻断为 blocked。",
                "generated_at": now(),
            }
            out = SimulatedExecutor._write_report(
                workspace, task, report,
                f"Mandate 越权拦截：未授予 workspace.write，已自动回滚 {len(violated)} 项文件变更并阻断。",
            )
            out["status"] = "blocked"
            out["error"] = f"Mandate violation: workspace.write not authorized (rolled back {len(violated)} changed file(s))"
            return out
        return None

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        repo_worktree, branch = self._prepare_worktree(task, workspace)
        prompt = self._build_prompt(task, workspace=workspace)
        argv, send_stdin = self._build_argv(task, repo_worktree, prompt)
        env = self._build_env()
        stdout_path, stderr_path = workspace / "executor.stdout.log", workspace / "executor.stderr.log"
        max_log_bytes = 20_000_000
        started = time.monotonic()
        popen_kwargs: dict[str, object] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        with stdout_path.open("w", encoding="utf-8", errors="replace") as stdout_file, \
             stderr_path.open("w", encoding="utf-8", errors="replace") as stderr_file:
            if not task.get("continuation_wave") and getattr(cancelled, "pausing", lambda: False)():
                return {"status": "queued", "result": task.get("result"), "workspace": str(workspace)}
            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            process = subprocess.Popen(argv, cwd=str(repo_worktree), stdin=subprocess.PIPE,
                                       stdout=stdout_file, stderr=stderr_file, text=True,
                                       encoding="utf-8", errors="replace", shell=False, env=env,
                                       **popen_kwargs)
            try:
                if send_stdin:
                    process.stdin.write(prompt)
                process.stdin.close()
                while process.poll() is None:
                    if cancelled() or stopping.is_set():
                        _terminate_process_tree(process)
                        return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
                    if self.config.task_timeout is not None and time.monotonic() - started > self.config.task_timeout:
                        _terminate_process_tree(process)
                        raise TimeoutError("configured executor exceeded task_timeout")
                    if stdout_path.stat().st_size > max_log_bytes or stderr_path.stat().st_size > max_log_bytes:
                        _terminate_process_tree(process)
                        raise RuntimeError("configured executor exceeded output log limit")
                    out_bytes = stdout_path.stat().st_size + stderr_path.stat().st_size
                    _emit_heartbeat(heartbeat, output_bytes=out_bytes)
                    time.sleep(0.5)
            finally:
                # Do not leave an external process tree running if an unexpected error
                # (for example, an I/O or heartbeat error) escapes the polling loop.
                if process.poll() is None:
                    _terminate_process_tree(process)
                try:
                    process.stdin.close()
                except Exception:
                    pass
        if stdout_path.stat().st_size > max_log_bytes or stderr_path.stat().st_size > max_log_bytes:
            raise RuntimeError("configured executor exceeded output log limit")
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")[-self.OUTPUT_LIMIT:]
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")[-self.OUTPUT_LIMIT:]
        git_changes = self._collect_git_changes(repo_worktree)
        violation = self._enforce_mandate_after_run(task, workspace, repo_worktree, branch, process.returncode, stdout, stderr, git_changes)
        if violation is not None:
            return violation
        return self._finalize_report(task, workspace, repo_worktree, branch, process.returncode, stdout, stderr, git_changes)


def parse_agy_json_output(stdout: str) -> dict | None:
    """Parse structured JSON emitted by `agy --output-format json`."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Fallback: scan lines from the end in case non-JSON preamble appeared on stdout.
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def parse_agy_stream_json_output(stdout: str) -> dict | None:
    """Parse NDJSON lines emitted by `agy --output-format stream-json`."""
    text = (stdout or "").strip()
    if not text:
        return None
    conversation_id = None
    status = None
    final_response = None
    assistant_chunks: list[str] = []
    duration_seconds = None
    num_turns = None
    usage = None
    events_count = 0

    for line in text.splitlines():
        candidate = line.strip()
        if not (candidate.startswith("{") and candidate.endswith("}")):
            continue
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        events_count += 1
        cid = obj.get("conversation_id") or obj.get("session_id")
        if isinstance(cid, str) and cid.strip():
            conversation_id = cid.strip()
        if isinstance(obj.get("status"), str):
            status = obj["status"]
        if obj.get("duration_seconds") is not None:
            duration_seconds = obj.get("duration_seconds")
        if obj.get("num_turns") is not None:
            num_turns = obj.get("num_turns")
        if isinstance(obj.get("usage"), dict):
            usage = obj.get("usage")
        resp = obj.get("response") if isinstance(obj.get("response"), str) else obj.get("result")
        if isinstance(resp, str) and resp:
            final_response = resp
        # Collect assistant delta / message text chunks as fallback response
        msg = obj.get("message")
        if isinstance(msg, dict) and obj.get("type") == "assistant":
            content = msg.get("content")
            if isinstance(content, str):
                assistant_chunks.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        assistant_chunks.append(part["text"])
        elif isinstance(obj.get("text"), str) and obj.get("type") in ("assistant", "delta"):
            assistant_chunks.append(obj["text"])

    if events_count == 0:
        return None
    return {
        "conversation_id": conversation_id,
        "status": status,
        "response": final_response if final_response is not None else "\n".join(assistant_chunks),
        "duration_seconds": duration_seconds,
        "num_turns": num_turns,
        "usage": usage,
        "stream_events_count": events_count,
    }


class AgyCliExecutor(ConfiguredProcessExecutor):
    """Antigravity CLI (`agy`) headless executor running in an isolated Git worktree.

    Supports:
    - Native `--resume <conversation_id>` when continuing a Thread (`executor_resume_session=True`),
      with automatic single-attempt fallback to full-history non-resume if resume fails.
    - Optional real-time bidirectional `--input-format stream-json --output-format stream-json`
      (`executor_stream_json=True`) to inject in-flight `Subscription` follow-ups live into `stdin`.
    - Mandate-aware `--mode plan` for read-only tasks and `--mode accept-edits` when write is allowed.
    """
    name = "agy_cli"

    def _resolve_executable(self, config):
        cmd0 = config.executor_command[0] if config.executor_command else "agy"
        return shutil.which(cmd0) or (cmd0 if Path(cmd0).is_file() else None)

    def _should_resume(self, task) -> bool:
        # A model switch invalidates the vendor session; start cold instead of resuming.
        model_switched = bool(
            task.get("resume_model")
            and self.config.executor_model
            and str(task.get("resume_model")) != str(self.config.executor_model)
        )
        return bool(
            getattr(self.config, "executor_resume_session", True)
            and task.get("parent_conversation_id")
            and not task.get("_disable_resume")
            and not model_switched
        )

    def _resume_failure_is_safe(self, task, res, *, changed_files, stdout="", stderr="") -> bool:
        """Gate the single no-resume retry: explicit session error and no side effects."""
        if task.get("_resume_fallback_used") or task.get("_resume_side_effects"):
            return False
        if changed_files:
            return False
        if task.get("resume_model") and self.config.executor_model \
                and str(task.get("resume_model")) != str(self.config.executor_model):
            return False
        error = f"{res.get('error', '')} {stderr[-2000:]}"
        return is_safe_agy_session_failure(error)

    def _execution_mode_flag(self, task) -> str:
        perms = self._effective_permissions(task)
        return "accept-edits" if "workspace.write" in perms else "plan"

    def _build_prompt(self, task, workspace: Path | None = None) -> str:
        if self._should_resume(task):
            perms = self._effective_permissions(task)
            alloc = self._worker_budget_alloc(task, resume_delta_only=True)
            lines = [
                f"Continuing conversation {task['parent_conversation_id']} in the isolated Git worktree.",
            ]
            if "workspace.write" not in perms:
                lines.append("MANDATE RESTRICTION: workspace.write is NOT granted (READ-ONLY).")
            if task.get("router_plan") and alloc.get("router_plan", 0) > 0:
                plan_chars = max(200, tokens_to_char_budget(alloc["router_plan"], str(task["router_plan"])))
                lines.append(f"[Router Plan]\n{redact_sensitive_text(task['router_plan'], max_chars=plan_chars)}")
            task_body = self._format_task_text_section(task, workspace=workspace, token_budget=alloc["task_text"])
            lines.append(f"New instruction ({task['title']}):\n{task_body}")
            follow_ups = task.get("follow_up_events") or []
            if follow_ups and alloc.get("follow_up_events", 0) > 0:
                extra = self._format_followup_block(
                    follow_ups,
                    workspace=workspace,
                    token_budget=alloc["follow_up_events"],
                )
                if extra:
                    lines.append("[Additional Follow-Up Events]\n" + "\n".join(extra))
            return "\n\n".join(lines) + "\n"
        return super()._build_prompt(task, workspace=workspace)

    def _build_base_argv(self, task, repo_worktree: Path, *, stream_json: bool) -> list[str]:
        argv = [self.executable]
        if stream_json:
            argv.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
        else:
            argv.extend(["--output-format", "json"])
        argv.extend(["--mode", self._execution_mode_flag(task)])
        if self.config.task_timeout is not None:
            argv.extend(["--print-timeout", f"{max(1, int(self.config.task_timeout))}s"])
        if self.config.executor_sandbox:
            argv.append("--sandbox")
        if self._should_resume(task):
            argv.extend(["--resume", str(task["parent_conversation_id"])])
        if self.config.executor_model:
            argv.extend(["--model", self.config.executor_model])
        if self.config.executor_effort:
            argv.extend(["--effort", self.config.executor_effort])
        if len(self.config.executor_command) > 1:
            argv.extend(
                a.replace("{workspace}", str(repo_worktree)).replace("{task_id}", task["id"])
                for a in self.config.executor_command[1:]
            )
        return argv

    def _build_argv(self, task, repo_worktree: Path, prompt: str) -> tuple[list[str], bool]:
        argv = self._build_base_argv(task, repo_worktree, stream_json=False)
        argv.extend(["-p", self._sanitize_arg_for_executable(prompt)])
        return argv, False

    @staticmethod
    def _format_ndjson_user_turn(content: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": content}}, ensure_ascii=False) + "\n"

    @staticmethod
    def _format_followup_message(
        events: list[dict],
        *,
        workspace: Path | None = None,
        threshold_chars: int = 2400,
    ) -> str:
        lines = []
        for idx, item in enumerate(events):
            kind = str(item.get("kind") or "comment")
            txt = ""
            try:
                p = json.loads(item.get("payload") or "{}")
                txt = str(p.get("text") or "") if isinstance(p, dict) else str(item.get("payload") or "")
            except (ValueError, TypeError):
                txt = str(item.get("payload") or "")
            ex = extract_event_excerpt(txt, kind=kind, max_chars=1200)
            hint = ""
            if ex["truncated"] and workspace is not None:
                spilled = spill_large_context_artifact(
                    workspace,
                    f"live_followup_seq_{item.get('seq', idx + 1)}.txt",
                    ex["redacted_full"],
                    threshold_chars=threshold_chars,
                )
                if spilled is not None:
                    hint = f" [Full payload saved at: {spilled}]"
            lines.append(f"- [{kind}] {ex['text']}{hint}")
        return "[Live Thread Follow-Up Received Mid-Execution]\n" + "\n".join(lines)

    def _execute_stream_json(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None) -> dict:
        repo_worktree, branch = self._prepare_worktree(task, workspace)
        prompt = self._build_prompt(task, workspace=workspace)
        argv = self._build_base_argv(task, repo_worktree, stream_json=True)
        env = self._build_env()
        stdout_path, stderr_path = workspace / "executor.stdout.log", workspace / "executor.stderr.log"
        max_log_bytes = 20_000_000
        max_waves = int(getattr(self.config, "max_followup_waves", 2))
        started = time.monotonic()

        popen_kwargs: dict[str, object] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        line_queue: queue.Queue[str | None] = queue.Queue()
        injected_events_count = 0
        injected_waves = 0

        with stdout_path.open("w", encoding="utf-8", errors="replace") as stdout_file, \
             stderr_path.open("w", encoding="utf-8", errors="replace") as stderr_file:
            if not task.get("continuation_wave") and getattr(cancelled, "pausing", lambda: False)():
                return {"status": "queued", "result": task.get("result"), "workspace": str(workspace)}
            if cancelled() or stopping.is_set():
                return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
            process = subprocess.Popen(
                argv,
                cwd=str(repo_worktree),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                env=env,
                bufsize=1,
                **popen_kwargs,
            )

            def _read_stdout():
                try:
                    assert process.stdout is not None
                    for line in process.stdout:
                        stdout_file.write(line)
                        stdout_file.flush()
                        line_queue.put(line)
                except Exception:
                    pass
                finally:
                    line_queue.put(None)

            reader = threading.Thread(target=_read_stdout, name=f"agy-stream-{task['id'][:8]}", daemon=True)
            reader.start()

            eof_seen = False
            stdin_closed = False
            turn_done = False

            try:
                assert process.stdin is not None
                process.stdin.write(self._format_ndjson_user_turn(prompt))
                process.stdin.flush()

                while True:
                    if cancelled() or stopping.is_set():
                        _terminate_process_tree(process)
                        return {"status": "cancelled" if cancelled() else "queued", "workspace": str(workspace)}
                    if self.config.task_timeout is not None and time.monotonic() - started > self.config.task_timeout:
                        _terminate_process_tree(process)
                        raise TimeoutError("agy_cli stream-json exceeded task_timeout")
                    if stdout_path.stat().st_size > max_log_bytes or stderr_path.stat().st_size > max_log_bytes:
                        _terminate_process_tree(process)
                        raise RuntimeError("agy_cli stream-json exceeded output log limit")

                    # Drain all currently queued NDJSON lines
                    drained_any = False
                    while True:
                        try:
                            item = line_queue.get(timeout=0.2 if not drained_any else 0.0)
                        except queue.Empty:
                            break
                        drained_any = True
                        if item is None:
                            eof_seen = True
                            break
                        stripped = item.strip()
                        if stripped.startswith("{") and stripped.endswith("}"):
                            try:
                                parsed_line = json.loads(stripped)
                                if isinstance(parsed_line, dict):
                                    if (
                                        parsed_line.get("type") == "result"
                                        or parsed_line.get("event") == "turn_end"
                                        or isinstance(parsed_line.get("status"), str)
                                    ):
                                        turn_done = True
                            except ValueError:
                                pass

                    out_bytes = stdout_path.stat().st_size + stderr_path.stat().st_size
                    _emit_heartbeat(heartbeat, output_bytes=out_bytes, force_progress=drained_any)

                    if poll_inbox is not None and not stdin_closed and injected_waves < max_waves:
                        fresh_events = poll_inbox()
                        if fresh_events:
                            msg = self._format_followup_message(
                                fresh_events,
                                workspace=workspace,
                                threshold_chars=self._spill_threshold(),
                            )
                            try:
                                process.stdin.write(self._format_ndjson_user_turn(msg))
                                process.stdin.flush()
                                injected_events_count += len(fresh_events)
                                injected_waves += 1
                                turn_done = False
                                _emit_heartbeat(heartbeat, output_bytes=out_bytes, force_progress=True)
                            except OSError:
                                stdin_closed = True

                    if turn_done and not stdin_closed:
                        # One final check for any late inbox event before closing stdin
                        late = poll_inbox() if (poll_inbox is not None and injected_waves < max_waves) else []
                        if late:
                            msg = self._format_followup_message(
                                late,
                                workspace=workspace,
                                threshold_chars=self._spill_threshold(),
                            )
                            try:
                                process.stdin.write(self._format_ndjson_user_turn(msg))
                                process.stdin.flush()
                                injected_events_count += len(late)
                                injected_waves += 1
                                turn_done = False
                                continue
                            except OSError:
                                pass
                        try:
                            process.stdin.close()
                        except Exception:
                            pass
                        stdin_closed = True

                    if eof_seen and process.poll() is not None:
                        break
                    if process.poll() is not None and line_queue.empty():
                        # Wait briefly for reader sentinel
                        try:
                            item = line_queue.get(timeout=0.5)
                            if item is None:
                                eof_seen = True
                        except queue.Empty:
                            pass
                        if eof_seen or process.poll() is not None:
                            break
            finally:
                if process.poll() is None:
                    _terminate_process_tree(process)
                try:
                    if process.stdin and not stdin_closed:
                        process.stdin.close()
                except Exception:
                    pass
                reader.join(timeout=2.0)
                try:
                    if process.stdout:
                        process.stdout.close()
                except Exception:
                    pass

        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")[-self.OUTPUT_LIMIT:]
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")[-self.OUTPUT_LIMIT:]
        git_changes = self._collect_git_changes(repo_worktree)
        violation = self._enforce_mandate_after_run(task, workspace, repo_worktree, branch, process.returncode, stdout, stderr, git_changes)
        if violation is not None:
            return violation
        task_with_meta = dict(task)
        task_with_meta["_stream_mode"] = True
        task_with_meta["_injected_events_count"] = injected_events_count
        return self._finalize_report(task_with_meta, workspace, repo_worktree, branch, process.returncode, stdout, stderr, git_changes)

    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping, poll_inbox=None):
        use_stream = bool(getattr(self.config, "executor_stream_json", False))
        attempted_resume = self._should_resume(task)
        if use_stream:
            res = self._execute_stream_json(
                task, workspace, heartbeat=heartbeat, cancelled=cancelled, stopping=stopping, poll_inbox=poll_inbox
            )
        else:
            res = super().execute(
                task, workspace, heartbeat=heartbeat, cancelled=cancelled, stopping=stopping, poll_inbox=poll_inbox
            )

        # Narrow automatic fallback (Phase D T19): only an explicit session/conversation
        # failure with no tool side effects may be retried once without --resume. Timeouts,
        # cancellation, model switches and unknown/observed writes must never be replayed.
        if attempted_resume and res.get("status") == "failed" and not cancelled() and not stopping.is_set():
            safe = self._resume_failure_is_safe(
                task, res, changed_files=self._result_changed_files(res)
            )
            if safe:
                fallback_task = dict(task)
                fallback_task["_disable_resume"] = True
                fallback_task["reuse_existing_workspace"] = True
                fallback_task["_resume_fallback_used"] = True
                if use_stream:
                    res = self._execute_stream_json(
                        fallback_task, workspace, heartbeat=heartbeat, cancelled=cancelled, stopping=stopping, poll_inbox=poll_inbox
                    )
                else:
                    res = super().execute(
                        fallback_task, workspace, heartbeat=heartbeat, cancelled=cancelled, stopping=stopping, poll_inbox=poll_inbox
                    )
        return res

    @staticmethod
    def _result_changed_files(res: dict) -> list:
        try:
            meta = json.loads(res.get("result") or "{}")
        except (ValueError, TypeError):
            return []
        return list(meta.get("changed_files") or []) if isinstance(meta, dict) else []

    def _finalize_report(self, task, workspace: Path, repo_worktree: Path, branch: str,
                         returncode: int, stdout: str, stderr: str, git_changes: dict) -> dict:
        if task.get("_stream_mode"):
            parsed = parse_agy_stream_json_output(stdout) or parse_agy_json_output(stdout)
        else:
            parsed = parse_agy_json_output(stdout)
        cli_status = (parsed or {}).get("status")
        succeeded = returncode == 0 and (parsed is None or cli_status == "SUCCESS")
        agent_response = (parsed or {}).get("response", "")
        report = {
            "mode": self.name,
            "task_id": task["id"],
            "attempt": task["attempt"],
            "return_code": returncode,
            "cli_status": cli_status,
            "conversation_id": (parsed or {}).get("conversation_id"),
            "duration_seconds": (parsed or {}).get("duration_seconds"),
            "num_turns": (parsed or {}).get("num_turns"),
            "usage": (parsed or {}).get("usage"),
            "agent_response": agent_response[:self.OUTPUT_LIMIT] if isinstance(agent_response, str) else "",
            "changed_files": git_changes["changed_files"],
            "diff_stat": git_changes["diff_stat"],
            "diff_preview": git_changes["diff_preview"],
            "worktree": str(repo_worktree),
            "branch": branch,
            "sandbox_enabled": bool(self.config.executor_sandbox),
            "resume_attempted": bool(self._should_resume(task) or task.get("_resume_fallback_used")),
            "resume_fallback_used": bool(task.get("_resume_fallback_used")),
            "stream_mode": bool(task.get("_stream_mode")),
            "injected_events_count": int(task.get("_injected_events_count") or 0),
            "stdout": stdout[-self.OUTPUT_LIMIT:],
            "stderr": stderr[-self.OUTPUT_LIMIT:],
            "notice": "Antigravity CLI 执行完成；变更留在独立 Git Worktree 中等待人工审查，不会自动提交或推送。",
            "generated_at": now(),
        }
        if task.get("continuation_wave"):
            report["continuation_wave"] = int(task["continuation_wave"])
        if task.get("parent_conversation_id"):
            report["parent_conversation_id"] = task["parent_conversation_id"]
        changed_count = len(git_changes["changed_files"])
        if succeeded:
            summary = f"Antigravity CLI 执行成功（变更文件 {changed_count} 项），已在独立 Git Worktree 等待人工审查。"
        else:
            summary = f"Antigravity CLI 执行失败（exit={returncode}, status={cli_status}），请查看执行日志。"
        extra_meta = {
            "worktree": str(repo_worktree),
            "branch": branch,
            "changed_files": git_changes["changed_files"],
            "conversation_id": (parsed or {}).get("conversation_id"),
        }
        if succeeded:
            self._maybe_capture_snapshot(task, repo_worktree, git_changes, report, extra_meta,
                                         include_unchanged=True)
            self._inspection_report(task, report, extra_meta)
            if "worktree" not in extra_meta:
                summary = "只读检查已完成，详见报告。"
        result = SimulatedExecutor._write_report(
            workspace,
            task,
            report,
            summary,
            extra_meta=extra_meta,
        )
        result["status"] = "ready_for_review" if succeeded else "failed"
        if succeeded:
            result["error"] = None
        else:
            # Preserve the CLI's own diagnostic (e.g. "conversation expired") so the
            # narrow session-failure detector can distinguish safe resume retries.
            detail = agent_response.strip()[:300] if isinstance(agent_response, str) else ""
            result["error"] = (
                f"agy_cli failed (exit={returncode}, status={cli_status})"
                + (f": {detail}" if detail else "")
            )
        return result


def create_executor(config, client=None, context_store=None, store=None):
    if config.executor_mode == "simulation":
        executor = SimulatedExecutor(config)
    elif config.executor_mode == "local_process":
        executor = ConfiguredProcessExecutor(config)
    elif config.executor_mode == "agy_cli":
        executor = AgyCliExecutor(config)
    elif config.executor_mode == "opensandbox":
        from .opensandbox_executor import OpenSandboxExecutor
        executor = OpenSandboxExecutor(config, client=client)
    elif config.executor_mode == "direct_model":
        from .direct_model_executor import DirectModelExecutor
        executor = DirectModelExecutor(config, client=client, context_store=context_store)
    else:
        raise UserError(f"unsupported executor mode: {config.executor_mode}")
    if store is not None and hasattr(executor, "store"):
        executor.store = store
    return executor
