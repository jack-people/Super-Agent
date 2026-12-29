"""Run the live contract only in a new, dedicated PostgreSQL *_test database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from super_agent import model_management as models
from super_agent.adapters.codex_cli import CodexClient
from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure import capture, journal
from super_agent.infrastructure.postgres_budget import policy
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.runtime.model_worker import ModelWorkerError, OpenAICompatibleChatClient
from super_agent.runtime.worker_budget import BudgetExceeded, budget_ledger


def usage(inputs=17, outputs=4):
    return {"prompt_tokens": inputs, "completion_tokens": outputs}


def response():
    return BytesIO(json.dumps({"choices": [{"message": {"content": "done"}}], "usage": usage()}).encode())


class BudgetSettings(unittest.TestCase):
    def test_ledger_requires_explicit_postgres_and_valid_limits(self):
        for values in [dict(postgres_budget_ledger_id="test"), dict(memory_shadow_daily_calls=False),
                       dict(memory_shadow_daily_tokens=0)]:
            with self.assertRaises(UserError):
                Config(**values)
        config = Config(postgres_budget_ledger_id=str(uuid4()))
        with self.assertRaises(UserError):
            budget_ledger(Mock(backend="sqlite"), config, Path("."))


class PostgresBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_BUDGET_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires a new dedicated PostgreSQL budget *_test database")
        import psycopg
        with psycopg.connect(cls.dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing non-test or non-empty database")
        cls.store = PostgresStore(cls.dsn)
        cls.addClassCleanup(cls.store.close)
        cls.peer = PostgresStore(cls.dsn)
        cls.addClassCleanup(cls.peer.close)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.tag = uuid4().hex
        self.key = str(uuid4())
        self.cfg = Config(postgres_budget_ledger_id=self.key, executor_input_usd_per_million=1,
                          executor_output_usd_per_million=2, evaluator_endpoint="https://example.invalid/v1",
                          evaluator_model="demo")
        self.scope = journal.Scope(self.store, self.tag, "manual", task=self.tag)

    def activate_fixture(self, **options):
        self.cfg = replace(self.cfg, postgres_budget_ledger_id=self.key, **options)
        with self.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET state='frozen' WHERE state='active'")
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,clock_timestamp())",
                       (self.key, policy(self.cfg, self.cfg.executor_task_tokens)))
        self.ledger = self.store.budget_ledger = budget_ledger(self.store, self.cfg, self.directory)
        self.other = self.peer.budget_ledger = budget_ledger(self.peer, self.cfg, self.directory)
        self.worker = self.ledger.worker(self.tag, self.cfg, provider="deepseek")

    def rows(self, sql="SELECT * FROM budget_entries WHERE ledger_id=?"):
        with self.peer.tx(write=False) as db:
            return db.execute(sql, (self.key,)).fetchall()

    def test_identity_probe_rollback_reference_and_no_fallback(self):
        self.activate_fixture()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows("SELECT * FROM budget_audit WHERE ledger_id=?"), [])
        self.assertEqual(self.rows("SELECT * FROM budget_quota_locks WHERE ledger_id=?"), [])
        ref = "old-path"
        for invalid in (ref, "pg-budget:v1:other", ""):
            with self.assertRaises(UserError):
                self.ledger.verify(invalid)
        with self.store.tx() as db:
            db.execute("INSERT INTO budget_reference_map VALUES(?,?,now())", (sha256(ref.encode()).hexdigest(), self.key))
        self.ledger.verify(ref)
        for cfg in (Config(), replace(self.cfg, executor_task_tokens=501),
                    replace(self.cfg, postgres_budget_ledger_id=str(uuid4()))):
            with self.assertRaises(UserError):
                budget_ledger(self.store, cfg, self.directory)
        self.ledger.set_limit(500)
        with self.assertRaises(BudgetExceeded):
            self.worker.reserve(1, 1)
        self.other.verify(self.ledger.reference)
        with self.store.tx() as db:
            db.execute("UPDATE budget_ledgers SET state='frozen' WHERE ledger_id=?", (self.key,))
        with self.assertRaises(UserError):
            self.ledger.usage([self.tag])
        self.assertFalse((self.directory / "worker-budget.sqlite").exists())

    def test_first_day_task_and_daily_money_races(self):
        for key, value in (("executor_task_tokens", 457), ("executor_task_usd", .000556),
                           ("executor_daily_usd", .000556)):
            with self.subTest(key=key):
                self.cfg = replace(self.cfg, executor_task_tokens=0, executor_task_usd=0, executor_daily_usd=0)
                self.key = str(uuid4())
                self.activate_fixture(**{key: value})
                barrier = Barrier(8)

                def race(i):
                    task = str(i) if key == "executor_daily_usd" else self.tag
                    worker = (self.ledger if i % 2 else self.other).worker(task, self.cfg)
                    barrier.wait(timeout=8)
                    try:
                        worker.reserve(100, 100)
                        return "accepted"
                    except BudgetExceeded as error:
                        return str(error)

                with ThreadPoolExecutor(8) as pool:
                    results = list(pool.map(race, range(8)))
                self.assertEqual(results.count("accepted"), 1, results)
                self.assertEqual(results.count(key.removeprefix("executor_")), 7, results)
                self.assertEqual(len(self.rows()), 1)

    def test_role_default_limit_does_not_change_shared_policy(self):
        self.activate_fixture(executor_task_tokens=0)
        worker = self.worker.with_token_default(500)
        self.assertEqual(worker.config.executor_task_tokens, 0)
        worker.reserve(100, 100, call_id="first")
        with self.assertRaisesRegex(BudgetExceeded, "task_tokens"):
            worker.reserve(100, 100, call_id="second")

    def test_reservation_replay_settlement_conflict_and_actual_overage(self):
        self.activate_fixture(executor_task_tokens=500)
        args = dict(attempt_id=self.tag, call_id="operation")
        key = self.worker.reserve(100, 100, **args)
        self.assertEqual(key, self.worker.reserve(100, 100, **args))
        with self.assertRaisesRegex(BudgetExceeded, "already_reserved"):
            self.worker.reserve(100, 100, call_id="operation")
        with self.assertRaises(BudgetExceeded):
            self.worker.reserve(10, 20, **args)
        with self.assertRaises(BudgetExceeded):
            self.other.worker("other", self.cfg).settle(key, usage())
        with ThreadPoolExecutor(4) as pool:
            settled = list(pool.map(lambda _: self.worker.settle(key, usage(520, 6)), range(4)))
        self.assertTrue(all(row == settled[0] for row in settled))
        row, = self.rows()
        self.assertEqual((row["reserved_tokens"], row["reserved_nano_usd"]), (456, 556000))
        self.assertEqual((row["tokens"], row["nano_usd"]), (526, 532000))
        with self.assertRaisesRegex(BudgetExceeded, "task_tokens"):
            self.worker.reserve(0, 1)
        with self.assertRaisesRegex(BudgetExceeded, "conflict"):
            self.worker.settle(key, usage())
        self.assertTrue(self.other.lookup(key)["disputed"])
        self.ledger.resolve(key, operator="ops", evidence="ticket-42", usage=usage(520, 6))
        self.assertFalse(self.other.lookup(key)["disputed"])
        self.assertEqual(len(self.rows("SELECT * FROM budget_audit WHERE ledger_id=?")), 2)

    def test_unknown_recovery_and_manual_evidence(self):
        self.activate_fixture()
        key = self.worker.reserve(100, 100, call_id="retry")
        self.worker.settle(key, {})
        self.assertEqual(self.worker.snapshot()["task_tokens"], 456)
        with self.assertRaisesRegex(BudgetExceeded, "reconciliation_required"):
            self.worker.reserve(1, 1)
        with self.assertRaises(UserError):
            self.other.resolve(key, operator="", evidence="", not_sent=True)
        self.other.resolve(key, operator="ops", evidence="case.1", not_sent=True)
        self.assertEqual(self.worker.snapshot()["task_tokens"], 0)
        previous = key
        key = self.worker.reserve(100, 100, call_id="retry")
        self.assertNotEqual(previous, key)
        self.other.reconcile(grace=0)
        self.assertEqual(self.ledger.lookup(key)["status"], "unknown")
        self.assertIsNone(self.ledger.usage([self.tag])[self.tag]["total_tokens"])
        self.other.resolve(key, operator="ops", evidence="case.2", usage=usage())
        self.assertEqual(self.ledger.usage([self.tag])[self.tag]["execution_tokens"], 21)

    def test_billing_day_rounding_provider_and_rollback(self):
        self.activate_fixture(executor_input_usd_per_million=.00001)
        with self.assertRaises(RuntimeError), self.store.tx() as db:
            self.worker.reserve_in(db, 4, 2, self.tag, "call")
            raise RuntimeError("fail")
        self.assertEqual(self.rows(), [])
        key = self.worker.reserve(1, 0)
        with self.store.tx() as db:
            db.execute("UPDATE budget_entries SET billing_day=billing_day-1 WHERE ledger_id=?", (self.key,))
        yesterday = self.ledger.lookup(key)["billing_day"]
        self.worker.settle(key, usage(1, 0))
        row = self.ledger.lookup(key)
        self.assertEqual((row["billing_day"], row["nano_usd"]), (yesterday, 1))
        self.assertEqual(self.worker.snapshot()["daily_estimated_usd"], 0)
        for provider in ("custom-demo", "codex"):
            worker = self.ledger.worker(self.tag, self.cfg, provider=provider)
            key = worker.reserve(10, 20)
            self.assertEqual(worker.settle(key, usage())["nano_usd"], 0)
        self.assertEqual(self.worker.snapshot()["task_tokens"], 43)

    def test_send_committed_before_io_and_settlement_survives_log_failure(self):
        self.activate_fixture()
        client = OpenAICompatibleChatClient(endpoint=self.cfg.evaluator_endpoint, api_key="", model="demo")

        def send(req, **kwargs):
            self.assertEqual(self.store.database_metrics()["active"], 0)
            row, = self.rows("SELECT b.*,a.status AS transport FROM budget_entries b JOIN model_call_attempts a "
                             "USING(attempt_id,call_id) WHERE ledger_id=?")
            self.assertEqual((row["transport"], row["status"]), ("started", "pending"))
            self.assertEqual(row["reserved_tokens"], len(req.data) + 256 + client.max_tokens)
            return response()

        with journal.bind(self.scope), patch("urllib.request.urlopen", side_effect=send), patch.object(journal,"after"):
            client.complete([], budget=self.worker)
        row, = self.rows("SELECT b.*,u.reconciliation FROM budget_entries b JOIN model_usage u USING(attempt_id) "
                         "WHERE ledger_id=?")
        self.assertEqual((row["status"], row["tokens"], row["reconciliation"]), ("settled", 21, "matched"))

    def test_no_transport_retry_on_timeout_and_no_send_on_budget_failure(self):
        self.activate_fixture()
        client = OpenAICompatibleChatClient(endpoint=self.cfg.evaluator_endpoint, api_key="", model="demo")
        with patch("urllib.request.urlopen", side_effect=TimeoutError()) as send:
            with self.assertRaises(ModelWorkerError):
                client.complete([], budget=self.worker)
            with self.assertRaises(BudgetExceeded):
                client.complete([], budget=self.worker)
            send.assert_called_once()
        self.assertEqual(self.ledger.metrics()["unknown"], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_lost_settlement_ack_checks_original_attempt_instead_of_resending(self):
        import psycopg
        self.activate_fixture()
        client = OpenAICompatibleChatClient(endpoint=self.cfg.evaluator_endpoint, api_key="", model="demo")
        settle = self.ledger._settle
        transaction = psycopg.Connection.transaction

        @contextmanager
        def lose_reply(conn):
            with transaction(conn) as tx:
                yield tx
            conn.close()
            raise psycopg.OperationalError("lost acknowledgement")

        def uncertain(*args, **kwargs):
            with patch.object(psycopg.Connection, "transaction", lose_reply):
                return settle(*args, **kwargs)

        with patch.object(self.ledger, "_settle", side_effect=uncertain), \
                patch("urllib.request.urlopen", return_value=response()) as send:
            with self.assertRaises(DatabaseUnavailable):
                client.complete([], budget=self.worker)
            send.assert_called_once()
        row, = self.rows()
        self.assertEqual(row["tokens"], 21)
        self.assertEqual(self.worker.settle(row["attempt_id"], usage()), row)
        self.assertEqual(self.ledger.metrics()["execution_tokens"], 21)
        self.assertEqual(self.ledger.discrepancies(), {})

    def test_reservation_lost_ack_never_sends_and_holds_quota(self):
        self.activate_fixture()
        client = OpenAICompatibleChatClient(endpoint=self.cfg.evaluator_endpoint, api_key="", model="demo")
        original = self.store.independent_tx

        @contextmanager
        def uncertain():
            with original() as db:
                yield db
            raise DatabaseUnavailable("lost acknowledgement")

        with patch.object(self.store, "independent_tx", uncertain), patch("urllib.request.urlopen") as send:
            with self.assertRaises(DatabaseUnavailable):
                client.complete([], budget=self.worker)
            send.assert_not_called()
        row, = self.rows()
        self.assertEqual(row["status"], "pending")
        self.other.reconcile(grace=0)
        self.assertEqual(self.worker.snapshot()["task_tokens"], row["reserved_tokens"])
        self.assertEqual(self.other.lookup(row["attempt_id"])["status"], "unknown")

    def test_auxiliary_usage_and_codex_execution(self):
        self.activate_fixture()
        with journal.bind(self.scope), models.model_session(self.directory, self.cfg, self.tag) as session:
            with patch("urllib.request.urlopen", return_value=response()):
                client = models.gateway(self.cfg, "summary", HttpJsonModelGateway)
                self.assertEqual(client.complete_text("system", "prompt-private"), "done")
            session.store(self.tag, [("summary", "deepseek", 17, 4, self.rows()[0]["attempt_id"])])
        self.assertEqual(self.worker.snapshot()["task_tokens"], 0)

        def launch(*args, **kwargs):
            for value in [{"type": "item.completed", "item": {"type": "agent_message",
                           "text": json.dumps({"content": "ok", "tool_calls": []})}},
                          {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}}]:
                kwargs["stdout"].write((json.dumps(value) + "\n").encode())
            return Mock(returncode=0, poll=lambda: 0)

        with patch("super_agent.adapters.codex_cli.executable", return_value="demo"), \
                patch("super_agent.adapters.codex_cli.Popen", side_effect=launch):
            client = CodexClient("demo", max_tokens=300, timeout=10)
            client.complete([], budget=self.ledger.worker(self.tag, self.cfg, provider="codex"))
        total = self.ledger.usage([self.tag])[self.tag]
        self.assertEqual((total["total_tokens"], total["execution_tokens"], total["auxiliary_tokens"]), (34, 13, 21))
        self.assertNotIn("prompt-private", str(self.rows()))
        self.assertFalse((self.directory / "worker-budget.sqlite").exists())

    def test_shadow_has_independent_limits_and_no_task_is_invented(self):
        self.activate_fixture(memory_shadow_daily_calls=1)
        scope = journal.Scope(self.store, self.tag, "internal")
        with journal.bind(scope):
            capture.invoke("memory", lambda: usage())
            with self.assertRaisesRegex(BudgetExceeded, "memory_shadow_limit"):
                capture.invoke("memory", lambda: usage())
        row, = self.rows()
        self.assertIsNone(row["task_id"])
        self.assertEqual((row["trace_id"], row["tokens"]), (self.tag, 21))
        self.assertEqual(self.worker.snapshot()["task_tokens"], 0)

    def test_application_binds_router_and_reports_unavailable(self):
        from super_agent.application.evaluation import EventDecision
        from super_agent.core import Application

        class Evaluator:
            def evaluate(inner, event, config, **kwargs):
                capture.invoke("router", lambda: usage())
                return EventDecision("accepted", "synthetic")

        self.activate_fixture(repository="example/" + self.tag, allowed_actors=("local-user",))
        app = Application(self.directory, self.cfg, database_url=self.dsn, evaluator=Evaluator())
        self.addCleanup(app.close)
        event = dict(source="manual", external_id=self.tag, actor="local-user", repository=self.cfg.repository,
                     kind="issue", addressed=True, text="Add coverage for order processing", thread_key=self.tag)
        result = app.engine.receive(event)
        self.assertTrue(app.engine.receive(event)["duplicate"])
        task = result["task_id"]
        row, = self.rows()
        self.assertEqual((row["task_id"], row["kind"], row["role"]), (task, "activity", "router"))
        self.assertEqual(app.with_token_usage([{"id": task}])[0]["token_usage"]["total_tokens"], 21)
        with patch.object(app.ledger, "usage", side_effect=RuntimeError()):
            self.assertEqual(app.with_token_usage([{"id": task}])[0]["token_usage"], {"unavailable": True})
        self.assertFalse((self.directory / "worker-budget.sqlite").exists())

    def test_shared_request_unallocated_and_reconciliation_detects_drift(self):
        from types import SimpleNamespace
        self.activate_fixture()
        tags = [self.tag, self.tag + "x"]
        members = [SimpleNamespace(scope=journal.Scope(self.store, tag, "manual", task=tag),
                                   payload={}, event_id=tag) for tag in tags]
        with journal.bind(self.scope):
            capture.invoke("router", lambda: usage(), members=members)
        row, = self.rows()
        self.assertIsNone(row["task_id"])
        self.assertEqual(row["tokens"], 21)
        self.assertEqual(self.ledger.discrepancies(), {})
        for item in self.ledger.usage(tags).values():
            self.assertEqual(item["unallocated_requests"], 1)
            self.assertIsNone(item["total_tokens"])
        with self.store.tx() as db:
            db.execute("UPDATE model_usage SET input_tokens=400 WHERE attempt_id=?", (row["attempt_id"],))
        self.assertEqual(self.ledger.reconcile()[row["attempt_id"]], "mismatch")
        self.assertEqual(self.ledger.lookup(row["attempt_id"])["tokens"], 21)
        with self.store.tx() as db:
            db.execute("DELETE FROM budget_entries WHERE ledger_id=?", (self.key,))
        self.assertEqual(self.ledger.discrepancies()[row["attempt_id"]], "missing_ledger")

    def test_failed_reservation_rolls_back_attempt_and_nested_send_is_blocked(self):
        self.activate_fixture(executor_task_tokens=1)
        client = OpenAICompatibleChatClient(endpoint=self.cfg.evaluator_endpoint, api_key="", model="demo")
        with patch("urllib.request.urlopen") as send:
            with self.assertRaises(BudgetExceeded):
                client.complete([], budget=self.worker)
            with self.assertRaises(RuntimeError), self.store.tx():
                client.complete([], budget=self.worker)
            send.assert_not_called()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows("SELECT * FROM model_usage WHERE budget_ledger_id=?"), [])

    def test_auxiliary_completion_survives_missing_body_and_shadow_caps(self):
        self.activate_fixture(memory_shadow_daily_tokens=1)
        with journal.bind(self.scope):
            with self.assertRaises(BudgetExceeded):
                capture.invoke("memory", lambda: usage())
            original = journal.Scope.event

            def fail_body(scope, db, kind, *args, **kwargs):
                if kind == "attempt.succeeded":
                    raise RuntimeError("trial")
                return original(scope, db, kind, *args, **kwargs)

            with patch.object(journal.Scope, "event", fail_body):
                self.assertEqual(capture.invoke("watchdog", lambda: usage()), usage())
        self.assertEqual(self.ledger.metrics()["auxiliary_tokens"], 21)
        self.assertEqual(self.ledger.discrepancies(), {})

    def test_shadow_concurrency_is_shared_between_workers(self):
        self.activate_fixture(memory_background_max_workers=1)
        with journal.bind(self.scope):
            def first():
                with journal.bind(journal.Scope(self.peer, self.tag, "internal")):
                    with self.assertRaises(BudgetExceeded):
                        capture.invoke("memory", lambda: usage())
                return usage()

            capture.invoke("memory", first)
            capture.invoke("memory", lambda: usage())
        self.assertEqual(self.ledger.metrics()["auxiliary_tokens"], 42)

    def test_late_response_and_total_only_usage_preserve_unknown_split(self):
        self.activate_fixture()

        def delayed():
            self.other.reconcile(grace=0)
            return {"usage": {"total_tokens": 44}}

        with journal.bind(self.scope):
            capture.invoke("summary", delayed)
            capture.invoke("summary", lambda: usage())
        item = self.ledger.usage([self.tag])[self.tag]
        self.assertEqual(item["total_tokens"], 65)
        self.assertIsNone(item["prompt_tokens"])
        self.assertIsNone(item["breakdown"][0]["completion_tokens"])
        self.assertEqual(item["unconfirmed_requests"], 0)
        self.assertEqual(self.ledger.metrics()["unknown"], 0)
