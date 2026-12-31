from ..application.health import ServiceMonitor
from ..roles import COORDINATION, EXECUTION
from ..infrastructure.traffic import Traffic
from dataclasses import replace
import json
import os
from pathlib import Path
import uuid
from ..adapters.github_poller import GitHubPoller
from ..application.engine import Engine
from ..application.evaluation import EvaluationPipeline
from ..application.event_bus import ThreadEventBus
from ..application.inbox import MessageInbox
from ..application.memory import MemoryService
from ..application.outbox import OutboxDispatcher
from ..application.projects import ProjectService
from ..application.thread_manager import ThreadManager
from ..config import Config
from ..domain.errors import UserError
from ..governance.boundary import DENIED, protected_budget
from ..infrastructure.dependency_probe import DependencyProbe
from ..infrastructure.process_lock import StateLock
from ..infrastructure.store_factory import create_store
from ..rsi.engine import RSIEngine
from ..runtime.context.storage import ContextStore
from ..runtime.background_consumers import BackgroundConsumers
from ..runtime.journal_memory import JournalMemoryWorker
from ..runtime.memory_worker import (
    MemoryBackgroundScheduler,
    MemoryDecisionAgent,
    MemoryExtractionWorker,
    MemoryWorkerPool,
)
from ..runtime.cross_node import cross_node_preflight, explain_preflight, private_runtime
from ..runtime.jobs import BackgroundJobManager
from ..runtime.worker_budget import budget_ledger, save_task_token_limit, task_token_limit
from ..runtime.workers import Workers
from ..watchdog.service import Watchdog
from .storage import prepare_storage
from ..runtime.output_store import OutputStore


