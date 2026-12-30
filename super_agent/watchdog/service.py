"""Independent Watchdog for heartbeats, progress stalls, semantic soft loops, goal drift, and gentle nudges."""
from __future__ import annotations

from ..infrastructure import capture, journal
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import uuid

from ..adapters.models import HttpJsonModelGateway, _extract_json_object
from ..application.context_builder import redact_sensitive_text
from ..application.progress_evidence import FAILURE_CONNECTION, FAILURE_TIMEOUT
from ..application.recovery_policy import decide_recovery
from ..domain.clock import now
from ..ports.repositories import Repository

_VOLATILE_SIG_RE = re.compile(
    r"(?:\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b|\d{4}-\d{2}-\d{2}[t ][0-9:.+z-]+|\b\d+\b)"
)


def _action_diagnostics(current, task, db_ms, source, alive, expired):
    """Describe only observations already available at the decision point."""
    def age(value):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is None:
                return None
            delta = db_ms - round(instant.timestamp() * 1000)
            return delta if delta >= 0 else None
        except (OverflowError, OSError, ValueError, TypeError):
            return None

    managed = current.get("lease_until_ms") is not None
    stage = task.get("checkpoint_stage")
    return dict(version=1, managed=managed, timeout=("lease" if managed else "heartbeat") if expired else None,
                heartbeat_age_ms=age(current.get("heartbeat_at")),
                progress_age_ms=age(current.get("effective_progress_at") or current.get("progress_at")),
                liveness_source=source, worker_alive=alive if source in ("thread", "node") else None,
                checkpoint_stage=stage if type(stage) is int and stage >= 0 else None,
                effect_receipt="unknown")



def normalize_error_signature(error_text: str | None) -> str:
    """Collapse volatile timestamps, PIDs, and hex IDs to compare root failure signatures."""
    if not error_text:
        return ""
    cleaned = _VOLATILE_SIG_RE.sub("#", str(error_text).strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:240]


def describe_watchdog_action(action: str, retry_after_seconds: float = 0) -> tuple[str, str]:
    """Return (actions_taken, next_step) in operator-facing, non-sensitive language."""
    actions_taken = {
        "RECOVER": "已确认依赖恢复正常，重新排队执行。",
        "RECOVER_BACKOFF": f"临时故障，已安排约 {int(retry_after_seconds)} 秒后重试，未增加尝试次数。",
        "NUDGE": "已向执行中的任务发送一次纠偏提示。",
        "ESCALATE": "已停止自动恢复。",
        "ESCALATE_LOOP": "检测到重复输出，已停止任务。",
        "ESCALATE_DRIFT": "检测到执行偏离目标，已停止任务。",
        "ESCALATE_STALL": "检测到长时间无有效进展，已停止任务。",
        "ESCALATE_DEADLOCK": "检测到重复失败，已停止任务。",
        "ESCALATE_AUTH": "执行授权已失效，未自动重跑。",
        "ESCALATE_CANCEL": "任务已取消，已停止执行。",
        "ESCALATE_CONCURRENT": "执行器仍在运行，为避免重复执行已停止干预。",
    }.get(action, "已记录异常并停止自动处理。")
    next_step = {
        "RECOVER": "无需操作，任务将自动继续。",
        "RECOVER_BACKOFF": "无需操作，系统将在依赖恢复后继续。",
        "NUDGE": "无需操作，任务仍在运行。",
        "ESCALATE": "请在网页核对原因后决定是否重试。",
        "ESCALATE_LOOP": "请核对卡点并在原话题补充要求后再继续。",
        "ESCALATE_DRIFT": "请确认目标方向，再决定是否继续。",
        "ESCALATE_STALL": "请查看执行记录，确认是否继续或调整需求。",
        "ESCALATE_DEADLOCK": "相同失败已重复，请人工介入排查根因。",
        "ESCALATE_AUTH": "请重新发起任务以刷新授权。",
        "ESCALATE_CANCEL": "如需继续，请重新发起任务。",
        "ESCALATE_CONCURRENT": "等待当前执行结束后将自动处理，无需操作。",
    }.get(action, "请在网页查看执行详情。")
    return actions_taken, next_step


