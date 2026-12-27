"""Opt-in loopback capacity drill. Never takes a DSN, an endpoint or an existing state directory."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
from http.client import HTTPConnection
import json
import multiprocessing
import os
from pathlib import Path
import platform
import secrets
import subprocess
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from super_agent.infrastructure.traffic import percentiles
from tests.pg_pair import Pair, wait
from tests.p1_test_paths import git_temporary_directory


TASKS = "/api/v1/tasks"
COUNTERS = ("requests_num", "requests_queued", "acquire_timeouts", "lock_timeouts",
            "statement_timeouts", "deadlocks", "rejected", "commit_unknown", "disconnects")


def require(ok, reason):
    if not ok:
        raise AssertionError(reason)


def peak_mib():
    if os.name == "nt":
        import ctypes
        # PROCESS_MEMORY_COUNTERS begins with two DWORDs and eight SIZE_Ts.
        class Counters(ctypes.Structure):
            _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong),
                        ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]

        data = Counters()
        data.size = ctypes.sizeof(data)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(data), data.size):
            raise ctypes.WinError()
        return round(data.peak / 2**20, 2)
    import resource
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss /
                 (2**20 if platform.system() == "Darwin" else 1024), 2)


class Meter:
    """Keep round-specific samples instead of subtracting two rolling percentiles."""
    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.samples = defaultdict(list)
        self.statements = 0
        pool = store._pool
        sample, acquire = pool.sample, store.lock_event_key

        def timed(key, start):
            with self.lock:
                self.samples[key].append((time.perf_counter() - start) * 1000)
            sample(key, start)

        def event(db, source, key):
            start = time.perf_counter()
            acquire(db, source, key)
            if source == "capacity":
                with self.lock:
                    self.samples["capacity_lock_ms"].append((time.perf_counter() - start) * 1000)

        pool.sample = timed
        store.lock_event_key = event
        self.cpu = time.process_time()
        self.last = store.database_metrics()
        self.rejections = Counter()

    def watch(self, stack, target, method, label, *, claimed=False):
        original = getattr(target, method)

        @wraps(original)
        def measured(*args, **kwargs):
            start = time.perf_counter()
            result = original(*args, **kwargs)
            if not claimed or result is not None:
                elapsed = (time.perf_counter() - start) * 1000
                with self.lock:
                    self.samples[label].append(elapsed)
            return result

        if isinstance(target, type) and isinstance(vars(target).get(method), staticmethod):
            measured = staticmethod(measured)
        stack.enter_context(patch.object(target, method, measured))

    def worker(self, stack, app):
        from super_agent.application import dispatcher
        from super_agent.infrastructure.postgres_pool import Transaction

        self.watch(stack, app.engine, "claim", "claim_ms", claimed=True)
        self.watch(stack, dispatcher, "resolve_task_binding", "binding_ms")
        self.watch(stack, app.workers, "execute", "worker_ms")
        self.watch(stack, app.engine, "heartbeat", "heartbeat_ms")
        self.watch(stack, app.store, "poll_assignment_events", "inbox_ms")
        self.watch(stack, app.engine, "finish", "finish_ms")
        self.watch(stack, app.engine.delivery, "publish_ready", "publication_ms")
        execute = Transaction.execute

        def counted(tx, *args, **kwargs):
            with self.lock:
                self.statements += 1
            return execute(tx, *args, **kwargs)

        stack.enter_context(patch.object(Transaction, "execute", counted))

    def track_worktree(self, stack, git):
        from super_agent.runtime import executors

        original = executors._worktree_git_lock

        @contextmanager
        def timed_lock(*args, **kwargs):
            start = time.perf_counter()
            with original(*args, **kwargs):
                acquired = time.perf_counter()
                yield
                finished = time.perf_counter()
            with self.lock:
                self.samples["git_wait_ms"].append((acquired - start) * 1000)
                self.samples["git_add_ms"].append((finished - acquired) * 1000)

        stack.enter_context(patch.object(executors, "_worktree_git_lock", timed_lock))
        self.watch(stack, git, "_prepare_worktree", "worktree_ms")

    def take(self):
        current = self.store.database_metrics()
        cpu = time.process_time()
        with self.lock:
            samples, self.samples = self.samples, defaultdict(list)
            statements, self.statements = self.statements, 0
        result = {k: current[k] - self.last[k] for k in COUNTERS}
        with self.store.traffic.lock:
            reasons = Counter({k: v for k, v in self.store.traffic.events.items() if "_rejections_" in k})
            result["exports"] = {k: self.store.traffic.events[k] for k in ("export_retries", "export_failures")}
        result["rejections"] = dict(reasons - self.rejections)
        self.rejections = reasons
        result.update(statements=statements, cpu_s=round(cpu - self.cpu, 4), peak_mib=peak_mib(),
                      **{k: dict(percentiles(v), n=len(v), total=round(sum(v), 2)) for k, v in samples.items()})
        self.cpu, self.last = cpu, current
        return result


def node(channel, folder, cfg, dsn, delay):
    from super_agent.bootstrap.api import ApiRuntime
    from super_agent.bootstrap.application import Application
    from super_agent.infrastructure import capture, postgres_budget
    from super_agent.runtime.executors import SimulatedExecutor

    api = cfg.runtime_role == "api"
    factory = ApiRuntime if api else Application
    with channel, closing(factory(folder, cfg, dsn)) as app, ExitStack() as stack:
        # Use a high-resolution monotonic clock for short pool samples on Windows.
        stack.enter_context(patch("super_agent.infrastructure.postgres_pool.monotonic", time.perf_counter))
        meter = Meter(app.store)
        port = None
        if api:
            from super_agent.web_api.v1 import make_v1_server
            server = make_v1_server(app, 0)
            stack.callback(server.server_close)
            server.start()
            port = server.server_port
        else:
            if cfg.runtime_role == "worker":
                quota_lock = postgres_budget._lock

                def measured_lock(*args):
                    start = time.perf_counter()
                    quota_lock(*args)
                    with meter.lock:
                        meter.samples["quota_lock_ms"].append((time.perf_counter() - start) * 1000)

                stack.enter_context(patch.object(postgres_budget, "_lock", measured_lock))

                meter.worker(stack, app)
                git = None
                local = cfg.executor_mode == "local_process"
                if local:
                    from tests.mixed_capacity import instrument
                    git = app.workers.executor
                    meter.track_worktree(stack, git)
                    instrument(meter, stack, git)
                elif cfg.workspace_root:
                    from super_agent.runtime.executors import ConfiguredProcessExecutor
                    git = ConfiguredProcessExecutor(replace(cfg, executor_command=("git",)))
                    git.store = app.store
                    meter.track_worktree(stack, git)

                class Synthetic(SimulatedExecutor):
                    def execute(self, task, workspace, **callbacks):
                        def complete(*, budget):
                            time.sleep(delay.value / 1000)
                            usage = {"prompt_tokens": 17, "completion_tokens": 4}
                            budget.settle(capture.attempt_id(), usage)
                            return {"usage": usage}

                        if git and not local:
                            # Exercise real metadata creation and checkout; never launch an Agent CLI.
                            git._prepare_worktree(task, workspace)
                            task = dict(task, reuse_existing_workspace=True)
                        started = time.perf_counter()
                        capture.invoke("executor", complete, budget=app.ledger.worker(task["id"], cfg))
                        with meter.lock:
                            meter.samples["model_budget_ms"].append((time.perf_counter() - started) * 1000)
                        if local:
                            return git.execute(task, workspace, **callbacks)
                        return super().execute(task, workspace, **callbacks)

                app.workers.executor = Synthetic(cfg)
                meter.watch(stack, app.workers.executor, "execute", "executor_ms")
            app.start()
        channel.send(port)
        while True:
            if channel.poll(0.2):
                if channel.recv() == "stop":
                    return
                data = meter.take()
                if cfg.runtime_role == "worker" and app.workers.worktrees:
                    data["worktree_counts"] = app.workers.worktrees.snapshot()
                channel.send(data)
            if not api:
                app.check_running()


def receive(channel):
    require(channel.poll(60), "service startup or metrics timeout")
    return channel.recv()


@contextmanager
def service(root, name, cfg, dsn, delay):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=node, args=(child, root / name, cfg, dsn, delay))
    process.start()
    child.close()
    try:
        yield parent, receive(parent)
    finally:
        with parent:
            if process.is_alive():
                try:
                    parent.send("stop")
                except (BrokenPipeError, EOFError):
                    pass
                process.join(12)
            if process.is_alive():
                process.terminate()
            process.join(10)
            require(not process.is_alive(), "service did not exit")


def burst(n, call):
    gate = threading.Barrier(n + 1, timeout=30)

    def client(i):
        gate.wait()
        start = time.perf_counter()
        status, value = call(i)
        end = time.perf_counter()
        return status, value, (end - start) * 1000, end

    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(client, i) for i in range(n)]
        start = time.perf_counter()
        gate.wait()
        results = [f.result() for f in futures]
    return start, max(row[3] for row in results), results


def summarize(results, expected):
    statuses = Counter(r[0] for r in results)
    require(set(statuses) <= {expected, 429, 503}, f"unexpected statuses {statuses}")
    ok = [r for r in results if r[0] == expected]
    require(ok, "no successful requests")
    return dict(status=dict(statuses), latency_ms=percentiles(r[2] for r in ok),
                rejection_ms=percentiles(r[2] for r in results if r[0] != expected))


def duration(rows, start, end):
    values = [(datetime.fromisoformat(r[end]) - datetime.fromisoformat(r[start])).total_seconds() * 1000
              for r in rows]
    require(all(v >= 0 for v in values), "invalid lifecycle timestamps")
    return percentiles(values)


def verify(rows, receipts, tasks, expected=None):
    require(len(rows) == len(receipts) == len(set(receipts)) and
            {r["receipt_id"] for r in rows} == set(receipts), "missing or duplicate receipt or join")
    require(all(r["status"] == "completed" and r["event_id"] for r in rows), "routing failed")
    result = dict(route_ms=duration(rows, "created_at", "completed_at"))
    if tasks:
        ids = {r["task_id"] for r in rows}
        require(len(ids) == len(rows) and None not in ids, "missing or duplicate task")
        for r in rows:
            terminal = "ready_for_review" if expected is None else expected[r["receipt_id"]]
            require(r["state"] == terminal and r["assignment"] == "succeeded"
                    and r["artifact"] == r["owner"] and r["notification"] == "delivered",
                    "execution or delivery mismatch")
            require((r["charge"], r["disputed"], r["tokens"], r["nano_usd"], r["reconciliation"])
                    == ("settled", False, 21, 25000, "matched"), "ledger mismatch")
        result.update(queue_ms=duration(rows, "queued", "started_at"),
                      execution_ms=duration(rows, "started_at", "ended_at"),
                      completion_ms=duration(rows, "created_at", "ended_at"),
                      notification_ms=duration(rows, "ended_at", "delivered_at"),
                      delivery_ms=duration(rows, "created_at", "delivered_at"),
                      tokens=len(rows) * 21, nano_usd=len(rows) * 25000)
    else:
        ordered = sorted(rows, key=lambda r: r["sequence"])
        require([r["sequence"] for r in ordered] == list(range(1, len(rows) + 1))
                and len({r["ordering_key"] for r in rows}) == 1
                and all(r["task_id"] is None for r in rows)
                and [r["completed_at"] for r in ordered] == sorted(r["completed_at"] for r in rows),
                "same-topic order or question routing mismatch")
    return result


def failure_reason(message):
    """Bounded diagnostic categories only. Never include raw errors or paths."""
    text = (message or "").lower()
    for label, fragment in (
        ("git-lock", "timed out waiting for git worktree lock"),
        ("git-checkout", "git worktree checkout failed"), ("git-create", "git worktree creation failed"),
        ("sharing", "winerror 32"), ("permissions", "permissionerror"),
        ("executor-timeout", "exceeded task_timeout"), ("git-timeout", "timeoutexpired"),
        ("lease", "lease"), ("owner", "owner"), ("snapshot", "snapshot"),
        ("deadline", "timed out"), ("process", "exit code"),
    ):
        if fragment in text:
            return label
    return "unknown"


DETAIL = """
SELECT m.receipt_id,m.event_id,m.status,m.created_at,m.completed_at,m.task_id,m.sequence,m.ordering_key,
       t.status AS state,t.created_at AS queued,a.started_at,a.ended_at,a.status AS assignment,
       a.id AS owner,f.assignment_id AS artifact,d.status AS notification,d.delivered_at,b.status AS charge,
       b.disputed,b.tokens,b.nano_usd,u.reconciliation
