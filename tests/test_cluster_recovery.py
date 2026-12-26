"""Eight real processes, one isolated database. No network models or external deliveries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import multiprocessing
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import uuid4

from super_agent import journal_export, memory_admin
from super_agent.core import Application, Config, UserError
from super_agent.infrastructure import capture, consumer_leases, execution_lease, journal, service_accounts
from super_agent.infrastructure.postgres_budget import policy
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.runtime.executors import SimulatedExecutor
from tests import test_service_roles as roles


DSN = "SUPER_AGENT_TEST_CLUSTER_DSN"
TASKS = "/api/v1/tasks"


def until(check, stage, timeout=40):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.08)
    raise AssertionError("timeout at " + stage)


class Gates:
    """Only test hooks share these rendezvous files. Each service has its own state directory."""
    def __init__(self, directory):
        self.directory = directory

    def set(self, name, value=True):
        tmp = self.directory / uuid4().hex
        tmp.write_text(json.dumps(value), encoding="utf-8")
        tmp.replace(self.directory / name)

    def has(self, name):
        return (self.directory / name).exists()

    def read(self, name):
        return json.loads((self.directory / name).read_text(encoding="utf-8"))

    def wait(self, name):
        until(lambda: self.has(name) or self.has("stop"), name, 120)
        if self.has("stop"):
            raise RuntimeError("fixture stopping")
        return self.read(name)


class SyntheticGateway:
    """Emit a normal transport attempt, including split usage, with no provider I/O."""
    def __init__(self, gates):
        self.gates = gates

    def complete_text(self, system, user, *, max_tokens):
        with capture.send(self, {"input": [system, user], "max_tokens": max_tokens}) as response:
            if self.gates.has("delay-response"):
                self.gates.set("sent", [journal.current().trace, capture.attempt_id()])
                self.gates.wait("reply")
            decisions = []
            for event in json.loads(user)["events"]:
                title = event["text"].removeprefix("Always use ").rstrip(".")
                decisions.append(dict(memory_key=title.replace(" ", "_"), title=title, content=event["text"],
                                      source_event_seq=event["seq"], evidence_refs=[event["evidence_ref"]],
                                      scope="resident", kind="convention"))
            response.usage = {"prompt_tokens": 11, "completion_tokens": 3}
            response.data = json.dumps({"decisions": decisions})
            return response.data

    complete_text._records_transport = True


def control(app, gates, secondary):
    if secondary:
        def wait_for_owner():
            if not gates.has("standby-waiting"):
                gates.set("standby-waiting")
            return gates.has("stop")

        app.start(standby_stop=wait_for_owner)
        return
    dispatch = app.inbox._dispatch
    app.inbox.repository.lease_seconds = 5

    def pause_after_claim(row):
        if gates.has("interrupt-intake"):
            gates.set("intake-claimed", row["receipt_id"])
            gates.wait("stop")
        else:
            dispatch(row)

    app.inbox._dispatch = pause_after_claim
    sink = app.outbox.channel_map["local_sink"]
    deliver = sink.deliver

    def pause_before_ack(item):
        receipt = deliver(item)
        if item["milestone"] == "ready_for_review" and gates.has("lose-ack"):
            gates.set("accepted-by-sink", [item["ticket_id"], item["id"]])
            gates.wait("stop")
        return receipt

    sink.deliver = pause_before_ack
    app.start()


def worker(app, cfg, gates):
    pulse = app.workers._pulse
    disconnected = None

    def interrupt(session):
        if session.assignment == disconnected and gates.has("cut-pulse"):
            if not gates.has("pulse-cut"):
                gates.set("pulse-cut")
            return True  # The original executor is alive but cannot send its heartbeat.
        return pulse(session)

    class Controlled(SimulatedExecutor):
        def execute(self, task, workspace, **callbacks):
            nonlocal disconnected
            identity = task["id"]
            assignment = task["assignment_id"]
            budget = app.ledger.worker(identity, cfg)
            is_old = gates.has("hold-model") and not gates.has("original-reserved")
            successor = gates.has("original-reserved") and gates.read("original-reserved")[0] == identity
            if is_old:
                disconnected = assignment

            def complete(*, budget):
                attempt = capture.attempt_id()
                if is_old:
                    gates.set("original-reserved", [identity, assignment, attempt, task["worker_id"]])
                    gates.wait("restore-original")
                elif successor:
                    gates.set("replacement-reserved", [identity, assignment, attempt, task["worker_id"]])
                    gates.wait("finish-replacement")
                elif not gates.has("warm-started"):
                    gates.set("warm-started")
                    gates.wait("finish-warm")
                time.sleep(0.05)
                usage = {"prompt_tokens": 17, "completion_tokens": 4}
                # Exercise transport-level settlement and the gateway's duplicate acknowledgement.
                budget.settle(attempt, usage)
                return {"usage": usage}

            capture.invoke("executor", complete, budget=budget)
            if is_old:
                rejected = False
                try:
                    budget.reserve(10, 10)
                except execution_lease.ExecutionLost:
                    rejected = True
                late = '{"summary":"obsolete"}'
                heartbeat = app.engine.heartbeat(identity, assignment)
                result = app.engine.finish(identity, "ready_for_review", late, assignment_id=assignment)
                gates.set("old-rejoined", [rejected, not heartbeat, result is None])
                return {"status": "ready_for_review", "result": late}
            return super().execute(task, workspace, **callbacks)

    app.workers._pulse = interrupt
    app.workers.executor = Controlled(cfg)
    app.start()


def consumer(app, gates, secondary):
    memory = app.memory_scheduler.pool.worker
    jobs = app.consumers
    if secondary:
        discover, claim = memory.discover, jobs.claim
        renew, finish = memory._renew, memory._finish

        def renew_unless_disconnected(batch):
            if gates.has("sent") and gates.read("sent")[0] == batch:
                gates.set("renewal-lost")
                raise consumer_leases.LeaseLost()
            return renew(batch)

        def observe_publication(batch, *args):
            try:
                return finish(batch, *args)
            except UserError as exc:
                if gates.has("sent") and batch == gates.read("sent")[0]:
                    gates.set("late-fenced", str(exc) == "journal memory lease lost")
                raise

        def enabled(job):
            if gates.has("arm-crash"):
                if not gates.has("standby-" + job):
                    gates.set("standby-" + job)
                return gates.has("after-crash")
            return gates.has("resume-peer")

        memory.discover = lambda limit: discover(limit) if enabled("memory") else []
        memory._renew = renew_unless_disconnected
        memory._finish = observe_publication
        jobs.claim = lambda job: claim(job) if job != "export" or enabled(job) else None
    else:
        prepare, execute = memory._prepare, jobs.execute

        def interrupt(job, key, action):
            if not gates.has("arm-stall"):
                return action()
            if gates.has("arm-crash"):
                name = "crash-" + job
            elif not gates.has("stalled-" + job):
                name = "stalled-" + job
            else:
                return action()
            gates.set(name, key)
            gates.wait("stop" if name.startswith("crash") else "resume-old-consumer")
            try:
                result = action()
            except UserError as exc:
                gates.set("rejected-" + job, isinstance(exc, consumer_leases.LeaseLost)
                          or job == "memory" and str(exc) == "journal memory lease lost")
                raise
            gates.set("rejected-" + job, False)
            return result

        def before_send(batch):
            with app.store.tx(write=False) as db:
                manual = db.execute("SELECT 1 FROM memory_log_items i JOIN memory_log_sources s ON s.root_id=i.root_id "
                                    "JOIN interaction_events e ON e.interaction_id=s.interaction_id "
                                    "WHERE i.batch_id=? AND e.owner_id='alice'", (batch,)).fetchone()
            if manual:
                return interrupt("memory", batch, lambda: prepare(batch))
            return prepare(batch)

        def publish(job, lease):
            if job == "export":
                return interrupt(job, lease.generation, lambda: execute(job, lease))
            return execute(job, lease)

        memory._prepare = before_send
        jobs.execute = publish
    app.start()


def node(root, name, cfg):
    gates = Gates(root)
    role, tag = name.split("-")
    secondary = tag == "b"
    cfg = replace(cfg, runtime_role=role, consumer_jobs=cfg.consumer_jobs if role == "consumer" else (),
                  step_delay=0.45 if role == "coordinator" else 0.02)
    gateway = SyntheticGateway(gates) if role == "consumer" else None
    with closing(Application(root / name, cfg, os.environ[DSN], model_gateway=gateway)) as app:
        if role == "worker":
            worker(app, cfg, gates)
        elif role == "consumer":
            consumer(app, gates, secondary)
        else:
            control(app, gates, secondary)
        gates.set("started-" + name)
        while not gates.has("stop"):
            app.check_running()
            if role == "coordinator" and app.traffic.recent("inbox_lease_failures") and not gates.has("lease-alert"):
                gates.set("lease-alert")
            if name == "coordinator-a" and gates.has("job-thread") and not gates.has("job"):
                job = app.jobs.start_job(gates.read("job-thread"), simulated_steps=20, notify_thread=False)
                gates.set("job", job["id"])
            time.sleep(0.06)


@unittest.skipUnless(os.getenv(DSN), "requires a new isolated PostgreSQL *_test database")
class ClusterRecovery(unittest.TestCase):
    # Same authenticated FastAPI client and child process launcher as the 4A contract.
    spawn = roles.PostgresRoles.spawn
    request = roles.PostgresRoles.request

    def setUp(self):
        import psycopg
        self.dsn = os.environ[DSN]
        with psycopg.connect(self.dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM pg_tables WHERE schemaname='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing a non-test or non-empty database")
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.gates = Gates(self.root)
        client = "app" + uuid4().hex
        self.credential = secrets.token_urlsafe(32)
        ledger = str(uuid4())
        settings = dict(repository="test/" + client, allowed_actors=["alice", "v1:" + client],
                        workers=1, heartbeat_timeout=4, watchdog_interval=0.5, watchdog_semantic_enabled=False,
                        max_attempts=3, recovery_retry_base_seconds=0.1, monitor_interval_seconds=1,
                        job_lease_seconds=3, consumer_lease_seconds=4, consumer_batch_size=1,
                        memory_background_interval_seconds=0.5, memory_background_enabled=True,
                        memory_background_owner_id="journal", memory_background_mode="active",
                        memory_auto_publish_enabled=True, memory_auto_publish_scopes=["resident"],
                        context_management_enabled=False, dashboard_actor="alice", timeline_export_access=True,
                        journal_export_enabled=True, postgres_budget_ledger_id=ledger,
                        executor_input_usd_per_million=1, executor_output_usd_per_million=2,
                        managed_workspace_root=str(self.root / "projects"))
        self.cfg = Config(**settings)
        self.path = self.root / "settings.json"
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        with closing(PostgresStore(self.dsn, config=self.cfg)) as store, store.tx() as db:
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                       (ledger, policy(self.cfg, self.cfg.executor_task_tokens)))
        # Seed and inspect using a separate connection. Never start services in the test driver.
        self.app = Application(self.root / "seed", replace(self.cfg, runtime_role="coordinator"), self.dsn)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        project = self.app.projects.create_managed_project(
            repository=self.cfg.repository, owner="alice", source="manual", display_name="fixture")["id"]
        service_accounts.configure(self.store, client, self.credential, [project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.body = {"instruction": "Add reporting tests", "project_id": project}
        self.nodes = {}
        self.addCleanup(self.shutdown)

    def rows(self, sql, params=()):
        with self.store.tx(write=False) as db:
            return [dict(r) for r in db.execute(sql, params).fetchall()]

    def start(self, name):
        process = multiprocessing.get_context("spawn").Process(target=node, args=(self.root, name, self.cfg))
        process.start()
        self.nodes[name] = process

    def shutdown(self):
        self.gates.set("stop")
        for process in self.nodes.values():
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join(10)
            process.close()

    def await_gate(self, name):
        def check():
            self.assert_live()
            return self.gates.has(name)
        until(check, name)
        return self.gates.read(name)

    def assert_live(self):
        for name, process in self.nodes.items():
            self.assertTrue(process.is_alive(), f"{name} exited unexpectedly ({process.exitcode})")

    def kill(self, name):
        process = self.nodes.pop(name)
        process.kill()
        process.join(10)
        self.assertFalse(process.is_alive())
        process.close()

    def event(self, text=None):
        key = uuid4().hex
        scope = journal.Scope(self.store, key, "manual", self.cfg.repository, "alice")
        payload = dict(repository=self.cfg.repository, actor="alice", source="manual", addressed=True,
                       text=text, kind="issue", external_id=key)
        with self.store.tx() as db:
            return scope.event(db, "router.input" if text else "tool.started", key, payload)[0]

    def stream(self, port, task, cursor=None):
        with closing(HTTPConnection("127.0.0.1", port, timeout=12)) as conn:
            headers = {"Authorization": "Bearer " + self.credential}
            if cursor:
                headers["Last-Event-ID"] = cursor
            conn.request("GET", TASKS + "/" + task + "/stream", headers=headers)
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                for _ in range(100):
                    event = response.readline().decode().strip()
                    self.assertTrue(event.startswith("event: "), event)
                    data = json.loads(response.readline()[6:])
                    self.assertEqual(response.readline().decode().strip(), "id: " + str(data["cursor"]))
                    self.assertEqual(response.readline().strip(), b"")
                    self.assertEqual(data["task_id"], task)
                    if cursor is not None:
                        self.assertGreater(int(data["cursor"]), int(cursor))
                        cursor = data["cursor"]
                    if event != "event: worker.progress":
                        return event, data
                    self.assertEqual(set(data), {"task_id", "cursor"})
                self.fail("missing status after progress")

    def receipt_task(self, port, receipt):
        return until(lambda: self.request(port, receipt["location"]).get("task_id"), "receipt completion")

    def delivered(self, task):
        return self.rows("SELECT id,attempts FROM outbound_deliveries WHERE ticket_id=? "
                         "AND milestone='ready_for_review' AND status='delivered'", (task,))

    def warmup(self, api, port, peer):
        first = self.request(port, TASKS, key="warm", status=202)
        task = self.receipt_task(peer, first)
        self.await_gate("warm-started")
        event, snapshot = self.stream(port, task)
        self.assertEqual((event, snapshot["status"]), ("event: snapshot", "running"))
        roles.stop(api)
        self.assertEqual(self.request(peer, TASKS, key="warm")["receipt_id"], first["receipt_id"])
        restarted, port = self.spawn("api", "api-a")
        self.gates.set("finish-warm")
        until(lambda: self.delivered(task), "warmup delivery")
        self.assertEqual(self.request(port, first["location"])["task_id"], task)
        event, resumed = self.stream(port, task, str(snapshot["cursor"]))
        self.assertEqual((event, resumed["status"]), ("event: task.status", "ready_for_review"))
        self.assertGreater(int(resumed["cursor"]), int(snapshot["cursor"]))
        print("PASS API restart, peer receipt, idempotent retry and SSE cursor", flush=True)
        return restarted, port, task

    def takeover(self, port, peer, warm):
        gates = self.gates
        generation = self.rows("SELECT generation FROM runtime_coordinator")[0]["generation"]
        gates.set("lose-ack")
        ack = self.request(port, TASKS, key="missing-ack", status=202)
        unconfirmed = self.receipt_task(peer, ack)
        ticket, notification = self.await_gate("accepted-by-sink")
        self.assertEqual(ticket, unconfirmed)
        delivery = "SELECT status FROM outbound_deliveries WHERE id=?"
        self.assertEqual(self.rows(delivery, (notification,)), [{"status": "sending"}])
        gates.set("interrupt-intake")
        with ThreadPoolExecutor(max_workers=4) as pool:
            accepted = list(pool.map(lambda p: self.request(p, TASKS, key="interrupted", status=202),
                                     (port, peer, peer, port)))
        self.assertEqual(len({r["receipt_id"] for r in accepted}), 1)
        receipt = accepted[0]
        self.assertEqual(self.await_gate("intake-claimed"), receipt["receipt_id"])
        self.assertEqual(self.request(peer, receipt["location"])["status"], "processing")
        self.request(peer, TASKS, key="interrupted", status=409, body=dict(self.body, instruction="changed"))
        gates.set("job-thread", self.rows("SELECT thread_id FROM tickets WHERE id=?", (warm,))[0]["thread_id"])
        job_id = self.await_gate("job")
        job = lambda: self.store.get_background_job(job_id)
        until(lambda: job()["completed_steps"] >= 1, "live job")
        self.assertFalse(gates.has("started-coordinator-b"))
        self.assertEqual(self.app.jobs.recover_interrupted(), 0)
        self.assertEqual((job()["status"], job()["generation"]), ("running", 1))
        gates.set("hold-model")
        self.kill("coordinator-a")
        self.await_gate("started-coordinator-b")
        self.assertEqual(self.rows("SELECT generation FROM runtime_coordinator")[0]["generation"], generation + 1)
        self.assertEqual(self.rows(delivery, (notification,)), [{"status": "dead_letter"}])
        task = self.receipt_task(port, receipt)
        self.assertEqual(self.request(peer, TASKS, key="interrupted")["receipt_id"], receipt["receipt_id"])
        retry, = self.rows("SELECT generation,attempts,status FROM message_inbox WHERE receipt_id=?",
                           (receipt["receipt_id"],))
        self.assertEqual((retry["generation"], retry["attempts"], retry["status"]), (2, 2, "completed"))
        identity, old, attempt, first = self.await_gate("original-reserved")
        self.assertEqual(identity, task)
        self.assertEqual(self.app.ledger.lookup(attempt)["status"], "pending")
        print("PASS coordinator promotion, receipt reclaimed and original reservation held", flush=True)
        # Keep the first Worker healthy during a complete second request on its peer.
        concurrent = self.request(peer, TASKS, key="concurrent", status=202)
        other = self.receipt_task(port, concurrent)
        until(lambda: self.delivered(other), "parallel delivery")
        self.assertEqual(self.store.task(task)["task"]["current_assignment_id"], old)
        self.assertNotEqual(self.store.assignments(other)[0]["worker_id"], first)
        gates.set("cut-pulse")
        self.await_gate("pulse-cut")
        identity, new, replacement, second = self.await_gate("replacement-reserved")
        self.assertEqual(identity, task)
        self.assertNotEqual(first, second)
        self.assertNotEqual(old, new)
        self.assertNotEqual(attempt, replacement)
        gates.set("restore-original")
        self.assertEqual(self.await_gate("old-rejoined"), [True, True, True])
        self.assertFalse(self.delivered(task))
        self.assertEqual(self.app.ledger.lookup(attempt)["status"], "settled")
        self.assertEqual(self.app.ledger.lookup(replacement)["status"], "pending")
        self.assertEqual(self.store.task(task)["task"]["current_assignment_id"], new)
        gates.set("finish-replacement")
        until(lambda: self.delivered(task), "replacement delivery")
        self.assertCountEqual([(a["id"], a["status"]) for a in self.store.assignments(task)],
                              [(old, "interrupted"), (new, "succeeded")])
        until(lambda: job()["status"] == "completed", "resumed job")
        self.assertEqual(job()["generation"], 2)
        self.assertEqual(job()["output_lines"], [f"[job step {i}/20] background check completed" for i in range(1, 21)])
        print("PASS job steps 20/20, heartbeat loss, replacement and stale execution fences", flush=True)
        return unconfirmed, task, other

    def consumers(self, seed):
        gates = self.gates
        _, key = journal_export.destination(self.cfg)

        def offset():
            return self.rows("SELECT * FROM consumer_offsets WHERE " + consumer_leases.KEY, key)[0]

        def page(after=0):
            return journal_export.page(self.store, self.cfg, after=after)

        def approved():
            return self.store.list_memory_entries(repository=self.cfg.repository, status="approved")

        self.assertEqual([r["interaction_id"] for r in page()["items"]], [seed])
        gates.set("arm-stall")
        a = self.event("Always use type hints.")
        stalled = self.await_gate("stalled-memory")
        previous = self.await_gate("stalled-export")
        gates.set("resume-peer")
        until(lambda: len(approved()) == 1 and offset()["cursor"] == 2, "consumer peer takeover")
        self.assertGreater(offset()["lease_generation"], previous)
        gates.set("resume-old-consumer")
        self.assertTrue(self.await_gate("rejected-export"))
        self.assertTrue(self.await_gate("rejected-memory"))
        self.assertEqual([i["interaction_id"] for i in page(1)["items"]], [a])
        gates.set("arm-crash")
        for job in ("memory", "export"):
            self.await_gate("standby-" + job)
        b = self.event("Always use docstrings.")
        abandoned = self.await_gate("crash-memory")
        generation = self.await_gate("crash-export")
        self.assertEqual(offset()["cursor"], 2)
        self.kill("consumer-a")
        gates.set("after-crash")
        until(lambda: len(approved()) == 2 and offset()["cursor"] == 3, "consumer crash recovery")
        self.assertGreater(offset()["lease_generation"], generation)
        self.assertEqual([i["interaction_id"] for i in page(2)["items"]], [b])
        self.assertEqual([i["interaction_id"] for i in page()["items"]], [seed, a, b])
        self.assertCountEqual([i["content"] for i in approved()], ["Always use type hints.", "Always use docstrings."])
        for batch in (stalled, abandoned):
            self.assertEqual(self.rows("SELECT state FROM memory_log_batches WHERE batch_id=?", (batch,)),
                             [{"state": "retried"}])
        results = self.rows("SELECT root_id,attempts,reason FROM memory_log_items "
                            "WHERE root_id IN (?,?) AND mode='publish' AND outcome='done'", (a, b))
        self.assertCountEqual([(r["root_id"], r["attempts"], r["reason"]) for r in results],
                              [(a, 2, "published"), (b, 2, "published")])
        print("PASS consumer stall and crash, 2 approved roots, export positions 1..3", flush=True)

        # Lose the renewal *after* sending. The provider may already have billed
        # the request. A late answer can settle usage but cannot publish memory.
        gates.set("delay-response")
        late = self.event("Always use spaces.")
        batch, attempt = self.await_gate("sent")
        self.await_gate("renewal-lost")
        until(lambda: self.rows("SELECT 1 FROM memory_log_batches WHERE batch_id=? "
                                "AND state='review' AND reason='send_unknown'", (batch,)), "review after send")
        self.assertEqual(self.app.ledger.lookup(attempt)["status"], "pending")
        self.assertEqual([i["interaction_id"] for i in page(3)["items"]], [late])
        with self.assertRaisesRegex(UserError, "physical send recorded"):
            memory_admin.resolve(self.store, self.cfg.repository, batch, "confirmed-not-sent")
        gates.set("reply")
        self.assertTrue(self.await_gate("late-fenced"))
        self.assertEqual(self.app.ledger.lookup(attempt)["status"], "settled")
        self.assertEqual(len(approved()), 2)
        self.assertEqual(self.rows("SELECT attempts,outcome,entry_id FROM memory_log_items WHERE root_id=?", (late,)),
                         [{"attempts": 1, "outcome": "review", "entry_id": None}])
        memory_admin.resolve(self.store, self.cfg.repository, batch, "close")
        self.assertEqual(offset()["cursor"], 4)
        print("PASS lost renewal after send, no replay or publication, usage settled, export position 4", flush=True)

    def reconcile(self, port, tasks):
        unconfirmed, notification = self.gates.read("accepted-by-sink")
        for table in ("message_inbox", "api_v1_requests", "events", "tasks", "artifacts"):
            self.assertEqual(self.rows("SELECT count(*) AS n FROM " + table)[0]["n"], len(tasks), table)
        records = []
        for path in self.root.glob("coordinator-*/notifications.jsonl"):
            records.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
        for task in tasks:
            self.assertEqual(self.request(port, TASKS + "/" + task)["status"], "ready_for_review")
            current = self.store.task(task)["task"]
            self.assertNotIn("obsolete", current["result"])
            self.assertIsNone(current["current_assignment_id"])
            winner, = [a["id"] for a in self.store.assignments(task) if a["status"] == "succeeded"]
            self.assertIn(winner, current["workspace"])
            self.assertEqual(self.rows("SELECT assignment_id FROM artifacts WHERE ticket_id=?", (task,)),
                             [{"assignment_id": winner}])
            delivery, = self.rows("SELECT id,status,attempts FROM outbound_deliveries WHERE ticket_id=? "
                                  "AND milestone='ready_for_review'", (task,))
            if task == unconfirmed:
                self.assertEqual((delivery["id"], delivery["status"]), (notification, "dead_letter"))
            else:
                self.assertEqual((delivery["status"], delivery["attempts"]), ("delivered", 1))
            self.assertEqual([r["delivery_id"] for r in records
                              if r["ticket_id"] == task and r["milestone"] == "ready_for_review"], [delivery["id"]])
        charges = self.rows("SELECT * FROM budget_entries WHERE kind='charge'")
        self.assertEqual(len(charges), 5)
        self.assertCountEqual([c["assignment_id"] for c in charges], [a["id"] for a in self.store.assignments()])
        self.assertEqual(sum(c["nano_usd"] for c in charges), 125000)
        self.assertEqual(sum(c["tokens"] for c in charges), 105)
        self.assertEqual(self.rows("SELECT tokens FROM budget_entries WHERE kind='activity' AND role='memory'"),
                         [{"tokens": 14}] * 3)
        self.assertFalse(self.rows("SELECT 1 FROM budget_entries WHERE status<>'settled' OR disputed"))
        self.assertEqual(self.rows("SELECT count(*) AS n FROM model_usage WHERE reconciliation='matched'")[0]["n"], 8)
        self.assertFalse(self.app.ledger.discrepancies())
        print("PASS 4 unique deliveries including 1 lost acknowledgement, 5 execution attempts (105 tokens), "
              "3 memory calls (42 tokens), "
              "no disputed or unmatched usage", flush=True)

    def test_joint_recovery(self):
        seed = self.event()
        self.start("coordinator-a")
        self.await_gate("started-coordinator-a")
        for name in ("coordinator-b", "worker-a", "worker-b", "consumer-a", "consumer-b"):
            self.start(name)
        api, port = self.spawn("api", "api-a")
        second, peer = self.spawn("api", "api-b")
        self.await_gate("standby-waiting")
        for name in ("worker-a", "worker-b", "consumer-a", "consumer-b"):
            self.await_gate("started-" + name)
        until(lambda: self.request(peer, "/health/ready", auth=False, status=None)["coordinator"], "ready")
        self.assertEqual(len({p.pid for p in [api, second, *self.nodes.values()]}), 8)
        until(lambda: journal_export.page(self.store, self.cfg)["next"] == 1, "seed export")
        restarted, port, warm = self.warmup(api, port, peer)
        unconfirmed, interrupted, other = self.takeover(port, peer, warm)
        self.consumers(seed)
        self.reconcile(peer, [warm, unconfirmed, interrupted, other])
        self.assert_live()
        self.assertFalse(self.gates.has("lease-alert"))
        self.assertIsNone(restarted.poll())
        self.assertIsNone(second.poll())