_LOG_NAMES = ("executor.stdout.log", "executor.stderr.log")
_TOOL_CALL = re.compile(r"^\[step \d+\]\s+([\w.-]+)\(")
_SUCCESS = re.compile(r'^\{\s*"ok"\s*:\s*true\b')
_CONTEXT_REF = re.compile(r'"context_ref"\s*:\s*"[^"]*"')


def _loop_signature(line: str) -> str:
    """Keep tool inputs lossless even when the logged result or preview was clipped."""
    match = _TOOL_CALL.match(line)
    if not match:
        return normalize_error_signature(line)
    try:
        args, end = json.JSONDecoder().raw_decode(line, match.end())
        if not isinstance(args, dict) or not line.startswith(") -> ", end):
            return ""
        params = json.dumps(args, sort_keys=True, separators=(",", ":"))
    except (ValueError, RecursionError):
        # A truncated call cannot establish equality of its unseen arguments.
        return ""
    result = line[end + len(") -> "):]
    # Progress in a successful result (line range, version, count, etc.) matters.
    # Only the observation ID may vary independently of the operation.
    outcome = _CONTEXT_REF.sub("", result, count=1) if _SUCCESS.match(result) else normalize_error_signature(result)
    return f"{match[1]}({params}) -> {outcome}"


def _log_window(
    workspace_dir: str | Path | None, cursor: str | None = None,
) -> tuple[list[tuple[str, str]], str]:
    """Read one bounded snapshot. Persist offsets and fingerprints, never log contents."""
    if not workspace_dir:
        return [], "{}"
    previous = json.loads(cursor) if cursor else {}
    entries = []
    positions = {}
    for name in _LOG_NAMES:
        path = Path(workspace_dir) / name
        try:
            if not path.is_file():
                continue
            with path.open("rb") as handle:
                size = handle.seek(0, 2)
                offset, anchor = previous.get(name, (0, ""))
                # A rotated or truncated file can start a new cycle at byte zero.
                if offset > size:
                    offset = 0
                if offset:
                    handle.seek(max(0, offset - 256))
                    if hashlib.sha256(handle.read(min(offset, 256))).hexdigest() != anchor:
                        offset = 0
                start = max(0, size - 32_768)
                handle.seek(start)
                tail = handle.read(size - start)
                positions[name] = (size, hashlib.sha256(tail[-256:]).hexdigest())
                fresh = tail[max(0, offset - start):]
        except OSError:
            continue
        for raw in fresh.decode("utf-8", errors="replace").splitlines():
            if len(raw.strip()) >= 6:
                entries.append((name, raw.strip()))
    return entries, json.dumps(positions)


def detect_repetitive_log_loop(workspace_dir: str | Path | None, threshold: int = 8) -> str | None:
    """Detect consecutive identical lines or 2-line alternating cycles in live executor logs."""
    return _repetitive_loop(_log_window(workspace_dir)[0], threshold)


def _repetitive_loop(entries: list[tuple[str, str]], threshold: int) -> str | None:
    if threshold < 3:
        return None

    for log_name in _LOG_NAMES:
        lines = [line for name, line in entries if name == log_name]
        if len(lines) < threshold:
            continue

        # 1. Consecutive identical line streak
        streak = 1
        for idx in range(1, len(lines)):
            if lines[idx] == lines[idx - 1]:
                streak += 1
                if streak >= threshold:
                    return f"repetitive log loop in {log_name} ({streak}x): {lines[idx][:120]}"
            else:
                streak = 1

        # 2. Alternating 2-line cycle (A, B, A, B, ...)
        if len(lines) >= threshold * 2:
            tail_window = lines[-(threshold * 2):]
            a, b = tail_window[0], tail_window[1]
            if a != b and all(tail_window[i] == (a if i % 2 == 0 else b) for i in range(len(tail_window))):
                return f"alternating 2-line loop in {log_name} ({threshold} cycles): {a[:80]} / {b[:80]}"

    return None


def detect_semantic_soft_loop(workspace_dir: str | Path | None, threshold: int = 5) -> str | None:
    """Detect non-consecutive or timestamp-varying normalized log/error repetition in recent output."""
    return _semantic_loop(_log_window(workspace_dir)[0], threshold)