class Application:
    def __init__(
        self,
        state_dir: Path,
        config: Config = Config(),
        database_url: str | None = None,
        *,
        evaluator=None,
        model_gateway=None,
        channels=None,
        github_client=None,
        start_in_simulation=False,
    ):
        if config.runtime_role == "api":
            raise UserError("Use ApiRuntime for the isolated API")
        self.consumer_only = config.runtime_role == "consumer"
        if self.consumer_only and not (database_url or "").startswith(("postgresql://", "postgres://")):
            raise UserError("Independent consumers require a prepared PostgreSQL database")
        self._started = self._closed = False
        self._coordination_lock = None
        self._database_url = database_url
        if config.cross_node_enabled:
            preflight = cross_node_preflight(config, dsn=database_url or "")
            if not preflight["ok"]:
                raise UserError(f"跨节点执行依赖未通过预检：{explain_preflight(preflight)}")
            if not private_runtime(config, state_dir):
                raise UserError("跨节点运行目录必须与共享存储和工作区基线隔离")
        self.state_dir = state_dir.resolve()
        self.budget_dir = Path(config.shared_state_dir) if config.cross_node_enabled else self.state_dir
        role = getattr(config, "runtime_role", "all")
        if role in ("control-plane", "coordinator"):
            lock_name = role + ".lock"
        elif role in ("worker", "consumer"):
            lock_name = f"{role}-{os.getpid()}-{uuid.uuid4().hex[:6]}.lock"
        else:
            lock_name = "host.lock"
        self.lock = StateLock(self.state_dir, lock_name=lock_name)
        try:
            output_root = prepare_storage(self.state_dir)
            if config.cross_node_enabled:
                output_root = Path(config.shared_state_dir) / "out"
            storage_id = config.shared_storage_id if config.cross_node_enabled else ""
            self.outputs = OutputStore(output_root, storage_id=storage_id)
            self._executor_configs = {config.executor_mode: config}
            self._executor_mode_file = self.state_dir / "executor-mode"
            if role == "all" and config.executor_mode != "simulation" and not config.cross_node_enabled:
                self._executor_configs["simulation"] = replace(
                    config, executor_mode="simulation", evaluator_mode="rules",
                    mandate_permissions=(), planner_model="",
                )
                try:
                    saved_mode = self._executor_mode_file.read_text(encoding="utf-8").strip()
                except FileNotFoundError:
                    saved_mode = ""
                default_mode = "simulation" if start_in_simulation else config.executor_mode
                config = self._executor_configs.get(saved_mode, self._executor_configs[default_mode])
            if role in ("coordinator", "worker", "consumer") and database_url:
                from ..infrastructure.postgres_store import PostgresStore
                self.store = PostgresStore(database_url, config=config, migrate=False)
            else:
                self.store = create_store(self.state_dir, database_url, config=config)
            self.store.local_state_dir = self.state_dir
            self.store.model_settings_dir = self.budget_dir
            memory_host = ((role in COORDINATION or self.consumer_only) and "memory" in config.consumer_jobs
                           and config.memory_enabled and config.memory_background_enabled)
            if self.consumer_only and memory_host and (
                    config.memory_background_source != "journal" or not config.postgres_budget_ledger_id):
                raise UserError("Independent memory extraction requires journal and a shared PostgreSQL ledger")
            self.ledger = None
            if not self.consumer_only or memory_host or (
                    "reconcile" in config.consumer_jobs and config.postgres_budget_ledger_id):
                self.ledger = self.store.budget_ledger = budget_ledger(self.store, config, self.budget_dir)
            self.traffic = self.store.traffic = Traffic(config)
            self.consumers = (BackgroundConsumers(self.store, config, self.ledger)
                              if role in COORDINATION or self.consumer_only else None)
            # Stage E: project registry service shared by the HTTP layer.
            self.projects = ProjectService(self.store, config, self.state_dir)
            self.context_store = (ContextStore(self.store)
                                  if not self.consumer_only and config.context_management_enabled else None)
            resolved_evaluator = evaluator
            if resolved_evaluator is None and model_gateway is not None:
                resolved_evaluator = EvaluationPipeline(model_gateway=model_gateway)
            self.event_bus = ThreadEventBus(
                store=self.store,
                poll_interval=getattr(config, "cross_process_event_poll_interval", 0.5),
            )
            self.memory = MemoryService(self.store, config, self.state_dir,
                                        context_store=self.context_store)
            self.store.memory_config = config
            self.memory_scheduler = None
            background_gateway = model_gateway
            if memory_host and background_gateway is None:
                # Keep the scheduler independent from the request evaluator,
                # but reuse the configured provider when one is available.
                from ..adapters.models import HttpJsonModelGateway
                if (getattr(config, "evaluator_mode", "rules") == "model_gateway"
                        and getattr(config, "evaluator_endpoint", "")):
                    background_gateway = HttpJsonModelGateway(config)
            use_log = config.memory_background_source == "journal"
            if (memory_host
                    and (use_log or self.context_store is not None)
                    and background_gateway is not None
                    and callable(getattr(background_gateway, "complete_text", None))):
                owner_id = (getattr(config, "memory_background_owner_id", "") or "memory-background").strip()
                decision_agent = MemoryDecisionAgent(
                    background_gateway,
                    model_config=config if model_gateway is None else None, model_dir=self.budget_dir,
                    repository=config.repository,
                    owner_id=owner_id,
                    scope="resident",
                    max_tokens=min(700, max(128, int(getattr(config, "evaluator_max_tokens", 700)))),
                )
                options = dict(
                    decide=decision_agent,
                    limit=max(1, int(getattr(config, "memory_max_items", 3)) * 4),
                    lease_seconds=(config.consumer_lease_seconds if use_log else max(30.0, config.context_lease_seconds)),
                    dry_run=(getattr(config, "memory_background_mode", "shadow") == "shadow"
                             or not getattr(config, "memory_auto_publish_enabled", False)),
                    publish_limit=getattr(config, "memory_auto_publish_max_items", 1),
                    publish_scopes=getattr(config, "memory_auto_publish_scopes", ("resident",)),
                )
                if use_log:
                    extraction_worker = JournalMemoryWorker(self.memory, **options)
                else:
                    extraction_worker = MemoryExtractionWorker(
                        self.memory, worker_id=f"memory-background-{os.getpid()}",
                        auto_publish=config.memory_auto_publish_enabled, managed=True, **options)
                pool = MemoryWorkerPool(
                    extraction_worker,
                    max_workers=getattr(config, "memory_background_max_workers", 1),
                )
                self.memory_scheduler = MemoryBackgroundScheduler(
                    pool,
                    context_store=self.context_store,
                    interval_seconds=getattr(config, "memory_background_interval_seconds", 5.0),
                    max_tasks_per_tick=getattr(config, "memory_background_max_tasks_per_tick", 4),
                )
            if self.consumer_only:
                if memory_host and self.memory_scheduler is None:
                    raise UserError("No configured memory gateway for the independent consumer")
                if not self.consumers.jobs and self.memory_scheduler is None:
                    raise UserError("No enabled background consumer job")
                return
            self.engine = Engine(self.store, config, evaluator=resolved_evaluator, memory=self.memory, event_bus=self.event_bus)
            self.inbox = MessageInbox(self.engine)
            self.jobs = BackgroundJobManager(self.engine, config, self.state_dir, self.event_bus, inbox=self.inbox)
            art_dir = (getattr(config, "artifact_store_dir", "") or "").strip()
            snapshot_dir = Path(art_dir).expanduser().resolve() if art_dir else (self.state_dir / "snapshots")
            self.workers = Workers(self.engine, self.state_dir / "workspaces", snapshot_dir=snapshot_dir,
                                   context_store=self.context_store)
            from ..runtime.tool_artifacts import ToolArtifacts
            self.engine.router.artifacts = ToolArtifacts(snapshot_dir, lambda: self.workers.executor,
                                                         storage_id=storage_id)
            from ..application.delivery import DeliveryReview
            self.delivery = DeliveryReview(self.engine, self.outputs)
            self.engine.delivery = self.delivery
            self._executors = {config.executor_mode: self.workers.executor}
            self.thread_manager = ThreadManager(self.store)
            self.dependency_probe = DependencyProbe(config, database_url=database_url,
                                                    postgres_check=getattr(self.store, "check_database", None))
            self.watchdog = Watchdog(
                self.store,
                config,
                self.workers,
                engine=self.engine,
                event_bus=self.event_bus,
                model_gateway=model_gateway,
                dependency_probe=self.dependency_probe,
            )
            self.rsi = RSIEngine(self.store)
            self.outbox = OutboxDispatcher(
                self.store,
                notify=lambda _event: self.engine.wake.set(),
                config=config,
                channels=channels,
                state_dir=self.state_dir,
            )
            self.github_poller = GitHubPoller(self.engine, config, client=github_client)
            self.monitor = ServiceMonitor(self)
        except BaseException:
            try:
                if hasattr(self, "store"):
                    self.store.close()
            finally:
                self.lock.close()
            raise

    def get_task_token_limit(self):
        try:
            return task_token_limit(self.budget_dir, self.engine.config.executor_task_tokens)
        except (OSError, UserError):
            # A broken override must not hide the dashboard or silently lift the limit.
            return None

    @property
    def budget_requires_approval(self):
        return protected_budget(self._executor_configs.values())

    def set_task_token_limit(self, value):
        if self.budget_requires_approval or self.ledger.postgres:
            raise UserError(DENIED)
        return save_task_token_limit(self.budget_dir, value)

    def with_token_usage(self, tasks):
        routes = {}
        flows = {}
        triggers = [task["event_id"] for task in tasks if task.get("event_id")]
        if triggers:
            with self.store.tx(write=False) as db:
                rows = db.execute("SELECT trigger_id,plan_json FROM evaluations WHERE trigger_id IN ("
                                  + ",".join("?" for _ in triggers) + ")", triggers).fetchall()
            for row in rows:
                try:
                    plan = json.loads(row["plan_json"] or "{}")
                    routes[row["trigger_id"]] = plan.get("execution_model")
                    if plan.get("agent_flow"):
                        flows[row["trigger_id"]] = plan["agent_flow"]
                except (ValueError, TypeError, AttributeError):
                    continue
        try:
            usage = self.ledger.usage([t["id"] for t in tasks])
        except Exception:
            # Never report a failed accounting query as zero consumption.
            usage = None
        for task in tasks:
            task["token_usage"] = usage.get(task["id"]) if usage is not None else {"unavailable": True}
            task["execution_model"] = routes.get(task.get("event_id"))
            if task.get("event_id") in flows:
                from ..runtime.agent_flow import progress
                task["agent_flow"] = progress(self.budget_dir, task["id"], flows[task["event_id"]])
        return tasks

    @property
    def executor_modes(self):
        if len(self._executor_configs) < 2:
            return ()
        return tuple(sorted(self._executor_configs))

    def set_executor_mode(self, mode: str) -> str:
        if not isinstance(mode, str) or mode not in self.executor_modes:
            raise UserError("此模式未配置，或当前服务角色不支持网页切换。")
        with self.engine.execution_mode_change():
            if mode == self.engine.config.executor_mode:
                return mode
            if mode != "simulation" and "rsi" in self.engine.config.consumer_jobs:
                raise UserError(DENIED)
            with self.store.tx(write=False) as db:
                active_task = db.execute("SELECT 1 FROM tasks WHERE status IN ('queued','running','pausing','paused') LIMIT 1").fetchone()
                active_job = db.execute(
                    "SELECT 1 FROM background_jobs WHERE status IN ('running','needs_review') LIMIT 1").fetchone()
            if active_task or active_job or self.jobs.has_active_jobs():
                raise UserError("请等待排队、运行中的任务和后台作业结束后再切换模式。")
            config = self._executor_configs[mode]
            if mode not in self._executors:
                try:
                    self._executors[mode] = self.workers.build_executor(config)
                except RuntimeError as exc:
                    raise UserError("执行器初始化失败，请检查运行环境依赖与本地配置。") from exc
            pending = self._executor_mode_file.with_suffix(".tmp")
            try:
                pending.write_text(mode + "\n", encoding="utf-8")
                pending.replace(self._executor_mode_file)
            except OSError as exc:
                raise UserError("保存执行模式失败，请检查状态目录的写入权限。") from exc
            self.workers.executor = self._executors[mode]
            for service in (self.engine.router, self.engine.dispatcher, self.jobs, self.watchdog):
                service.config = config
            self.dependency_probe.config = config
            self.engine.config = config
            return mode

    def start(self, *, standby_stop=None):
        if self._closed:
            raise UserError("Application has already stopped")
        if self._started:
            return
        self._started = True
        try:
            self._start_services(standby_stop)
        except BaseException:
            self.close()
            raise

    def _start_services(self, standby_stop):
        if self.consumer_only:
            if standby_stop:
                raise UserError("Standby is only for coordinators")
            self._start_consumers()
            return
        config = self.engine.config
        role = config.runtime_role
        if standby_stop and (role != "coordinator" or self.store.backend != "postgresql"):
            raise UserError("Standby requires a PostgreSQL coordinator")
        if role in COORDINATION:
            if self.store.backend == "postgresql":
                from ..infrastructure.coordinator import Coordinator, CoordinatorBusy, occupied
                from ..domain.errors import DatabaseUnavailable
                while True:
                    try:
                        if not standby_stop or not occupied(self.store, config.repository):
                            self.store.coordinator = Coordinator(self._database_url, config)
                            break
                    except (CoordinatorBusy, DatabaseUnavailable):
                        if not standby_stop:
                            raise
                    if standby_stop():
                        self.close()
                        return
                self.outbox.recover_inflight()
            else:
                self._coordination_lock = StateLock(self.state_dir, "coordination.lock")
            self.store.expire_stale_subscriptions()
            if role != "all":
                self.event_bus.start_cross_process_sync()
            if self.store.backend == "postgresql":
                self.store.start_queue_wake(self._database_url, config, self.inbox.signal)
            self.inbox.start()
            self.jobs.start()
        if role in EXECUTION:
            if role == "worker" and self.store.backend == "postgresql":
                self.store.start_queue_wake(self._database_url, config, self.engine.wake)
            self.workers.start()
        if role in COORDINATION:
            self.outbox.start()
            self.watchdog.start()
            self.github_poller.start()
            self._start_consumers()
        self.monitor.start()

    def _start_consumers(self):
        self.consumers.start()
        if self.memory_scheduler is not None:
            self.memory_scheduler.start()

    def check_running(self):
        if self.consumer_only and (any(not t.is_alive() for t in self.consumers.threads)
                                   or self.memory_scheduler is not None and not self.memory_scheduler.running):
            raise UserError("A background consumer loop stopped")
        owner = getattr(self.store, "coordinator", None)
        if owner and owner.lost:
            raise UserError("Coordinator ownership lost. Stop this host before restarting.")

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            if not self.consumer_only:
                self.monitor.close()
            if self.consumers:
                self.consumers.close()
            if self.consumer_only:
                if self.memory_scheduler is not None:
                    self.memory_scheduler.shutdown(wait=True)
                self.event_bus.close()
            else:
                self._stop_services()
        finally:
            try:
                self.store.close()
            finally:
                if self._coordination_lock:
                    self._coordination_lock.close()
                self.lock.close()

    def _stop_services(self):
        self.jobs.close()
        self.inbox.close()
        if self.memory_scheduler is not None:
            self.memory_scheduler.shutdown(wait=True)
        self.delivery.sandbox.close()
        self.github_poller.close()
        self.watchdog.close()
        self.outbox.close()
        self.event_bus.close()
        self.workers.close()
        if (self.budget_dir / "agent-hooks.sqlite").is_file():
            from ..application import hooks
            try:
                hooks.flush()
            except (RuntimeError, TimeoutError):
                pass
        # An inactive executor can also own a warm environment after a mode switch.
        from ..runtime.verification_environment import VerificationEnvironments
        for executor in self._executors.values():
            client = getattr(executor, "client", None)
            if isinstance(getattr(client, "verification_environments", None), VerificationEnvironments):
                client.close()