FROM message_inbox m
LEFT JOIN tasks t ON t.id=m.task_id AND t.event_id=m.event_id
LEFT JOIN assignments a ON a.ticket_id=t.id
LEFT JOIN artifacts f ON f.ticket_id=t.id AND f.kind='execution-report'
LEFT JOIN outbound_deliveries d ON d.ticket_id=t.id AND d.milestone=t.status
LEFT JOIN budget_entries b ON b.task_id=t.id AND b.assignment_id=a.id AND b.kind='charge'
LEFT JOIN model_usage u ON u.attempt_id=b.attempt_id AND u.budget_ledger_id=b.ledger_id
WHERE m.receipt_id=ANY(?)
"""


class Lab:
    def __init__(self, root, pair, stack, output, *, worktree=False, slots=1):
        from super_agent.bootstrap.application import Application
        from super_agent.config import Config
        from super_agent.infrastructure import service_accounts
        from super_agent.infrastructure.postgres_budget import policy
        from super_agent.infrastructure.postgres_store import PostgresStore

        self.root, self.stack, self.output = root, stack, output
        self.dsn = pair.dsn(pair.a)
        self.delay = multiprocessing.get_context("spawn").Value("i", 100)
        self.channels, self.ports, self.ids = {}, [], []
        self.workers = self.questions = 0
        client = "app" + uuid4().hex
        self.secret = secrets.token_urlsafe(32)
        ledger = str(uuid4())
        cfg = Config(repository="lab/" + client, allowed_actors=["alice", "v1:" + client], dashboard_actor="alice",
                     consumer_jobs=(), workers=slots, step_delay=0.01, watchdog_semantic_enabled=False,
                     postgres_budget_ledger_id=ledger, api_offline_max_pending=2,
                     executor_input_usd_per_million=1, executor_output_usd_per_million=2,
                     managed_workspace_root=str(root / "projects"))
        with closing(PostgresStore(self.dsn, config=cfg)) as seed, seed.tx() as db:
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                       (ledger, policy(cfg, cfg.executor_task_tokens)))
        self.cfg = replace(cfg, postgres_ha_standby="sa_peer",
                           postgres_ha_system_id=str(pair.scalar(pair.a, "SELECT system_identifier "
                                                                         "FROM pg_control_system()")))
        self.app = stack.enter_context(closing(Application(root / "driver",
                                                          replace(self.cfg, runtime_role="coordinator"), self.dsn)))
        project = self.app.projects.create_managed_project(
            repository=cfg.repository, owner="alice", source="manual", display_name="capacity")["id"]
        self.worktree = worktree
        if worktree:
            path = self.rows("SELECT root_ref FROM projects WHERE id=?", project)[0]["root_ref"]
            self.cfg = replace(self.cfg, workspace_root=path)
        service_accounts.configure(self.app.store, client, self.secret, [project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.body = dict(instruction="Add reporting tests", project_id=project)
        # Use a high-resolution monotonic clock for short pool samples on Windows.
        stack.enter_context(patch("super_agent.infrastructure.postgres_pool.monotonic", time.perf_counter))
        self.meter = Meter(self.app.store)
        self.emit("environment", slots=slots, worktree=worktree, os=platform.platform(), cores=os.cpu_count(), python=platform.python_version(),
                  postgres=pair.scalar(pair.a, "SHOW server_version"), pool=cfg.postgres_pool_max_size,
                  durability=pair.scalar(pair.a, "SHOW synchronous_commit"), per_client=cfg.http_max_per_client)

    def emit(self, scenario, **fields):
        if scenario == "passed" and self.worktree:
            self.check_worktrees()
        self.output(dict(scenario=scenario, apis=len(self.ports), workers=self.workers,
                         delay_ms=self.delay.value, **fields))

    def add(self, role):
        name = role + str(len(self.channels))
        start = time.perf_counter()
        channel, port = self.stack.enter_context(service(
            self.root, name, replace(self.cfg, runtime_role=role), self.dsn, self.delay))
        self.channels[name] = channel
        if port:
            self.ports.append(port)
        if role == "worker":
            self.workers += 1
        self.emit("start", role=role, seconds=round(time.perf_counter() - start, 3))

    def metrics(self):
        for channel in self.channels.values():
            channel.send("metrics")
        return dict(driver=self.meter.take(), **{k: receive(v) for k, v in self.channels.items()})

    def http(self, i, path=TASKS, key=None, *, body=None, secret=None):
        fields = {"Authorization": "Bearer " + (secret or self.secret)}
        if key:
            fields.update({"Idempotency-Key": key, "Content-Type": "application/json"})
        with closing(HTTPConnection("127.0.0.1", self.ports[i % len(self.ports)], timeout=15)) as conn:
            conn.request("POST" if key else "GET", path, json.dumps(body or self.body) if key else None, fields)
            with conn.getresponse() as response:
                if response.status in (429, 503):
                    require(int(response.getheader("Retry-After", 0)) > 0, "missing retry delay")
                if response.status == 200 and path.endswith("/stream"):
                    require(response.readline().strip() == b"event: snapshot", "missing SSE snapshot")
                    data = json.loads(response.readline()[6:])
                    require(response.readline().strip() == ("id: " + str(data["cursor"])).encode(),
                            "invalid SSE cursor")
                else:
                    data = json.loads(response.read())
                if response.status in (429, 503):
                    data["retry_after"] = int(response.getheader("Retry-After"))
                return response.status, data

    def rows(self, sql, *params):
        with self.app.store.tx(write=False) as db:
            return db.execute(sql, params).fetchall()

    def drain(self, receipts, tasks, *, sustained=False, expected=None):
        peak = 0

        def check():
            nonlocal peak
            rows = self.rows(DETAIL, receipts)
            if any(r["state"] in ("blocked", "failed", "cancelled") for r in rows):
                errors = self.rows(
                    "SELECT t.error AS task_error,a.error AS assignment_error FROM message_inbox m "
                    "JOIN tasks t ON t.id=m.task_id LEFT JOIN assignments a ON a.ticket_id=t.id "
                    "WHERE m.receipt_id=ANY(?) AND t.status IN ('blocked','failed','cancelled')", receipts)
                reasons = Counter(failure_reason(e["assignment_error"] or e["task_error"]) for e in errors)
                self.emit("failed", reasons=dict(reasons), requested=len(receipts))
                raise AssertionError(f"execution failure: {dict(reasons)}")
            require(len(rows) == len(receipts), "receipt count or join mismatch")
            pending = 0
            for row in rows:
                terminal = "ready_for_review" if expected is None else expected[row["receipt_id"]]
                require(row["status"] not in ("failed", "needs_review") and
                        row["state"] in (None, "queued", "running", terminal),
                        f"unexpected state {row['status']} / {row['state']}")
                pending += row["status"] != "completed" or tasks and row["state"] != terminal
            peak = max(peak, pending)
            if not pending and (not tasks or all(r["notification"] == "delivered" for r in rows)):
                return rows
            return None

        # A long window can leave a full queue. Avoid flooding the database
        # with large joins while execution is still in progress.
        if sustained:
            def settled():
                states = self.rows(
                    "SELECT count(*) AS n FROM message_inbox m LEFT JOIN tasks t ON m.task_id=t.id "
                    "WHERE m.receipt_id=ANY(?) AND (m.status IN ('queued','processing') "
                    "OR t.status IN ('queued','running'))", receipts)
                return states[0]["n"] == 0
            wait(settled, timeout=480)
        rows = wait(check, timeout=180)
        finished = time.perf_counter()
        stats = verify(rows, receipts, tasks, expected)
        if tasks:
            self.ids.extend(r["task_id"] for r in rows)
        else:
            self.questions += len(rows)
        self.audit()
        return finished, dict(peak_unfinished_after_burst=peak, **stats)

    def worktree_counts(self):
        return {r["state"]: r["n"] for r in self.rows(
            "SELECT state,count(*) AS n FROM worker_worktrees GROUP BY state")}

    def check_worktrees(self):
        # This fixture publishes only report.json, never a path into a tree.
        # Measure maintenance tail separately, after delivery and accounting.
        started = time.monotonic()
        expected = len(self.ids)
        enabled = getattr(self.cfg, "worker_worktree_gc", False)
        counts = {}
        if enabled:
            while True:
                counts = self.worktree_counts()
                if (counts.get("reclaimed", 0) == expected or counts.get("protected")
                        or sum(counts.values()) != expected or time.monotonic() - started > 180):
                    break
                time.sleep(0.5)
        def git(*args):
            return subprocess.check_output(["git", "-C", self.cfg.workspace_root, *args], timeout=30).splitlines()
        trees = sum(s.startswith(b"worktree ") for s in git("worktree", "list", "--porcelain")) - 1
        branches = len(git("for-each-ref", "--format=%(refname)", "refs/heads/sa/"))
        self.emit("worktrees", counts=counts, linked=trees, branches=branches,
                  tail_s=round(time.monotonic() - started, 3))
        if enabled:
            require(counts == {"reclaimed": expected} and trees == branches == 0,
                    "unreconciled temporary worktrees or branches")

    def audit(self):
        count = len(self.ids)
        totals = self.rows("""
            SELECT (SELECT count(*) FROM message_inbox) AS messages,
                   (SELECT count(*) FROM api_v1_requests) AS requests,
                   (SELECT count(*) FROM tasks) AS tasks,
                   (SELECT count(*) FROM assignments) AS assignments,
                   (SELECT count(*) FROM artifacts WHERE kind='execution-report') AS artifacts,
                   (SELECT count(*) FROM budget_entries) AS charges,
                   (SELECT count(*) FROM model_usage) AS usages,
                   (SELECT count(*) FROM outbound_deliveries
                    WHERE milestone IN ('ready_for_review','inspection_completed')) AS deliveries
            """)[0]
        require(totals.pop("messages") == count + self.questions and set(totals.values()) == {count}
                and len(set(self.ids)) == count and not self.app.ledger.discrepancies(),
                f"cumulative reconciliation failed at {count}: {totals}")

    def offline(self):
        self.add("api")
        _, _, results = burst(8, lambda i: self.http(i, key=uuid4().hex))
        require(Counter(r[0] for r in results) == {202: 2, 503: 6}, "offline queue guard")
        require(self.http(0, "/health/read")[0] == 200 and self.http(0, "/health/ready")[0] == 503,
                "offline health mismatch")
        self.add("worker")
        resume = time.perf_counter()
        self.add("coordinator")
        finished, stats = self.drain([v["receipt_id"] for s, v, *_ in results if s == 202], True)
        require(self.http(0, "/health/ready")[0] == 200, "readiness did not recover")
        self.emit("offline", recovery_s=round(finished - resume, 3), **summarize(results, 202), **stats)

    def measure(self, scenario, clients, iteration):
        topic = "web:" + uuid4().hex
        same = scenario == "same_topic"
        tasks = scenario == "submit"

        def request(i):
            if tasks:
                return self.http(i, key=uuid4().hex)
            if same:
                return "accepted", self.app.inbox.accept(dict(
                    source="manual", kind="issue", addressed=True, external_id=uuid4().hex,
                    actor="alice", repository=self.cfg.repository, thread_key=topic, text="How does reporting work?"))
            task = self.ids[-1] if scenario == "hot" else self.ids[-1 - i % len(self.ids)]
            return self.http(i, TASKS + "/" + task + ("/stream" if scenario == "sse" else ""))

        expected = "accepted" if same else 202 if tasks else 200
        self.metrics()
        start, end, results = burst(clients, request)
        fields = summarize(results, expected)
        require(503 not in fields["status"], "unexpected 503 while coordinator online")
        accepted = [data for status, data, *_ in results if status == expected]
        fields.update(success_per_s=round(len(accepted) / (end - start), 2),
                      burst_s=round(end - start, 4), successes=len(accepted))
        if tasks or same:
            finished, stats = self.drain([r["receipt_id"] for r in accepted], tasks)
            fields.update(drain_s=round(finished - end, 3),
                          delivered_per_s=round(len(accepted) / (finished - start), 3), **stats)
        else:
            require(all(r["status"] == "ready_for_review" for r in accepted), "incorrect read")
        processes = self.metrics()
        self.emit(scenario, clients=clients, iteration=iteration, processes=processes, **fields)
        require(not any(m[k] for m in processes.values() for k in COUNTERS[2:]), "database failure")

    def paced(self):
        """Schedule by wall time, independently of completion. Sample depth throughout the run."""
        self.cfg = replace(self.cfg, consumer_jobs=("monitor",))
        self.offline()
        self.add("api")
        for workers, rates in ((1, (1,)), (2, (1, 2)), (4, (1, 2))):
            while self.workers < workers:
                self.add("worker")
            self.measure("submit", workers, 0)
            for rate in rates:
                self.window(rate, 12)
        self.audit()
        self.emit("passed", tasks=len(self.ids), questions=self.questions)

    def steady(self, rate, seconds, processes):
        self.cfg = replace(self.cfg, consumer_jobs=("monitor",))
        self.offline()
        self.add("api")
        while self.workers < processes:
            self.add("worker")
        self.measure("submit", min(8, self.workers * self.cfg.workers), 0)
        self.window(rate, seconds, scenario="steady")
        self.audit()
        self.emit("passed", tasks=len(self.ids), questions=self.questions)

    def window(self, rate, seconds, *, scenario="paced"):
        self.metrics()
        start = time.perf_counter()

        def send(i):
            due = start + i / rate
            time.sleep(max(0, due - time.perf_counter()))
            sent = time.perf_counter()
            status, data = self.http(i, key=uuid4().hex)
            return status, data, (time.perf_counter() - sent) * 1000, (sent - due) * 1000

        counts = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(send, i) for i in range(int(rate * seconds))]
            for second in range(1, seconds + 1):
                time.sleep(max(0, start + second - time.perf_counter()))
                counts.append(self.rows("""
                    SELECT (SELECT count(*) FROM message_inbox WHERE status<>'completed') AS routing,
                           (SELECT count(*) FROM tasks WHERE status='queued') AS queued,
                           (SELECT count(*) FROM tasks WHERE status='running') AS running,
                           (SELECT count(*) FROM tasks WHERE status='ready_for_review') AS ready
                """)[0])
                if scenario == "steady" and (second % 60 == 0 or second == seconds):
                    self.emit("checkpoint", second=second, depth=counts[-1],
                              worktrees=self.worktree_counts() if self.worktree and
                              getattr(self.cfg, "worker_worktree_gc", False) else {},
                              status=dict(Counter(f.result()[0] for f in futures if f.done())))
            results = [f.result() for f in futures]
        summary = summarize(results, 202)
        require(503 not in summary["status"], "unexpected 503 while coordinator online")
        if scenario == "paced":
            require(all(r[0] == 202 for r in results), "paced request rejected")
        receipts = [r[1]["receipt_id"] for r in results if r[0] == 202]
        completed = counts[-1]["ready"] - len(self.ids)
        finished, stats = self.drain(receipts, True, sustained=scenario == "steady")
        overlap = self.rows("""
            WITH calls AS (
              SELECT b.started_at,b.finished_at FROM budget_entries b JOIN message_inbox m ON m.task_id=b.task_id
              WHERE m.receipt_id=ANY(?) AND b.kind='charge'
            )
            SELECT max((SELECT count(*) FROM calls c WHERE c.started_at<=e.started_at
                        AND c.finished_at>e.started_at)) AS peak FROM calls e
        """, receipts)[0]["peak"]
        require(self.rows("SELECT 1 FROM consumer_results WHERE consumer='monitor' AND object_key='latest' "
                          "AND updated_at::timestamptz > clock_timestamp()-interval '15 seconds'"),
                "journal monitor did not publish")
        processes = self.metrics()
        self.emit(scenario, rate=rate, seconds=seconds, slots=self.cfg.workers, dispatch_lag_ms=percentiles(r[3] for r in results),
                  completed_at_cutoff=completed, depth=counts, peak_reservations=overlap,
                  drain_s=round(finished - start - seconds, 3), processes=processes,
                  all_accepted=len(receipts) == len(results), **summary, **stats)
        require(not any(m[k] for m in processes.values() for k in COUNTERS[2:]), "database failure")

    def run(self, smoke):
        self.offline()

        def series(scenarios, levels):
            for n in levels:
                for name in scenarios:
                    self.measure(name, min(n, 2), 0)
                    for iteration in range(1, 2 if smoke else 4):
                        self.measure(name, n, iteration)

        levels = (2,) if smoke else (1, 8, 32)
        series(("submit", "same_topic", "hot", "spread", "sse"), levels)
        self.delay.value = 800
        series(("submit",), (2,) if smoke else (8,))
        self.delay.value = 100
        self.add("worker")
        series(("submit",), levels[1:] or levels)
        self.add("api")
        series(("submit", "hot", "spread"), levels[1:] or levels)
        self.add("worker")
        self.add("worker")
        series(("submit",), levels[1:] or levels)
        self.audit()
        self.emit("passed", tasks=len(self.ids), questions=self.questions)


@contextmanager
def postgres_env(env):
    # Avoid rewriting unrelated variables. Empty Git configuration entries can disappear on Windows.
    previous = {k: v for k, v in os.environ.items() if k.startswith("PG")}
    try:
        for key in previous:
            del os.environ[key]
        os.environ.update({k: v for k, v in env.items() if k.startswith("PG")})
        yield
    finally:
        for key in list(os.environ):
            if key.startswith("PG"):
                del os.environ[key]
        os.environ.update(previous)


@contextmanager
def result_file(path):
    """Stream measurements immediately, but commit success only after cleanup."""
    with path.open("x", encoding="utf-8") as output:
        final = None

        def emit(record):
            nonlocal final
            require(final is None, "record after completion")
            if record["scenario"] == "passed":
                final = record
            else:
                print(json.dumps(record), file=output, flush=True)

        yield emit
        require(final is not None, "missing completion")
        print(json.dumps(final), file=output, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new JSONL file")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--paced", action="store_true", help="fixed arrival rates with monitoring enabled")
    modes.add_argument("--smoke", action="store_true", help="small functional run only")
    modes.add_argument("--steady-seconds", type=int, help="one uninterrupted fixed-rate window (30..1800)")
    parser.add_argument("--worktree", action="store_true", help="create a real linked Git worktree per task")
    parser.add_argument("--history", type=Path, help="trusted local Python Git checkout for isolated mixed tasks")
    parser.add_argument("--projects", type=int, choices=(1, 3), default=3)
    parser.add_argument("--spikes", action="store_true", help="follow history window with burst and retry probes")
    parser.add_argument("--archive", action="store_true", help="verify deduplication, retention and restore")
    parser.add_argument("--rate", type=float, choices=(0.2, 0.25, 0.5, 1, 2), default=1)
    parser.add_argument("--worker-processes", type=int, choices=(1, 2, 4), default=2)
    parser.add_argument("--slots", type=int, choices=(1, 2, 4), default=1)
    args = parser.parse_args()
    if args.history:
        if not args.steady_seconds or args.worktree or args.steady_seconds * args.rate > 600:
            parser.error("--history requires --steady-seconds, up to 600 arrivals, and implies --worktree")
    elif args.spikes or args.archive or args.projects != 3:
        parser.error("project and spike overrides require --history")
    if args.steady_seconds is not None and not 30 <= args.steady_seconds <= 1800:
        parser.error("steady duration must be 30..1800 seconds")
    if args.steady_seconds and not float(args.steady_seconds * args.rate).is_integer():
        parser.error("select whole arrivals for the requested steady window")
    if not args.steady_seconds and (args.rate, args.worker_processes, args.slots) != (1, 2, 1):
        parser.error("rate, process and slot overrides require --steady-seconds")
    with result_file(args.output) as output, git_temporary_directory("sa-c-") as folder, ExitStack() as stack:
        root = Path(folder)
        pair = Pair(root)
        stack.callback(pair.close)
        pair.init()
        pair.clone(pair.a, pair.b)
        stack.enter_context(postgres_env(pair.env))
        if args.history:
            from tests.mixed_capacity import MixedLab
            lab = MixedLab(root, pair, stack, output, worktree=True, slots=args.slots)
            lab.exercise(args)
            return
        lab = Lab(root, pair, stack, output, worktree=args.worktree, slots=args.slots)
        if args.steady_seconds:
            lab.steady(args.rate, args.steady_seconds, args.worker_processes)
        elif args.paced:
            lab.paced()
        else:
            lab.run(args.smoke)


if __name__ == "__main__":
    main()