def _semantic_loop(entries: list[tuple[str, str]], threshold: int) -> str | None:
    if threshold < 3 or len(entries) < threshold:
        return None

    recent = entries[-40:]
    counts: Counter[str] = Counter()
    samples: dict[str, tuple[str, str]] = {}
    for log_name, line in recent:
        sig = _loop_signature(line)
        if len(sig) < 12:
            continue
        counts[sig] += 1
        samples.setdefault(sig, (log_name, line))

    if not counts:
        return None
    top_sig, top_count = counts.most_common(1)[0]
    if top_count >= threshold:
        log_name, raw_sample = samples[top_sig]
        return f"semantic soft loop in {log_name} ({top_count}x normalized pattern): {raw_sample[:120]}"
    return None


class Watchdog:
    def __init__(
        self,
        store: Repository,
        config,
        workers=None,
        *,
        engine=None,
        event_bus=None,
        model_gateway=None,
        dependency_probe=None,
    ):
        self.store = store
        self.config = config
        self.workers = workers
        self.engine = engine
        self.event_bus = event_bus
        self.model_gateway = model_gateway
        # Optional callable(category) -> bool: whether a transient dependency has
        # recovered. Defaults to healthy; production wiring may probe services.
        self.dependency_probe = dependency_probe
        self.stop_event = threading.Event()
        self.thread = None
        self._last_semantic_check: dict[str, float] = {}

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, name="super-agent-watchdog", daemon=False)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=max(2.0, self.config.watchdog_interval + 1))

    def _loop(self):
        while not self.stop_event.wait(self.config.watchdog_interval):
            try:
                self.inspect_once()
            except Exception:
                # Watchdog failure is isolated; the host log/monitor can report it later.
                continue

    def _resolve_workspace_dir(self, assignment: dict) -> Path | None:
        ws = assignment.get("workspace")
        if ws:
            return Path(ws)
        if self.workers is not None and hasattr(self.workers, "directory"):
            return Path(self.workers.directory) / assignment["ticket_id"] / f"attempt-{assignment['attempt_no']}"
        return None

    def _worker_liveness(self, worker_id: str, heartbeat_cutoff: str) -> tuple[bool, str]:
        if self.workers and self.workers.worker_alive(worker_id):
            return True, "thread"
        if hasattr(self.store, "is_worker_node_alive"):
            try:
                return bool(self.store.is_worker_node_alive(worker_id, heartbeat_cutoff)), "node"
            except Exception:
                return False, "probe_error"
        return False, "unavailable"

    @staticmethod
    def _assignment_failure_category(assignment: dict) -> str:
        """Read the last classified failure category from structured evidence."""
        raw = assignment.get("progress_evidence") if isinstance(assignment, dict) else None
        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and obj.get("failure_category"):
                    return str(obj["failure_category"])
            except (ValueError, TypeError):
                pass
        # A stale heartbeat with no terminal evidence is most often a lost
        # connection to the executor; treat it as transient by default.
        return FAILURE_CONNECTION

    def _has_repeated_failure_deadlock(self, db, ticket_id: str, candidate_error: str) -> str | None:
        threshold = int(getattr(self.config, "repeated_failure_threshold", 2))
        if threshold < 2:
            return None
        rows = db.execute(
            "SELECT error FROM assignments WHERE ticket_id=? AND status IN ('failed','interrupted') "
            "AND error IS NOT NULL ORDER BY attempt_no DESC, created_at DESC LIMIT ?",
            (ticket_id, threshold - 1),
        ).fetchall()
        if len(rows) < threshold - 1:
            return None
        target_sig = normalize_error_signature(candidate_error)
        if not target_sig:
            return None
        if all(normalize_error_signature(r["error"]) == target_sig for r in rows):
            return target_sig
        return None

    def _semantic_gateway(self, task_id=None):
        if not getattr(self.config, "watchdog_semantic_enabled", True):
            return None
        if self.model_gateway is not None and callable(getattr(self.model_gateway, "complete_text", None)):
            return self.model_gateway
        if (
            getattr(self.config, "evaluator_mode", "rules") == "model_gateway"
            and (getattr(self.config, "evaluator_endpoint", "") or "").strip()
        ):
            from ..model_management import ModelSession, gateway
            session = ModelSession(getattr(self.store, "model_settings_dir", None), self.config, task_id,
                                   ledger=getattr(self.store, "budget_ledger", None))
            return gateway(self.config, "watchdog", HttpJsonModelGateway, session=session)
        return None

    def _run_llm_semantic_check(self, assignment: dict, entries: list[tuple[str, str]]) -> dict | None:
        try:
            gw = self._semantic_gateway(assignment.get("ticket_id"))
        except (ValueError, OSError):
            # A missing profile or credential must not disable rule-based checks.
            return None
        if gw is None:
            return None
        aid = assignment["id"]
        interval = float(getattr(self.config, "watchdog_semantic_interval", 30.0))
        now_mono = time.monotonic()
        last = self._last_semantic_check.get(aid)
        if last is not None and (now_mono - last) < interval:
            return None
        self._last_semantic_check[aid] = now_mono

        try:
            bundle = self.store.task(assignment["ticket_id"])
            task = bundle.get("task") or {}
        except Exception:
            return None

        tail_entries = entries[-30:]
        log_excerpt = "\n".join(f"[{name}] {ln}" for name, ln in tail_entries)
        log_excerpt = redact_sensitive_text(log_excerpt, max_chars=1500) if log_excerpt else "(no executor output yet)"

        sys_prompt = (
            "You are the Semantic Watchdog for an autonomous coding agent. "
            "Inspect the active task goal vs recent execution output and decide whether execution is healthy.\n"
            "Return ONLY a JSON object with keys:\n"
            '- "verdict": "ok" | "nudge" | "escalate"\n'
            '- "category": "ok" | "soft_loop" | "goal_drift" | "stall"\n'
            '- "reason": concise diagnosis (<200 chars)\n'
            '- "nudge_message": short corrective guidance if verdict is "nudge"'
        )
        usr_prompt = json.dumps({
            "task_title": redact_sensitive_text(str(task.get("title") or ""), max_chars=160),
            "task_goal": redact_sensitive_text(str(task.get("text") or ""), max_chars=600),
            "attempt": assignment.get("attempt_no"),
            "nudge_count": assignment.get("nudge_count", 0),
            "recent_output": log_excerpt,
        }, ensure_ascii=False, indent=2)

        try:
            with journal.for_task(self.store, assignment.get("ticket_id"), assignment.get("id")):
                raw = capture.invoke("watchdog", gw.complete_text, sys_prompt, usr_prompt, max_tokens=220)
            parsed = _extract_json_object(raw)
        except Exception:
            return None

        verdict = str(parsed.get("verdict") or "").lower().strip()
        if verdict not in ("nudge", "escalate"):
            return None
        return {
            "verdict": verdict,
            "category": str(parsed.get("category") or "goal_drift")[:40],
            "reason": redact_sensitive_text(str(parsed.get("reason") or "semantic anomaly detected"), max_chars=240),
            "nudge_message": redact_sensitive_text(str(parsed.get("nudge_message") or ""), max_chars=400),
        }

    @staticmethod
    def _build_nudge_message(diag: str, llm_diag: dict | None, next_nudge: int, max_nudges: int) -> str:
        if llm_diag and llm_diag.get("nudge_message"):
            guidance = llm_diag["nudge_message"]
            detail = llm_diag.get("reason") or diag
        else:
            detail = diag
            guidance = (
                "请立即停止当前重复操作，不要再重试完全相同的步骤；"
                "先只读核查上下文与报错根因，切换最小可行排查路径或总结当前卡点。"
            )
        return f"[Watchdog 轻纠偏 {next_nudge}/{max_nudges}] 检测到异常（{detail}）。\n纠偏建议：{guidance}"

    def _in_nudge_cooldown(self, assignment: dict, now_dt: datetime) -> bool:
        last_nudge = assignment.get("last_nudge_at")
        if not last_nudge:
            return False
        cooldown = float(getattr(self.config, "watchdog_nudge_cooldown", 15.0))
        try:
            last_dt = datetime.fromisoformat(str(last_nudge))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            return (now_dt - last_dt).total_seconds() < cooldown
        except ValueError:
            return False

    def inspect_once(self):
        now_dt = datetime.now(timezone.utc)
        heartbeat_cutoff = (now_dt - timedelta(seconds=self.config.heartbeat_timeout)).isoformat(timespec="milliseconds")
        progress_timeout = float(getattr(self.config, "progress_timeout", 0.0) or 0.0)
        progress_cutoff = (
            (now_dt - timedelta(seconds=progress_timeout)).isoformat(timespec="milliseconds")
            if progress_timeout > 0
            else None
        )
        loop_threshold = int(getattr(self.config, "loop_repeat_threshold", 8))
        soft_threshold = max(3, loop_threshold)
        semantic_enabled = bool(getattr(self.config, "watchdog_semantic_enabled", True))
        max_nudges = int(getattr(self.config, "watchdog_max_nudges", 1))

        if hasattr(self.store, "running_assignments"):
            candidates = self.store.running_assignments()
        else:
            candidates = self.store.stale_assignments(heartbeat_cutoff)

        actions = []
        for assignment in candidates:
            managed = assignment.get("lease_until_ms") is not None
            is_hb_stale = (assignment["lease_until_ms"] <= assignment["db_ms"] if managed
                           else assignment["heartbeat_at"] < heartbeat_cutoff)
            # Phase 4: prefer effective progress. A heartbeat or a repeated log
            # line advances progress_at/heartbeat_at but is not real progress.
            prog_ts = (
                assignment.get("effective_progress_at")
                or assignment.get("progress_at")
                or assignment["heartbeat_at"]
            )
            is_prog_stalled = bool(progress_cutoff and prog_ts < progress_cutoff)
            if not is_hb_stale and self._in_nudge_cooldown(assignment, now_dt):
                continue

            # These executors publish a completed round after the tool/command
            # loop returns. During review or revision its report is historical.
            # Live direct-model repeats are guarded inside run_tool_loop.
            live_logs = assignment.get("executor_type") not in ("direct_model", "opensandbox")
            ws_dir = self._resolve_workspace_dir(assignment)
            cursor = assignment.get("nudge_log_cursor")
            entries, position = _log_window(ws_dir, cursor) if live_logs else ([], "{}")
            if live_logs and assignment.get("nudge_count") and cursor is None:
                # Assignments nudged before the migration have no trusted boundary.
                with self.store.tx() as db:
                    db.execute(
                        "UPDATE assignments SET nudge_log_cursor=? "
                        "WHERE id=? AND status='running' AND nudge_log_cursor IS NULL",
                        (position, assignment["id"]),
                    )
                entries = []
            loop_diag = _repetitive_loop(entries, loop_threshold)
            soft_loop_diag = (
                _semantic_loop(entries, soft_threshold)
                if (semantic_enabled and not loop_diag)
                else None
            )
            llm_diag = None
            if entries and not (is_hb_stale or is_prog_stalled or loop_diag or soft_loop_diag):
                llm_diag = self._run_llm_semantic_check(assignment, entries)

            has_anomaly = bool(is_hb_stale or is_prog_stalled or loop_diag or soft_loop_diag or llm_diag)
            if not has_anomaly:
                continue

            # A node pulse or live local thread cannot extend a dispatch.
            worker_alive, source = ((not is_hb_stale, "lease") if managed else
                                    self._worker_liveness(assignment["worker_id"], heartbeat_cutoff))
            # Include output produced while the semantic gateway was thinking.
            # Keep all filesystem reads outside the database transaction.
            if live_logs and llm_diag:
                _, position = _log_window(ws_dir)
            post_tx_nudge = None
            post_tx_bus = []
            wake_workers = False
            # Phase 4: recovery metadata written back to the task. Reset per candidate.
            retry_after_seconds = 0
            failure_category = self._assignment_failure_category(dict(assignment))

            with self.store.tx() as db:
                self.store.lock_task(db, assignment["ticket_id"])
                current = db.execute(
                    "SELECT * FROM assignments WHERE id=? AND status='running'",
                    (assignment["id"],),
                ).fetchone()
                task = db.execute("SELECT * FROM tasks WHERE id=?", (assignment["ticket_id"],)).fetchone()
                if (not current or not task or task["current_assignment_id"] != assignment["id"]
                        or (managed and task["repository"] != self.config.repository)
                        or task["status"] not in ("running", "pausing")
                        or (task["status"] == "pausing" and not is_hb_stale)):
                    continue
                if is_hb_stale:
                    if managed:
                        from ..infrastructure.execution_lease import database_ms
                        if current["lease_until_ms"] > database_ms(db, self.store.backend):
                            continue
                    elif current["heartbeat_at"] >= heartbeat_cutoff:
                        continue
                elif (current["effective_progress_at"] != assignment.get("effective_progress_at")
                      or current["progress_at"] != assignment.get("progress_at")):
                    continue

                stamp = now()
                cur_dict = dict(current)
                cur_nudges = int(cur_dict.get("nudge_count") or 0)
                if cur_nudges != int(assignment.get("nudge_count") or 0):
                    # Another inspector issued a nudge while we were inspecting the old window.
                    continue
                diag_text = loop_diag or soft_loop_diag or (llm_diag["reason"] if llm_diag else "progress stalled")

                can_nudge = (
                    self.engine is not None
                    and not task["cancel_requested"]
                    and not is_hb_stale
                    and cur_nudges < max_nudges
                    and (llm_diag is None or llm_diag["verdict"] == "nudge")
                    and bool(loop_diag or soft_loop_diag or is_prog_stalled or (llm_diag and llm_diag["verdict"] == "nudge"))
                )

                ticket_row = db.execute("SELECT thread_id FROM tickets WHERE id=?", (task["id"],)).fetchone()
                thread_id = ticket_row["thread_id"] if ticket_row else None
                thread_key = None
                if thread_id:
                    th = db.execute("SELECT external_key FROM threads WHERE id=?", (thread_id,)).fetchone()
                    thread_key = th["external_key"] if th else None

                scope = journal.task_scope(db, self.store, task["id"], assignment["id"], task["attempt"])
                if can_nudge:
                    next_nudge = cur_nudges + 1
                    nudge_msg = self._build_nudge_message(diag_text, llm_diag, next_nudge, max_nudges)
                    db.execute(
                        "UPDATE assignments SET nudge_count=?, last_nudge_at=?, progress_at=?, nudge_log_cursor=? "
                        "WHERE id=? AND status='running'",
                        (next_nudge, stamp, stamp, position, assignment["id"]),
                    )
                    self.store.log(
                        db,
                        task["id"],
                        f"Watchdog action: NUDGE ({next_nudge}/{max_nudges}); assignment={assignment['id']}; reason={diag_text}.",
                        "warning",
                    )
                    scope.event(db, "watchdog.nudge", f"{assignment['id']}:{next_nudge}",
                                {"reason": diag_text, "message": nudge_msg})
                    post_tx_nudge = {
                        "external_id": f"watchdog-nudge-{assignment['id']}-{next_nudge}",
                        "repository": task["repository"],
                        "actor": task["actor"],
                        "thread_key": thread_key or (f"thread:{thread_id}" if thread_id else None),
                        "text": "补充说明：" + nudge_msg,
                        "thread_id": thread_id,
                        "nudge_count": next_nudge,
                        "reason": diag_text,
                    }
                    actions.append({
                        "action": "NUDGE",
                        "ticket_id": task["id"],
                        "assignment_id": assignment["id"],
                        "nudge_count": next_nudge,
                    })
                else:
                    if task["cancel_requested"]:
                        action = "ESCALATE"
                        task_status = "cancelled"
                        assignment_status = "cancelled"
                        assignment_err = "watchdog: cancelled task finalized"
                        task_err = None
                    elif task["status"] == "pausing":
                        action, task_status, assignment_status = "ESCALATE", "paused", "interrupted"
                        task_err = assignment_err = "watchdog: execution lost while pausing"
                        db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq) VALUES(?,?,?) "
                                   "ON CONFLICT DO NOTHING", (task["id"], "failed", 0))
                    elif loop_diag or soft_loop_diag:
                        action = "ESCALATE_LOOP"
                        task_status = "blocked"
                        assignment_status = "stalled"
                        assignment_err = f"watchdog: {loop_diag or soft_loop_diag}"
                        task_err = assignment_err
                    elif llm_diag and llm_diag["verdict"] == "escalate":
                        action = "ESCALATE_DRIFT"
                        task_status = "blocked"
                        assignment_status = "stalled"
                        assignment_err = f"watchdog ({llm_diag['category']}): {llm_diag['reason']}"
                        task_err = assignment_err
                    elif is_prog_stalled and not is_hb_stale:
                        action = "ESCALATE_STALL"
                        task_status = "blocked"
                        assignment_status = "stalled"
                        assignment_err = "watchdog: execution progress stalled beyond progress_timeout"
                        task_err = assignment_err
                    elif (managed and is_hb_stale and task["workspace"]
                          and (current["executor_type"] in ("local_process", "agy_cli", "opensandbox")
                               or (current["executor_type"] == "direct_model"
                                   and not self.config.context_takeover_enabled))):
                        # A process or remote command may still be running. Only
                        # verified context takeover can reconcile its effects.
                        action, task_status, assignment_status = "ESCALATE", "blocked", "interrupted"
                        task_err = assignment_err = "watchdog: unverified execution requires human review"
                    elif worker_alive:
                        # Never start a second Worker while the stale process may still be executing.
                        action = "ESCALATE"
                        task_status = "blocked"
                        assignment_status = "stale"
                        assignment_err = "watchdog: heartbeat expired"
                        task_err = "watchdog detected stale Worker heartbeat"
                    else:
                        # Phase 4 item 2-3: classify before acting. A stale heartbeat is
                        # only auto-recoverable when it is a transient fault with healthy
                        # dependencies, valid authorization, and no concurrent executor.
                        candidate_err = "watchdog: heartbeat expired"
                        deadlock_sig = self._has_repeated_failure_deadlock(db, task["id"], candidate_err)

                        failure_category = self._assignment_failure_category(cur_dict)
                        authorization_valid = (
                            task["repository"] == self.config.repository
                            and task["actor"] in self.config.allowed_actors
                        )
                        dependency_recovered = True
                        if failure_category in (FAILURE_CONNECTION, FAILURE_TIMEOUT) and self.dependency_probe is not None:
                            try:
                                dependency_recovered = bool(self.dependency_probe(failure_category))
                            except Exception:
                                dependency_recovered = False

                        decision = decide_recovery(
                            failure_category=failure_category,
                            worker_alive=worker_alive,
                            authorization_valid=authorization_valid,
                            cancel_requested=bool(task["cancel_requested"]),
                            paused=False,
                            awaiting_review=False,
                            attempt=task["attempt"],
                            max_attempts=self.config.max_attempts,
                            dependency_recovered=dependency_recovered,
                            repeated_failure_deadlock=bool(deadlock_sig),
                            base_seconds=float(getattr(self.config, "recovery_retry_base_seconds", 5.0)),
                            max_seconds=float(getattr(self.config, "recovery_retry_max_seconds", 60.0)),
                        )
                        action = decision["action"]
                        task_status = decision["task_status"]
                        assignment_status = "interrupted"
                        assignment_err = candidate_err
                        if deadlock_sig:
                            task_err = f"watchdog detected repeated failure deadlock ({deadlock_sig}); human decision required"
                        elif decision["action"] in ("RECOVER", "RECOVER_BACKOFF"):
                            task_err = f"watchdog classified {failure_category} as recoverable ({decision['reason']})"
                        else:
                            task_err = f"watchdog recovery withheld: {decision['reason']}"
                        retry_after_seconds = decision["retry_after_seconds"]

                    db.execute(
                        "UPDATE assignments SET status=?,ended_at=?,error=? WHERE id=?",
                        (assignment_status, stamp, assignment_err, assignment["id"]),
                    )
                    db.execute(
                        "UPDATE assignment_attempts SET status=?,ended_at=?,error=? WHERE assignment_id=? AND status='running'",
                        (assignment_status, stamp, assignment_err, assignment["id"]),
                    )
                    db.execute("UPDATE subscriptions SET status='closed' WHERE assignment_id=?", (assignment["id"],))
                    if task_status == "queued":
                        db.execute(
                            "INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) "
                            "SELECT ?,'recovery',COALESCE(MAX(last_event_seq),0),0 FROM subscriptions "
                            "WHERE assignment_id=? AND thread_id=? ON CONFLICT DO NOTHING",
                            (task["id"], assignment["id"], thread_id))
                    if managed:
                        from ..infrastructure.execution_lease import release_context
                        release_context(db, task["id"], assignment["id"])
                        if is_hb_stale:
                            db.execute("UPDATE worker_nodes SET status='lost',updated_at=? "
                                       "WHERE worker_id=? AND status='alive'", (stamp, assignment["worker_id"]))
                    # Phase 4: record failure category and the next eligible time.
                    # Only a backoff recovery defers execution; everything else clears it.
                    next_retry_at = None
                    if action == "RECOVER_BACKOFF" and retry_after_seconds > 0:
                        if managed and self.config.cross_node_enabled:
                            from ..infrastructure.execution_lease import database_ms, timestamp
                            next_retry_at = timestamp(database_ms(db, self.store.backend) + round(1000 * retry_after_seconds))
                        else:
                            next_retry_at = (now_dt + timedelta(seconds=retry_after_seconds)).isoformat(timespec="milliseconds")
                    db.execute(
                        "UPDATE tasks SET status=?,error=?,updated_at=?,next_retry_at=?,failure_category=?,"
                        "current_assignment_id=NULL WHERE id=?",
                        (task_status, task_err, stamp, next_retry_at, failure_category, task["id"]),
                    )
                    wake_workers = task_status == "queued" and not next_retry_at
                    db.execute("UPDATE tickets SET status=?,updated_at=? WHERE id=?", (task_status, stamp, task["id"]))
                    if thread_id:
                        next_th_status = "active" if task_status == "queued" else task_status
                        db.execute("UPDATE threads SET status=?, updated_at=? WHERE id=?", (next_th_status, stamp, thread_id))

                    self.store.log(
                        db,
                        task["id"],
                        f"Watchdog action: {action}; assignment={assignment['id']}; worker_alive={worker_alive}; reason={assignment_err}.",
                        "warning",
                    )
                    actions_taken, next_step = describe_watchdog_action(action, retry_after_seconds)
                    public_reason = redact_sensitive_text(str(task_err or assignment_err or ""), max_chars=240)
                    dedupe_token = normalize_error_signature(f"{failure_category}:{assignment_err}")[:120]
                    outbound = uuid.uuid4().hex
                    event = {"action": action, "reason": public_reason, "task_status": task_status}
                    try:
                        event["diagnostics"] = _action_diagnostics(
                            cur_dict, dict(task), assignment.get("db_ms"), source, worker_alive, is_hb_stale)
                    except Exception:
                        # Recording optional evidence cannot veto the already selected recovery.
                        pass
                    decision_event, _ = scope.event(db, "watchdog.action", outbound, event)
                    scope.event(db, "outbox.queued", outbound, parent=decision_event)
                    db.execute(
                        "INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
                        (
                            outbound,
                            "watchdog.action",
                            task["id"],
                            json.dumps({
                                "action": action,
                                "task_status": task_status,
                                "ticket_id": task["id"],
                                "thread_id": thread_id,
                                "thread_key": thread_key,
                                "assignment_id": assignment["id"],
                                "attempt": task["attempt"],
                                "repository": task["repository"],
                                "title": task["title"],
                                "error": task_err,
                                "failure_category": failure_category,
                                "retry_after_seconds": retry_after_seconds,
                                "reason": public_reason,
                                "actions_taken": actions_taken,
                                "next_step": next_step,
                                "dedupe_token": dedupe_token,
                            }, ensure_ascii=False),
                            "pending",
                            stamp,
                        ),
                    )
                    actions.append({
                        "action": action, "ticket_id": task["id"], "assignment_id": assignment["id"],
                        "failure_category": failure_category, "retry_after_seconds": retry_after_seconds,
                    })
                    if thread_id:
                        post_tx_bus.append((thread_id, "watchdog.action", {
                            "action": action,
                            "task_id": task["id"],
                            "task_status": task_status,
                            "reason": assignment_err,
                        }))
                        post_tx_bus.append((thread_id, "task.status", {
                            "task_id": task["id"],
                            "status": task_status,
                            "error": task_err,
                        }))

            # Perform external event injection & event bus notifications strictly outside DB transaction.
            if wake_workers and self.engine is not None:
                self.engine.wake_workers()
            if post_tx_nudge and self.engine is not None and post_tx_nudge.get("thread_key"):
                try:
                    self.engine.receive({
                        "source": "manual",
                        "external_id": post_tx_nudge["external_id"],
                        "repository": post_tx_nudge["repository"],
                        "actor": post_tx_nudge["actor"],
                        "kind": "comment",
                        "thread_key": post_tx_nudge["thread_key"],
                        "text": post_tx_nudge["text"],
                        "addressed": True,
                    })
                except Exception:
                    pass
                if self.event_bus is not None and post_tx_nudge.get("thread_id"):
                    self.event_bus.publish(post_tx_nudge["thread_id"], "watchdog.action", {
                        "action": "NUDGE",
                        "task_id": assignment["ticket_id"],
                        "nudge_count": post_tx_nudge["nudge_count"],
                        "reason": post_tx_nudge["reason"],
                    })

            if self.event_bus is not None:
                for th_id, ev_type, ev_payload in post_tx_bus:
                    self.event_bus.publish(th_id, ev_type, ev_payload)

        return actions
