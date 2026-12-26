"""Opt-in loopback capacity drill. Never takes a DSN, an endpoint or an existing state directory."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import multiprocessing
import os
from pathlib import Path
import platform
import secrets
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from super_agent.infrastructure.traffic import percentiles
from tests.pg_pair import Pair, wait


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

    def take(self):
        current = self.store.database_metrics()
        cpu = time.process_time()
        with self.lock:
            samples, self.samples = self.samples, defaultdict(list)
        result = {k: current[k] - self.last[k] for k in COUNTERS}
        result.update(cpu_s=round(cpu - self.cpu, 4), peak_mib=peak_mib(),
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

                class Synthetic(SimulatedExecutor):
                    def execute(self, task, workspace, **callbacks):
                        def complete(*, budget):
                            time.sleep(delay.value / 1000)
                            usage = {"prompt_tokens": 17, "completion_tokens": 4}
                            budget.settle(capture.attempt_id(), usage)
                            return {"usage": usage}

                        capture.invoke("executor", complete, budget=app.ledger.worker(task["id"], cfg))
                        return super().execute(task, workspace, **callbacks)

                app.workers.executor = Synthetic(cfg)
            app.start()
        channel.send(port)
        while True:
            if channel.poll(0.2):
                if channel.recv() == "stop":
                    return
                channel.send(meter.take())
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


def verify(rows, receipts, tasks):
    require(len(rows) == len(receipts) == len(set(receipts)) and
            {r["receipt_id"] for r in rows} == set(receipts), "missing or duplicate receipt or join")
    require(all(r["status"] == "completed" and r["event_id"] for r in rows), "routing failed")
    result = dict(route_ms=duration(rows, "created_at", "completed_at"))
    if tasks:
        ids = {r["task_id"] for r in rows}
        require(len(ids) == len(rows) and None not in ids, "missing or duplicate task")
        for r in rows:
            require(r["state"] == "ready_for_review" and r["assignment"] == "succeeded"
                    and r["artifact"] == r["owner"] and r["notification"] == "delivered",
                    "execution or delivery mismatch")
            require((r["charge"], r["disputed"], r["tokens"], r["nano_usd"], r["reconciliation"])
                    == ("settled", False, 21, 25000, "matched"), "ledger mismatch")
        result.update(queue_ms=duration(rows, "queued", "started_at"),
                      execution_ms=duration(rows, "started_at", "ended_at"),
                      completion_ms=duration(rows, "created_at", "ended_at"),
                      tokens=len(rows) * 21, nano_usd=len(rows) * 25000)
    else:
        ordered = sorted(rows, key=lambda r: r["sequence"])
        require([r["sequence"] for r in ordered] == list(range(1, len(rows) + 1))
                and len({r["ordering_key"] for r in rows}) == 1
                and all(r["task_id"] is None for r in rows)
                and [r["completed_at"] for r in ordered] == sorted(r["completed_at"] for r in rows),
                "same-topic order or question routing mismatch")
    return result


DETAIL = """
SELECT m.receipt_id,m.event_id,m.status,m.created_at,m.completed_at,m.task_id,m.sequence,m.ordering_key,
       t.status AS state,t.created_at AS queued,a.started_at,a.ended_at,a.status AS assignment,
       a.id AS owner,f.assignment_id AS artifact,d.status AS notification,b.status AS charge,
       b.disputed,b.tokens,b.nano_usd,u.reconciliation
