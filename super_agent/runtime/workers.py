import json
import logging
import os
import threading
from pathlib import Path
from ..application.engine import Engine
from .executors import create_executor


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
        if self.context_store is not None and hasattr(executor, "context_store"):
            executor.context_store = self.context_store
        self._configure_snapshot_dir(executor, config)
        return executor

    def _configure_snapshot_dir(self, executor, config):
        if hasattr(executor, "set_budget_path"):
            executor.set_budget_path(self.directory.parent / "worker-budget.sqlite")
        if (
            self.snapshot_dir is not None
            and hasattr(executor, "set_snapshot_dir")
            and not (getattr(config, "artifact_store_dir", "") or "").strip()
        ):
            executor.set_snapshot_dir(self.snapshot_dir)

    def start(self):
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
                pass

    def loop(self):
        worker_id = threading.current_thread().name
        self._touch_worker_node(worker_id, status="alive")
        idle_ticks = 0
        retry_delay = 1
        try:
            while not self.stop.is_set():
                with self.engine.execution_operation():
                    try:
                        task = self.engine.claim(worker_id=worker_id)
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
                            self.engine.finish(task["id"], "failed", error=f"{type(exc).__name__}: {exc}"[:1000])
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

    def execute(self, task):
        directory = self.directory / task["id"] / f"attempt-{task['attempt']}"
        assignment_id = task.get("assignment_id")
        if "checkpoint_stage" in task:
            directory = directory.with_name("r-" + assignment_id[:8])
            with self.engine.store.tx() as db:
                db.execute("UPDATE tasks SET workspace=? WHERE id=? AND status IN ('running','pausing')",
                           (str(directory), task["id"]))
        inbox_events: list[dict] = []
        consumed_seqs: set[int] = set()
        flushed_seqs: set[int] = set()

        def drain_subscription() -> list[dict]:
            if not assignment_id:
                return []
            pulled = self.engine.store.poll_assignment_events(assignment_id)
            if pulled:
                inbox_events.extend(pulled)
            unflushed = [ev for ev in inbox_events if ev["seq"] not in flushed_seqs]
            if unflushed and directory.exists():
                self._append_inbox(directory, unflushed)
                for ev in unflushed:
                    flushed_seqs.add(ev["seq"])
            return pulled

        hb_ticks = 0

        def heartbeat(output_bytes: int = 0, force_progress: bool = False):
            nonlocal hb_ticks
            if assignment_id:
                hb_ticks += 1
                self.engine.heartbeat(task["id"], assignment_id, output_bytes=output_bytes, force_progress=force_progress)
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
            row = self.engine.store.task(task["id"])["task"]
            return bool(row["cancel_requested"] or row["status"] not in ("running", "pausing"))

        def pausing():
            with self.engine.store.tx(write=False) as db:
                return db.execute("SELECT status FROM tasks WHERE id=?", (task["id"],)).fetchone()["status"] == "pausing"

        cancelled.pausing = pausing

        def poll_inbox() -> list[dict]:
            drain_subscription()
            fresh = [ev for ev in inbox_events if ev["seq"] not in consumed_seqs]
            if fresh:
                for ev in fresh:
                    consumed_seqs.add(ev["seq"])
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

        def _invoke_executor(current_task):
            try:
                return self.executor.execute(
                    current_task,
                    directory,
                    heartbeat=heartbeat,
                    cancelled=cancelled,
                    stopping=self.stop,
                    poll_inbox=poll_inbox,
                )
            except TypeError as exc:
                if "poll_inbox" not in str(exc):
                    raise
                return self.executor.execute(
                    current_task,
                    directory,
                    heartbeat=heartbeat,
                    cancelled=cancelled,
                    stopping=self.stop,
                )

        # Drain any follow-up events that arrived between claim() and execute()
        drain_subscription()
        if inbox_events:
            task = dict(task)
            task["follow_up_events"] = task.get("follow_up_events", []) + list(inbox_events)
            for ev in inbox_events:
                consumed_seqs.add(ev["seq"])

        max_waves = int(getattr(self.engine.config, "max_followup_waves", 2))
        wave = 0
        result = {"status": "failed", "error": "executor produced no result"}

        while True:
            if wave == 0 and pausing():
                result = {"status": "queued", "result": task.get("result"), "workspace": task.get("workspace")}
                break
            result = _invoke_executor(task)
            # Flush any events pulled before workspace existed
            unflushed = [ev for ev in inbox_events if ev["seq"] not in flushed_seqs]
            if unflushed and directory.exists():
                self._append_inbox(directory, unflushed)
                for ev in unflushed:
                    flushed_seqs.add(ev["seq"])

            if result.get("status") != "ready_for_review" or cancelled() or self.stop.is_set():
                break

            drain_subscription()
            unconsumed = [ev for ev in inbox_events if ev["seq"] not in consumed_seqs]
            if not unconsumed or wave >= max_waves or pausing():
                break

            wave += 1
            for ev in unconsumed:
                consumed_seqs.add(ev["seq"])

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

        self.engine.finish(
            task["id"], result.get("status", "failed"),
            result=result.get("result"), error=result.get("error"),
            workspace=result.get("workspace"),
            cursor_seq=max(consumed_seqs, default=task.get("start_seq", 0)),
            stage=result.get("stage", task.get("checkpoint_stage", 0)),
        )
