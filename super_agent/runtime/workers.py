from contextlib import nullcontext
import hashlib
import socket
import uuid
from ..infrastructure import execution_lease
from ..infrastructure.traffic import count_event
from ..infrastructure import journal
import json
import logging
import os
import threading
import time
from pathlib import Path
from ..application.engine import Engine
from ..application.projects import verify_project_binding
from ..domain.mandates import verify_mandate
from ..domain.errors import UserError
from .cross_node import cross_node_shared_checks
from . import delivery_storage as assets
from .output_store import archive_bytes
from .shared_storage import publish_report, read_file, read_report
from .context.storage import InstructionLeaseLost
from .executors import create_executor
from .startup_timing import measure_worker, mark_timing
from .worker_resources import IdleProbe, WorkerMetrics, capacity
from .worktree_lifecycle import WorktreeMaintenance, Preserve, fingerprint


def execution_state(engine, task_id, assignment_id, *, worker=None):
    """Read authority again at model and tool boundaries, including after sandbox waits."""
    with engine.store.tx(write=False) as db:
        task = execution_lease.owned_state(db, engine.store, task_id, assignment_id,
                                           worker=worker, allow_cancel=False)
        if (not task or task["status"] != "running" or task["actor"] not in engine.config.allowed_actors
                or not verify_project_binding(db, dict(task))[0]):
            return None
        row = db.execute("SELECT * FROM mandates WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                         (task_id,)).fetchone()
        check = verify_mandate(dict(row) if row else None, repository=engine.config.repository,
                               executor_mode=engine.config.executor_mode)
        if not check.valid:
            return None
        version = db.execute(
            "SELECT COALESCE(MAX(version),0) AS n,MAX(CASE WHEN kind='readonly' THEN version ELSE 0 END) AS ro "
            "FROM task_directives WHERE task_id=?", (task_id,)).fetchone()
        return version["n"], frozenset(check.permissions), version["ro"] or 0


class Workers:
    """Own Worker threads, stream Thread Subscription events, and delegate execution."""
    def __init__(self, engine: Engine, directory: Path, executor=None, snapshot_dir: Path | None = None,
                 context_store=None):
        self.engine = engine
        self.directory = directory
        self.stop = threading.Event()
        self.threads = []
        self.metrics = WorkerMetrics()
        self.idle_probe = IdleProbe()
        self.limits = None
        self.node = hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16]
        self.instance = uuid.uuid4().hex
        self.worktrees = None
        self.snapshot_dir = snapshot_dir
        self.context_store = context_store
        self.executor = executor or self.build_executor(engine.config)
        if executor is not None:
            self._configure_snapshot_dir(executor, engine.config)

    def build_executor(self, config):
        executor = create_executor(config)
        # Inject trusted store state after construction so patch factories that
        # accept only `config` keep working. Project tasks then fail closed if a
        # binding was not attached by the Dispatcher.
        if hasattr(executor, "store") and getattr(executor, "store", None) is None:
            executor.store = self.engine.store
        if self.context_store is not None and hasattr(executor, "context_store"):
            executor.context_store = self.context_store
        self._configure_snapshot_dir(executor, config)
        return executor

    def _configure_snapshot_dir(self, executor, config):
        if hasattr(executor, "set_budget_path"):
            root = self.directory.parent
            ledger = getattr(self.engine.store, "budget_ledger", None)
            if getattr(config, "cross_node_enabled", False):
                root = Path(config.shared_state_dir)
                if (getattr(self.engine.store, "backend", "") != "postgresql"
                        or not root.is_absolute()
                        or not getattr(ledger, "postgres", False)
                        or not config.postgres_budget_ledger_id or ledger.id != config.postgres_budget_ledger_id
                        or not callable(getattr(executor, "set_budget_ledger", None))):
                    raise UserError("跨节点 Worker 需要同一已激活的 PostgreSQL 预算账本")
            if ledger and hasattr(executor, "set_budget_ledger"):
                executor.set_budget_ledger(ledger, root)
            else:
                executor.set_budget_path(root / "worker-budget.sqlite")
        if (
            self.snapshot_dir is not None
            and hasattr(executor, "set_snapshot_dir")
            and not (getattr(config, "artifact_store_dir", "") or "").strip()
        ):
            executor.set_snapshot_dir(self.snapshot_dir)

    def start(self):
        # A detached worker cannot infer that other workers stopped when it restarted.
        cfg = self.engine.config
        if (cfg.runtime_role == "worker" and self.engine.store.backend == "postgresql"
                and cfg.executor_mode == "direct_model"
                and not getattr(getattr(self.engine.store, "budget_ledger", None), "postgres", False)):
            raise UserError("独立 PostgreSQL 模型 Worker 需要已启用的共享 PostgreSQL 预算账本")
        if getattr(self.engine.config, "runtime_role", "all") == "all":
            self.engine.recover()
        self.limits = capacity(cfg, self.engine.store.backend)
        if cfg.worker_worktree_gc:
            self.worktrees = WorktreeMaintenance(self.engine.store, cfg, self.directory, self.metrics)
            self.worktrees.start()
        for i in range(self.limits["slots"]):
            thread = threading.Thread(target=self.loop, args=(i + 1,), name=self.identity(i + 1), daemon=False)
            thread.start()
            self.threads.append(thread)

    def snapshot(self):
        return {**(self.limits or {"configured": self.engine.config.workers, "slots": 0}),
                "repo_limit": self.engine.config.worker_repo_limit,
                "worktrees": self.worktrees.snapshot() if self.worktrees else {},
                "live": sum(t.is_alive() for t in self.threads), **self.metrics.snapshot()}

    def close(self):
        self.stop.set()
        self.engine.wake.set()
        for thread in self.threads:
            thread.join()
        if self.worktrees:
            self.worktrees.close()

    def _touch_worker_node(self, worker_id: str, *, status: str = "alive") -> None:
        if hasattr(self.engine.store, "upsert_worker_node"):
            try:
                role = getattr(self.engine.config, "runtime_role", "all")
                self.engine.store.upsert_worker_node(
                    worker_id,
                    role=role,
                    pid=os.getpid(),
                    status=status,
                )
            except Exception:
                count_event(self.engine.store, "heartbeat_failures")

    def identity(self, slot):
        return f"worker:{self.node}:{os.getpid()}:{self.instance}:{slot}"

    def _pulse(self, session):
        """Quiet waits keep the lease, never claim progress or consume instructions."""
        try:
            if not self.engine.heartbeat(session.task, session.assignment):
                return False
            renew = getattr(self.executor, "renew_context_lease", None)
            if callable(renew) and not renew(session.task, session.assignment):
                count_event(self.engine.store, "worker_lease_failures")
                return False
            self._touch_worker_node(session.worker)
        except Exception:
            # A transient outage is retryable only until the database deadline.
            count_event(self.engine.store, "worker_lease_failures")
        return True

    def loop(self, slot=None):
        worker_id = self.identity(slot or threading.get_ident())
        self._touch_worker_node(worker_id, status="alive")
        next_touch = time.monotonic() + 6
        retry_delay = 1
        probing = False
        try:
            while not self.stop.is_set():
                self.engine.wake.clear()
                traffic = getattr(self.engine.store, "traffic", None)
                if traffic and (not traffic.can_write() or not traffic.executor_available
                                or not traffic.model_allowed("executor")):
                    self.stop.wait(1)
                    self._touch_worker_node(worker_id)
                    continue
                timeout = self.engine.config.heartbeat_timeout
                session = execution_lease.Execution(self.engine.store, worker_id,
                                                     timeout if isinstance(timeout, (int, float)) else 20, self._pulse)
                session.worktrees = self.worktrees
                session.worker_metrics = self.metrics
                with self.engine.execution_operation(), session.lifetime():
                    try:
                        start = time.perf_counter()
                        task = self.engine.claim(worker_id=worker_id)
                        self.metrics.record("claim" if task else "empty_scan", start)
                        if task and os.getenv("SA_TIMING_DIR") and self.engine.config.executor_mode == "direct_model":
                            task["_timing_claim"] = time.perf_counter()
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "%s claim failed (%s), retrying in %ds", worker_id, type(exc).__name__, retry_delay
                        )
                        task = None
                        failed = True
                    else:
                        failed = False
                    if task is not None:
                        if probing:
                            # A timer, not a notification, found work. Peers can
                            # immediately help drain a backlog after a missed signal.
                            self.engine.wake.set()
                            probing = False
                        try:
                            with self.metrics.phase("worker"):
                                self.execute(task)
                        except Exception as exc:
                            try:
                                self.engine.finish(task["id"], "failed", error=f"{type(exc).__name__}: {exc}"[:1000],
                                                   assignment_id=task.get("assignment_id"))
                            except Exception as failure:
                                # A lost commit acknowledgement must not kill the consumer or replay effects.
                                logging.getLogger(__name__).warning("%s finish unavailable (%s)", worker_id,
                                                                   type(failure).__name__)
                                failed = True
                if failed:
                    self.stop.wait(retry_delay)
                    retry_delay = min(5, retry_delay * 2)
                    self._touch_worker_node(worker_id)
                    continue
                retry_delay = 1
                if task is None:
                    probing = False
                    while not self.stop.is_set():
                        notified = self.engine.wake.wait(0.3)
                        if time.monotonic() >= next_touch and not self.stop.is_set():
                            self._touch_worker_node(worker_id, status="alive")
                            next_touch = time.monotonic() + 6
                        if notified:
                            break
                        if self.idle_probe.due():
                            probing = True
                            break
                    continue
                next_touch = time.monotonic() + 6
                self._touch_worker_node(worker_id, status="alive")
        finally:
            self._touch_worker_node(worker_id, status="stopped")

    def worker_alive(self, worker_id):
        return any(thread.name == worker_id and thread.is_alive() for thread in self.threads)

    def _append_inbox(self, directory: Path, events: list[dict]) -> None:
        if not events or not directory.exists():
            return
        inbox_file = directory / "thread_inbox.jsonl"
        with inbox_file.open("a", encoding="utf-8") as handle:
            for item in events:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")

    @measure_worker
    def execute(self, task):
        import inspect

        directory = self.directory / task["id"] / f"attempt-{task['attempt']}"
        assignment_id = task.get("assignment_id")
        if not assignment_id:
            return

        session = execution_lease.current()
        if session:
            # Keep the full dispatch UUID without stacking two UUIDs on Windows.
            directory = self.directory / assignment_id[:2] / assignment_id

        def state():
            with self.engine.store.tx(write=False) as db:
                return execution_lease.owned_state(db, self.engine.store, task["id"], assignment_id,
                                                   worker=task.get("worker_id"))

        def _audit_stale(reason: str) -> None:
            short = str(assignment_id or "unknown")[:12]
            try:
                with self.engine.store.tx() as db:
                    self.engine.store.log(
                        db, task["id"],
                        f"Ignored completion from assignment {short} ({reason}); execution blocked.",
                        "warning",
                    )
            except Exception:
                pass

        row = state()
        if not row:
            _audit_stale("stale_assignment")
            return
        service_task = (row["actor"] or "").startswith("v1:")

        def revoked():
            return service_task and execution_state(
                self.engine, task["id"], assignment_id, worker=task.get("worker_id")) is None

        if row["cancel_requested"]:
            # Cancellation is already durable; settle the assignment without
            # entering the executor so no side effect can start after it.
            self.engine.finish(task["id"], "cancelled", assignment_id=assignment_id)
            return
        if getattr(self.engine.config, "cross_node_enabled", False):
            checks = cross_node_shared_checks(self.engine.config, ledger=getattr(self.engine.store, "budget_ledger", None))
            failed = [f"{name}={item.get('reason', 'failed')}" for name, item in checks.items()
                      if not item.get("ok")]
            if failed:
                self.engine.finish(task["id"], "blocked",
                                   error="cross_node_dependency_unavailable[" + ", ".join(failed) + "]",
                                   assignment_id=assignment_id)
                return

        config = self.engine.config
        project = task.get("project_id")
        if project in config.delivery_storage:
            try:
                root = self.snapshot_dir or self.directory.parent / "snapshots"
                for path in (self.directory, root):
                    assets.check_space(path, 0, config.monitor_disk_min_mb)
                if not task.get("_inspection"):
                    used = sum(assets.inventory(assets.vault(root, project), sampling=True).values())
                    if used >= config.delivery_storage[project]["quota_bytes"]:
                        raise assets.StorageLimit("delivery_quota_exceeded")
            except (OSError, UserError) as exc:
                count_event(self.engine.store, "delivery_storage_blocked")
                reason = str(exc) if isinstance(exc, assets.StorageLimit) else "delivery_storage_unavailable"
                self.engine.finish(task["id"], "blocked", error=reason, assignment_id=assignment_id)
                return

        if session or "checkpoint_stage" in task:
            if not session:
                directory = directory.with_name("r-" + assignment_id[:8])
            if directory.resolve() != self.directory.resolve() / directory.relative_to(self.directory) or directory.exists():
                raise RuntimeError("invalid or reused assignment workspace")
            with self.engine.store.tx() as db:
                if not execution_lease.owns(db, self.engine.store, task["id"], assignment_id,
                                            worker=task.get("worker_id"), lock=True):
                    return
                cursor = db.execute(
                    "UPDATE tasks SET workspace=? WHERE id=? AND status IN ('running','pausing') "
                    "AND current_assignment_id=?",
                    (str(directory), task["id"], assignment_id))
            if not cursor.rowcount:
                return
        inbox_events: list[dict] = []
        consumed_keys: set[tuple] = set()
        flushed_keys: set[tuple] = set()

        def event_key(ev: dict) -> tuple:
            return (str(ev.get("thread_id") or ""), int(ev.get("seq") or 0))

        def ack_event(ev: dict, *, applied=False) -> None:
            if not assignment_id or not hasattr(self.engine.store, "ack_assignment_events"):
                return
            try:
                self.engine.store.ack_assignment_events(
                    assignment_id, ev.get("thread_id") or "", ev.get("seq") or 0,
                    **({"applied": True} if applied else {}),
                )
            except Exception:
                pass

        def drain_subscription() -> list[dict]:
            # The read-only peek shares the ownership snapshot. Acks still use
            # independent writes after ingestion and revalidate the assignment.
            store = self.engine.store
            try:
                with store.tx(write=False) as db:
                    if not execution_lease.owns(db, store, task["id"], assignment_id, worker=task.get("worker_id")):
                        return []
                    pulled = store.poll_assignment_events(assignment_id, acknowledge=False)
            except TypeError:
                # Only legacy single-argument stores may use the consuming API.
                if "acknowledge" in inspect.signature(store.poll_assignment_events).parameters or not state():
                    raise
                pulled = store.poll_assignment_events(assignment_id)
            if pulled:
                known = {event_key(ev) for ev in inbox_events}
                for ev in pulled:
                    key = event_key(ev)
                    if key not in known:
                        inbox_events.append(ev)
                        known.add(key)
            unflushed = [ev for ev in inbox_events if event_key(ev) not in flushed_keys]
            if unflushed and directory.exists():
                self._append_inbox(directory, unflushed)
                for ev in unflushed:
                    flushed_keys.add(event_key(ev))
                    if not accepts_ack:
                        ack_event(ev)
            return pulled

        lease_lost = session.lost if session else threading.Event()
        hb_ticks = 0

        def _stop_if_not_owner() -> bool:
            if lease_lost.is_set():
                return True
            if not state():
                _audit_stale("stale_assignment")
                return True
            return False

        def renew_lease(method, *args, **kwargs):
            try:
                ok = method(*args, **kwargs)
            except Exception:
                count_event(self.engine.store, "worker_lease_failures")
                raise
            if ok is False:
                count_event(self.engine.store, "worker_lease_failures")
            return ok

        def heartbeat(output_bytes: int = 0, force_progress: bool = False):
            # Sandbox helpers may call from a thread without the caller's ContextVars.
            with session.bind() if session else nullcontext():
                return report_progress(output_bytes, force_progress)

        def report_progress(output_bytes, force_progress):
            nonlocal hb_ticks
            if assignment_id:
                hb_ticks += 1
                alive = renew_lease(self.engine.heartbeat, task["id"], assignment_id,
                                    output_bytes=output_bytes, force_progress=force_progress)
                if alive is False:
                    # The assignment is no longer the current owner (superseded,
                    # ended or the task left running). Stop this worker before it
                    # performs more work; finish() also rejects late writes.
                    lease_lost.set()
                    try:
                        with self.engine.store.tx() as db:
                            self.engine.store.log(
                                db, task["id"], "Worker heartbeat rejected: assignment is no longer current", "error")
                    except Exception:
                        pass
                # S5: the assignment heartbeat and the JIT execution lease advance
                # together. A lost lease / drifted epoch stops new work; the
                # executor's guarded write paths re-check the live lease as well.
                renew = getattr(self.executor, "renew_context_lease", None)
                if alive is not False and callable(renew) and not renew_lease(renew, str(task["id"]), str(assignment_id)):
                    lease_lost.set()
                    try:
                        with self.engine.store.tx() as db:
                            self.engine.store.log(
                                db, task["id"], "Worker lease renewal failed; execution must stop", "error")
                    except Exception:
                        pass
                if lease_lost.is_set():
                    raise RuntimeError("context_resume_blocked[lease_lost]")
                drain_subscription()
                if force_progress or hb_ticks % 5 == 0:
                    self._touch_worker_node(task.get("worker_id") or threading.current_thread().name, status="alive")
                if task.get("thread_id") and (force_progress or output_bytes > 0):
                    self.engine.event_bus.publish(task["thread_id"], "worker.progress", {
                        "task_id": task["id"],
                        "assignment_id": assignment_id,
                        "output_bytes": int(output_bytes or 0),
                        "force_progress": bool(force_progress),
                    })

        def cancelled():
            if lease_lost.is_set():
                return True
            if service_task:
                return revoked()
            current = state()
            return not current or bool(current["cancel_requested"])

        def pausing():
            current = state()
            return bool(current and current["status"] == "pausing")

        cancelled.pausing = pausing
        cancelled.execution_state = lambda: execution_state(self.engine, task["id"], assignment_id)

        def poll_inbox() -> list[dict]:
            drain_subscription()
            fresh = [ev for ev in inbox_events if event_key(ev) not in consumed_keys]
            if fresh:
                for ev in fresh:
                    consumed_keys.add(event_key(ev))
                seqs = [ev["seq"] for ev in fresh]
                try:
                    with self.engine.store.tx() as db:
                        self.engine.store.log(
                            db,
                            task["id"],
                            f"Worker absorbed {len(fresh)} live follow-up event(s) mid-execution (seqs={seqs}).",
                        )
                except Exception:
                    pass
                if task.get("thread_id"):
                    self.engine.event_bus.publish(task["thread_id"], "followup.injected", {
                        "task_id": task["id"],
                        "count": len(fresh),
                        "seqs": seqs,
                    })
            return fresh

        def ack_inbox(events: list[dict]) -> None:
            for ev in events or []:
                if isinstance(ev, dict):
                    ack_event(ev, applied=True)

        callbacks = {
            "heartbeat": heartbeat,
            "cancelled": cancelled,
            "stopping": self.stop,
            "poll_inbox": poll_inbox,
            "ack_inbox": ack_inbox,
        }
        try:
            parameters = inspect.signature(self.executor.execute).parameters
            executor_kwargs = {
                name: value for name, value in callbacks.items()
                if name in parameters
                and parameters[name].kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                )
            }
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                # `**kwargs` wrappers commonly forward straight to the concrete
                # executor. Add only the universally accepted callbacks; ack is
                # optional and must not be forwarded to an executor that does
                # not declare it.
                for name in ("heartbeat", "cancelled", "stopping", "poll_inbox"):
                    executor_kwargs.setdefault(name, callbacks[name])
        except (TypeError, ValueError):
            parameters = {}
            executor_kwargs = {}
        accepts_ack = "ack_inbox" in executor_kwargs

        def _invoke_executor(current_task):
            # Select the callback set once from the signature. A TypeError raised
            # inside the executor is a real failure and must never replay work.
            # Completion trust comes from the assignment id verified in the
            # transaction, never from the thread that happens to call finish().
            with journal.for_task(self.engine.store, current_task["id"], assignment_id, current_task["attempt"]):
                if session:
                    with self.engine.store.tx() as db:
                        execution_lease.require(db)
                from ..rsi.impact import REPOSITORY
                if current_task.get("repository") == REPOSITORY:
                    from ..rsi.verification import FrozenGate
                    from ..rsi.sandbox import DataSandbox
                    from ..domain.errors import UserError
                    try:
                        if not current_task.get("rsi_revision") or type(self.executor.client) is not DataSandbox:
                            return {"status": "blocked", "error": "RSI isolation unavailable"}
                        gate = FrozenGate(self.engine.store, self.engine.config, current_task)
                        return self.executor.execute(dict(current_task, _rsi_gate=gate), directory, **executor_kwargs)
                    except UserError as exc:
                        return {"status": "blocked", "error": str(exc)}
                return self.executor.execute(current_task, directory, **executor_kwargs)

        # Drain any follow-up events that arrived between claim() and execute()
        drain_subscription()
        if inbox_events:
            task = dict(task)
            existing = [ev for ev in (task.get("follow_up_events") or []) if isinstance(ev, dict)]
            seen = {event_key(ev) for ev in existing}
            added = []
            for ev in inbox_events:
                key = event_key(ev)
                if key not in seen:
                    added.append(ev)
                    seen.add(key)
            if added:
                task["follow_up_events"] = existing + added
            for ev in inbox_events:
                consumed_keys.add(event_key(ev))
                if not accepts_ack:
                    ack_event(ev)

        max_waves = int(getattr(self.engine.config, "max_followup_waves", 2))
        wave = 0
        result = {"status": "failed", "error": "executor produced no result"}

        while True:
            if _stop_if_not_owner():
                return
            if wave == 0 and pausing():
                result = {"status": "queued", "result": task.get("result"), "workspace": task.get("workspace")}
                break
            if revoked():
                result = {"status": "failed", "error": "client_access_revoked"}
                break
            try:
                with self.metrics.phase("executor"):
                    result = _invoke_executor(task)
            except InstructionLeaseLost:
                # A reply may arrive before the next heartbeat detects takeover.
                # Executor cleanup has run. Only the new owner may settle the task.
                lease_lost.set()
                _audit_stale("context_lease_lost")
                return
            except Exception:
                if lease_lost.is_set():
                    return
                raise
            if _stop_if_not_owner():
                return
            # Flush any events pulled before workspace existed
            unflushed = [ev for ev in inbox_events if event_key(ev) not in flushed_keys]
            if unflushed and directory.exists():
                self._append_inbox(directory, unflushed)
                for ev in unflushed:
                    flushed_keys.add(event_key(ev))
                    if not accepts_ack:
                        ack_event(ev)

            if result.get("status") != "ready_for_review" or cancelled() or self.stop.is_set():
                break
            if _stop_if_not_owner():
                return

            drain_subscription()
            unconsumed = [ev for ev in inbox_events if event_key(ev) not in consumed_keys]
            if not unconsumed or wave >= max_waves or pausing():
                break

            wave += 1
            for ev in unconsumed:
                consumed_keys.add(event_key(ev))

            task = dict(task)
            task["reuse_existing_workspace"] = True
            task["continuation_wave"] = wave
            task["follow_up_events"] = list(unconsumed)
            try:
                parsed_res = json.loads(result.get("result") or "{}")
                if isinstance(parsed_res, dict) and parsed_res.get("conversation_id"):
                    task["parent_conversation_id"] = parsed_res["conversation_id"]
            except (ValueError, TypeError):
                pass
            with self.engine.store.tx() as db:
                self.engine.store.log(
                    db,
                    task["id"],
                    f"Consuming {len(unconsumed)} in-flight Thread follow-up event(s) in continuation wave {wave}.",
                )

        if _stop_if_not_owner():
            return
        if getattr(self.engine.config, "cross_node_enabled", False):
            try:
                self._verify_workspace(task, directory, result)
            except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
                if _stop_if_not_owner():
                    return
                result = {"status": "blocked", "error": f"shared_artifact_unverified[{type(exc).__name__}]"}
        elif session:
            self._verify_workspace(task, directory, result)
        mark_timing('finish_start')
        with self.metrics.phase("finish"):
            self.engine.finish(
                task["id"], result.get("status", "failed"),
                result=result.get("result"), error=result.get("error"),
                workspace=result.get("workspace"),
                cursor_seq=max([key[1] for key in consumed_keys] or [task.get("start_seq", 0)]),
                stage=result.get("stage", task.get("checkpoint_stage", 0)),
                assignment_id=assignment_id,
            )
        mark_timing("finish_done", status=result.get("status"))

    def _verify_workspace(self, task, directory, result):
        if result.get("workspace") and result["workspace"] != str(directory):
            raise RuntimeError("workspace owner mismatch")
        shared = getattr(self.engine.config, "cross_node_enabled", False)
        if result.get("status") not in ("ready_for_review", "accepted"):
            return
        if not result.get("result") and not shared:
            return
        meta = json.loads(result["result"])
        if not isinstance(meta, dict):
            raise RuntimeError("invalid result")
        for key, expected in (("artifact", "report.json"), ("worktree", "repo")):
            if meta.get(key):
                path = directory / expected
                if Path(meta[key]).resolve() != path.absolute() or not path.exists():
                    raise RuntimeError("artifact owner mismatch")
        configured = task.get("project_id") in self.engine.config.delivery_storage
        if configured and (meta.get("snapshot_error") or meta.get("changed_files")
                           and not assets.VERSION.fullmatch(meta.get("snapshot_id") or "")):
            count_event(self.engine.store, "delivery_storage_blocked")
            reason = meta.get("snapshot_error")
            result.update(status="blocked", error=reason if reason in (
                "storage_low", "delivery_storage_busy", "delivery_quota_exceeded") else "delivery_snapshot_incomplete")
            return
        if shared and (not meta.get("snapshot_id") or not meta.get("artifact") or not result.get("workspace")):
            raise RuntimeError("missing shared delivery")
        if meta.get("artifact"):
            content = read_file(directory / "report.json", 16_000_000)
            if meta.get("sha256") != hashlib.sha256(content).hexdigest():
                raise RuntimeError("report digest mismatch")
        if any(meta.get(k) for k in ("snapshot_id", "snapshot_sha256", "snapshot_uri")):
            artifacts = self.engine.router.artifacts
            manifest = artifacts.manifest(task["id"], meta["snapshot_id"], meta["snapshot_sha256"])
            store = artifacts.snapshots
            if (manifest.get("request_id") != f"{task['id']}:{task['assignment_id']}"
                    or meta["snapshot_uri"] != store.uri(meta["snapshot_id"])):
                raise RuntimeError("snapshot owner mismatch")
            if configured and assets.VERSION.fullmatch(meta["snapshot_id"]):
                owner = manifest["owner"]
                if (owner["project_id"] != task["project_id"] or owner["binding_version"] != task["binding_version"]
                        or owner["base_commit"] != task["base_commit"] or manifest["head_sha"] != task["base_commit"]
                        or manifest["attempt"] != task["attempt"] or manifest["scope"] != "full"):
                    raise RuntimeError("delivery project mismatch")
                # Use the same immutable files for the working snapshot and
                # filtered delivery. Materialize a private editable copy on demand.
                files = artifacts.entries(manifest)
                package = archive_bytes(files) if files else b""
                meta["delivery_archive"] = {"files": len(files), "bytes": len(package),
                                            "sha256": hashlib.sha256(package).hexdigest()}
                meta["snapshot_request_id"] = manifest["request_id"]
                if not meta.get("conversation_id"):
                    try:
                        meta["archive_fingerprint"] = fingerprint(directory / "repo", expected=manifest["file_sha256"])
                    except (Preserve, OSError):
                        # The snapshot can still be delivered. No cleanup is authorized.
                        meta["archive_fingerprint"] = ""
                    meta.pop("worktree", None)
                    meta.pop("branch", None)
                if meta.get("mode") == "local_process":
                    meta["summary"] = "已保存可恢复的版本快照，等待人工审查。"
                result["result"] = json.dumps(meta, ensure_ascii=False)
            if shared:
                if (manifest.get("scope") != "full" or manifest.get("attempt") != task["attempt"]
                        or not store.storage_id or store.storage_id != self.engine.config.shared_storage_id):
                    raise RuntimeError("shared snapshot scope mismatch")
                uri = publish_report(store.root_dir, store.storage_id, content, meta["sha256"])
                report = read_report(store.root_dir, store.storage_id, uri, meta["sha256"], task["id"])
                if any(report.get(k) != meta[k] for k in ("snapshot_id", "snapshot_uri", "snapshot_sha256")):
                    raise RuntimeError("report snapshot mismatch")
                meta["artifact"] = uri
                meta["snapshot_request_id"] = manifest["request_id"]
                meta.pop("worktree", None)
                result["result"] = json.dumps(meta, ensure_ascii=False)