FROM message_inbox m
LEFT JOIN tasks t ON t.id=m.task_id AND t.event_id=m.event_id
LEFT JOIN assignments a ON a.ticket_id=t.id
LEFT JOIN artifacts f ON f.ticket_id=t.id
LEFT JOIN outbound_deliveries d ON d.ticket_id=t.id AND d.milestone='ready_for_review'
LEFT JOIN budget_entries b ON b.task_id=t.id AND b.assignment_id=a.id AND b.kind='charge'
LEFT JOIN model_usage u ON u.attempt_id=b.attempt_id AND u.budget_ledger_id=b.ledger_id
WHERE m.receipt_id=ANY(?)
"""


class Lab:
    def __init__(self, root, pair, stack, output):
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
                     consumer_jobs=(), workers=1, step_delay=0.01, watchdog_semantic_enabled=False,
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
        service_accounts.configure(self.app.store, client, self.secret, [project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.body = dict(instruction="Add reporting tests", project_id=project)
        # Use a high-resolution monotonic clock for short pool samples on Windows.
        stack.enter_context(patch("super_agent.infrastructure.postgres_pool.monotonic", time.perf_counter))
        self.meter = Meter(self.app.store)
        self.emit("environment", os=platform.platform(), cores=os.cpu_count(), python=platform.python_version(),
                  postgres=pair.scalar(pair.a, "SHOW server_version"), pool=cfg.postgres_pool_max_size,
                  durability=pair.scalar(pair.a, "SHOW synchronous_commit"), per_client=cfg.http_max_per_client)

    def emit(self, scenario, **fields):
        print(json.dumps(dict(scenario=scenario, apis=len(self.ports), workers=self.workers,
                              delay_ms=self.delay.value, **fields)), file=self.output, flush=True)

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

    def http(self, i, path=TASKS, key=None):
        fields = {"Authorization": "Bearer " + self.secret}
        if key:
            fields.update({"Idempotency-Key": key, "Content-Type": "application/json"})
        with closing(HTTPConnection("127.0.0.1", self.ports[i % len(self.ports)], timeout=15)) as conn:
            conn.request("POST" if key else "GET", path, json.dumps(self.body) if key else None, fields)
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
                return response.status, data

    def rows(self, sql, *params):
        with self.app.store.tx(write=False) as db:
            return db.execute(sql, params).fetchall()

    def drain(self, receipts, tasks):
        peak = 0

        def check():
            nonlocal peak
            rows = self.rows(DETAIL, receipts)
            require(len(rows) == len(receipts), "receipt count or join mismatch")
            pending = 0
            for row in rows:
                require(row["status"] not in ("failed", "needs_review") and
                        row["state"] in (None, "queued", "running", "ready_for_review"),
                        f"unexpected state {row['status']} / {row['state']}")
                pending += row["status"] != "completed" or tasks and row["state"] != "ready_for_review"
            peak = max(peak, pending)
            if not pending and (not tasks or all(r["notification"] == "delivered" for r in rows)):
                return rows
            return None

        rows = wait(check, timeout=180)
        finished = time.perf_counter()
        stats = verify(rows, receipts, tasks)
        if tasks:
            self.ids.extend(r["task_id"] for r in rows)
        else:
            self.questions += len(rows)
        self.audit()
        return finished, dict(peak_unfinished_after_burst=peak, **stats)

    def audit(self):
        count = len(self.ids)
        totals = self.rows("""
            SELECT (SELECT count(*) FROM message_inbox) AS messages,
                   (SELECT count(*) FROM api_v1_requests) AS requests,
                   (SELECT count(*) FROM tasks) AS tasks,
                   (SELECT count(*) FROM assignments) AS assignments,
                   (SELECT count(*) FROM artifacts) AS artifacts,
                   (SELECT count(*) FROM budget_entries) AS charges,
                   (SELECT count(*) FROM model_usage) AS usages,
                   (SELECT count(*) FROM outbound_deliveries WHERE milestone='ready_for_review') AS deliveries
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

    def window(self, rate, seconds):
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
            futures = [pool.submit(send, i) for i in range(rate * seconds)]
            for second in range(1, seconds + 1):
                time.sleep(max(0, start + second - time.perf_counter()))
                counts.append(self.rows("""
                    SELECT (SELECT count(*) FROM message_inbox WHERE status<>'completed') AS routing,
                           (SELECT count(*) FROM tasks WHERE status='queued') AS queued,
                           (SELECT count(*) FROM tasks WHERE status='running') AS running,
                           (SELECT count(*) FROM tasks WHERE status='ready_for_review') AS ready
                """)[0])
            results = [f.result() for f in futures]
        require(all(r[0] == 202 for r in results), "paced request rejected")
        receipts = [r[1]["receipt_id"] for r in results]
        completed = counts[-1]["ready"] - len(self.ids)
        finished, stats = self.drain(receipts, True)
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
        self.emit("paced", rate=rate, seconds=seconds, dispatch_lag_ms=percentiles(r[3] for r in results),
                  completed_at_cutoff=completed, depth=counts, peak_reservations=overlap,
                  drain_s=round(finished - start - seconds, 3), processes=processes,
                  **summarize(results, 202), **stats)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new JSONL file")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--paced", action="store_true", help="fixed arrival rates with monitoring enabled")
    modes.add_argument("--smoke", action="store_true", help="small functional run only")
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as output, TemporaryDirectory() as folder, ExitStack() as stack:
        root = Path(folder)
        pair = Pair(root)
        stack.callback(pair.close)
        pair.init()
        pair.clone(pair.a, pair.b)
        stack.enter_context(postgres_env(pair.env))
        lab = Lab(root, pair, stack, output)
        if args.paced:
            lab.paced()
        else:
            lab.run(args.smoke)


if __name__ == "__main__":
    main()
