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
from .context.storage import InstructionLeaseLost
from .executors import create_executor
from .startup_timing import measure_worker, mark_timing


def execution_state(engine, task_id, assignment_id):
    """Read authority again at model and tool boundaries, including after sandbox waits."""
    with engine.store.tx(write=False) as db:
        task = db.execute(
            "SELECT t.* FROM tasks t JOIN assignments a ON a.id=t.current_assignment_id "
            "WHERE t.id=? AND a.id=? AND a.status='running' AND t.status='running' AND t.cancel_requested=0",
            (task_id, assignment_id)).fetchone()
        if not task or task["actor"] not in engine.config.allowed_actors or not verify_project_binding(db, dict(task))[0]:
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
                        or (not getattr(ledger, "postgres", False) and not (root / "worker-budget.sqlite").is_file())):
                    raise UserError("跨节点 Worker 缺少已配置的共享预算账本或 PostgreSQL")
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
        if getattr(self.engine.config, "runtime_role", "all") == "all":
            self.engine.recover()
        for i in range(self.engine.config.workers):
            thread = threading.Thread(target=self.loop, name=f"agent-worker-{i + 1}", daemon=False)
            thread.start()
            self.threads.append(thread)

    def close(self):
        self.stop.set()
        self.engine.wake.set()
        for thread in self.threads:
            thread.join()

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

    def loop(self):
        worker_id = threading.current_thread().name
        self._touch_worker_node(worker_id, status="alive")
        idle_ticks = 0
        retry_delay = 1
        try:
            while not self.stop.is_set():
                traffic = getattr(self.engine.store, "traffic", None)
                if traffic and (not traffic.executor_available or not traffic.model_allowed("executor")):
                    self.stop.wait(1)
                    self._touch_worker_node(worker_id)
                    continue
                with self.engine.execution_operation():
                    try:
                        task = self.engine.claim(worker_id=worker_id)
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
                        try:
                            self.execute(task)
                        except Exception as exc:
                            self.engine.finish(task["id"], "failed", error=f"{type(exc).__name__}: {exc}"[:1000],
                                               assignment_id=task.get("assignment_id"))
                if failed:
                    self.stop.wait(retry_delay)
                    retry_delay = min(5, retry_delay * 2)
                    self._touch_worker_node(worker_id)
                    continue
                retry_delay = 1
                if task is None:
                    self.engine.wake.wait(0.3)
                    self.engine.wake.clear()
                    idle_ticks += 1
                    if idle_ticks % 20 == 0 and not self.stop.is_set():
                        self._touch_worker_node(worker_id, status="alive")
                    continue
                idle_ticks = 0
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

        def _task_row():
            return self.engine.store.task(task["id"])["task"]

        def _owns_task() -> bool:
            """Re-check that this assignment still owns the task before any work."""
            row = _task_row()
            if row["status"] not in ("running", "pausing"):
                return False
            if str(row["current_assignment_id"] or "") != str(assignment_id):
                return False
            with self.engine.store.tx(write=False) as db:
                owned = db.execute(
                    "SELECT status FROM assignments WHERE id=? AND ticket_id=?",
                    (assignment_id, task["id"]),
                ).fetchone()
            return bool(owned and owned["status"] == "running")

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

        row = _task_row()
        service_task = (row.get("actor") or "").startswith("v1:")

        def revoked():
            return service_task and execution_state(self.engine, task["id"], assignment_id) is None

        if row["cancel_requested"]:
            # Cancellation is already durable; settle the assignment without
            # entering the executor so no side effect can start after it.
            self.engine.finish(task["id"], "cancelled", assignment_id=assignment_id)
            return
        if not _owns_task():
            _audit_stale("stale_assignment")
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

        if "checkpoint_stage" in task:
            directory = directory.with_name("r-" + assignment_id[:8])
            with self.engine.store.tx() as db:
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
            if not assignment_id or not _owns_task():
                return []
            # Peek first; the cursor advances only after durable ingestion (ack).
            try:
                pulled = self.engine.store.poll_assignment_events(assignment_id, acknowledge=False)
            except TypeError:
                pulled = self.engine.store.poll_assignment_events(assignment_id)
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

        lease_lost = threading.Event()
        hb_ticks = 0

        def _stop_if_not_owner() -> bool:
            if lease_lost.is_set():
                return True
            if not _owns_task():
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
                if callable(renew) and not renew_lease(renew, str(task["id"]), str(assignment_id)):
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
            row = _task_row()
            return bool(
                lease_lost.is_set()
                or row["cancel_requested"]
                or not _owns_task()
                or revoked()
            )

        def pausing():
            if not _owns_task():
                return False
            with self.engine.store.tx(write=False) as db:
                row = db.execute(
                    "SELECT status,current_assignment_id FROM tasks WHERE id=?", (task["id"],)
                ).fetchone()
            return bool(
                row and row["status"] == "pausing"
                and str(row["current_assignment_id"] or "") == str(assignment_id)
            )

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
        mark_timing('finish_start')
        self.engine.finish(
            task["id"], result.get("status", "failed"),
            result=result.get("result"), error=result.get("error"),
            workspace=result.get("workspace"),
            cursor_seq=max([key[1] for key in consumed_keys] or [task.get("start_seq", 0)]),
            stage=result.get("stage", task.get("checkpoint_stage", 0)),
            assignment_id=assignment_id,
        )
        mark_timing("finish_done", status=result.get("status"))
