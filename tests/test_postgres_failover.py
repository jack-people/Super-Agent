"""Opt-in live PG fault drill. Creates its own instances, never uses configured service URLs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent import postgres_ha
from super_agent.application import service_api
from super_agent.bootstrap.api import ApiRuntime
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable
from super_agent.infrastructure import consumer_leases, service_accounts
from super_agent.infrastructure.coordinator import Coordinator
from super_agent.infrastructure.postgres_budget import policy
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.runtime.cross_node import _ownership_source_ok
from tests.pg_pair import Pair, wait


TABLES = ("api_v1_requests", "message_inbox", "tasks", "interaction_events", "interaction_contents",
          "interaction_versions", "memory_entries", "consumer_offsets", "budget_ledgers", "budget_entries",
          "budget_reference_map", "budget_imports", "super_agent_schema_migrations", "ctx_schema_version")


def snapshot(db):
    return {t: db.execute(f"SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text) AS rows FROM {t} t"
                          ).fetchone()["rows"] for t in TABLES}


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_PG_BIN"), "requires PostgreSQL server binaries for disposable HA pair")
class Failover(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        pair = self.pair = Pair(root)
        self.addCleanup(pair.close)
        # Replacing all of os.environ loses empty Git settings on Windows.
        for name in set(os.environ) | {"PGPASSWORD", "SUPER_AGENT_DATABASE_URL", "SUPER_AGENT_HA_CANDIDATE_URL"}:
            if name.startswith("PG") or name in ("SUPER_AGENT_DATABASE_URL", "SUPER_AGENT_HA_CANDIDATE_URL"):
                if name in os.environ:
                    self.addCleanup(os.environ.__setitem__, name, os.environ.pop(name))
                else:
                    self.addCleanup(os.environ.pop, name, None)
        os.environ["PGPASSWORD"] = pair.env["PGPASSWORD"]
        os.environ["SUPER_AGENT_DATABASE_URL"] = pair.url
        pair.init()
        pair.clone(pair.a, pair.b)
        system = pair.scalar(pair.a, "SELECT system_identifier::text FROM pg_control_system()")
        cfg = self.cfg = Config(repository="sample/ha", allowed_actors=("alice", "v1:client"),
                                managed_workspace_root=str(root / "projects"), api_offline_max_pending=10,
                                postgres_ha_system_id=system, postgres_ha_standby="sa_peer",
                                postgres_budget_ledger_id=str(uuid4()), postgres_pool_timeout_seconds=2,
                                executor_input_usd_per_million=1, executor_output_usd_per_million=2)
        key = cfg.postgres_budget_ledger_id
        # Provision the schema and ledger before enabling runtime enforcement.
        with closing(PostgresStore(pair.url)) as store, store.tx() as db:
            db.execute("INSERT INTO budget_ledgers VALUES(?,1,'active','UTC',?,now())",
                       (key, policy(cfg, cfg.executor_task_tokens)))
            db.execute("INSERT INTO budget_reference_map VALUES('fixture',?,now())", (key,))
            db.execute("INSERT INTO budget_imports VALUES(?,'fixture','source','content',now(),now(),NULL,NULL)", (key,))
        self.app = Application(root / "control", replace(cfg, runtime_role="coordinator"), pair.url)
        self.addCleanup(self.app.close)
        self.api = ApiRuntime(root / "api", replace(cfg, runtime_role="api"), pair.url)
        self.addCleanup(self.api.close)
        self.store = self.app.store
        self.project = self.app.projects.create_managed_project(
            repository=cfg.repository, owner="alice", source="manual", display_name="demo")["id"]
        token = secrets.token_urlsafe(32)
        service_accounts.configure(self.store, "client", token, [self.project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.digest = service_accounts.fingerprint(token)
        self.budget = self.app.ledger.worker("task", cfg, provider="deepseek")

    def submit(self, key):
        return service_api.submit(self.api, self.digest, key, self.project, "Add reporting tests")[1]["receipt_id"]

    def check_monitor(self, protected):
        with patch.object(self.app.dependency_probe, "statuses", return_value=()):
            self.app.monitor.refresh()
        sample = self.app.monitor.snapshot()["sample"]["replication"]
        self.assertEqual(sample["protected"], protected)
        self.assertEqual(self.api.readiness()["ready"], protected)
        codes = {a["code"] for a in self.app.monitor.alerts()["active"]}
        self.assertEqual("replication_unprotected" in codes, not protected)

    def interrupt_standby(self):
        p = self.pair
        self.check_monitor(True)
        with self.assertRaises(DatabaseUnavailable):
            Coordinator(p.url, replace(self.cfg, postgres_budget_ledger_id=str(uuid4())))
        with self.assertRaises(DatabaseUnavailable):
            postgres_ha.probe(replace(self.cfg, postgres_ha_system_id="1"))
        with self.assertRaises(DatabaseUnavailable), self.store.tx() as db:
            db.execute("SET LOCAL synchronous_commit='local'")
            db.execute("INSERT INTO rsi_metrics VALUES('unsafe','now','{}')")
        with self.assertRaises(DatabaseUnavailable), self.store.tx() as db:
            db.execute("INSERT INTO rsi_metrics VALUES('interrupted','now','{}')")
            path = p.stop(p.b)
        self.check_monitor(False)
        with self.assertRaises(DatabaseUnavailable):
            self.submit("refused")
        with self.assertRaises(DatabaseUnavailable):
            self.budget.reserve(12, 8)
        with self.store.tx(write=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM rsi_metrics WHERE id IN ('interrupted','unsafe')").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM budget_entries").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM api_v1_requests").fetchone())
        p.start(p.b, path)
        wait(lambda: postgres_ha.probe(self.cfg)["ok"])
        self.check_monitor(True)
        print("PASS stopped standby, rollback, intake and budget blocked, alarm resolved", flush=True)

    def cancel_wait(self):
        p = self.pair
        metrics = self.api.store.database_metrics
        before = metrics()["commit_unknown"]
        with ThreadPoolExecutor(1) as executor:
            p.scalar(p.b, "SELECT pg_wal_replay_pause()")
            try:
                wait(lambda: p.scalar(p.b, "SELECT pg_get_wal_replay_pause_state()='paused'"))
                request = executor.submit(self.submit, "original")
                pid = wait(lambda: p.scalar(p.a, "SELECT pid FROM pg_stat_activity "
                                            "WHERE wait_event='SyncRep' AND query LIKE 'COMMIT%'"), timeout=10)
                lag = postgres_ha.probe(replace(self.cfg, postgres_ha_max_lag_bytes=0))
                self.assertEqual(lag["reason"], "replication_lag")
                self.assertGreater(lag["replay_bytes"], 0)
                self.assertTrue(p.scalar(p.a, f"SELECT pg_cancel_backend({int(pid)})"))
                with self.assertRaises(DatabaseUnavailable):
                    request.result(timeout=8)
                self.assertEqual(metrics()["commit_unknown"], before + 1)
            finally:
                p.scalar(p.b, "SELECT pg_wal_replay_resume()")
        wait(lambda: postgres_ha.probe(self.cfg)["replay_bytes"] == 0)
        with self.store.tx(write=False) as db:
            row, = db.execute("SELECT receipt_id FROM api_v1_requests").fetchall()
        self.assertEqual(self.submit("original"), row["receipt_id"])
        print(f"PASS blocked replay gap={lag['replay_bytes']}B, cancellation unknown, same receipt", flush=True)

    def evidence(self):
        with self.store.tx(write=False) as db:
            result = snapshot(db)
        self.assertTrue(all(result.values()), [key for key, value in result.items() if not value])
        return result

    def transition(self, old, new, mode):
        p = self.pair
        before = self.evidence()
        marker = postgres_ha.probe(self.cfg)
        self.assertTrue(marker["ok"])
        os.environ["SUPER_AGENT_HA_CANDIDATE_URL"] = p.dsn(new)

        def candidate(**changes):
            args = dict(timeline=marker["timeline"], min_lsn=marker["min_lsn"])
            return postgres_ha.probe(self.cfg, standby=True, **{**args, **changes})

        self.assertFalse(candidate()["ok"])  # receiver still connected
        with self.assertRaises(AssertionError):
            p.promote(old, new)
        start = monotonic()
        p.stop(old, mode)
        self.assertFalse(self.api.readiness()["ready"])
        self.assertFalse(self.owner.heartbeat(True))
        self.owner.close()
        with self.assertRaises(AssertionError):
            p.promote(old, new)
        p.detach(old, new)
        self.assertFalse(candidate(timeline=marker["timeline"] + 1)["ok"])
        self.assertFalse(candidate(min_lsn="FFFFFFFF/FFFFFFFF")["ok"])
        wait(lambda: candidate()["ok"])
        p.promote(old, new)

        # Each existing pool replaces its own broken sessions. Only repeat
        # read-only observations during the outage, never replay a write.
        def recovered():
            try:
                self.assertEqual(service_api.receipt(self.api, self.digest, self.receipt)["receipt_id"], self.receipt)
                self.assertEqual(self.evidence(), before)
                return True
            except DatabaseUnavailable:
                return False

        wait(recovered)
        read_time = monotonic() - start
        self.assertLess(read_time, 30)
        self.check_monitor(False)
        with self.assertRaises(DatabaseUnavailable):
            self.submit("unprotected")
        p.clone(new, old)
        wait(lambda: postgres_ha.probe(self.cfg)["ok"])
        rebuilt = monotonic() - start
        self.check_monitor(True)
        self.assertEqual(self.evidence(), before)
        self.assertTrue(_ownership_source_ok(p.url)["ok"])
        generation = self.owner.generation
        self.owner = Coordinator(p.url, self.cfg)
        self.addCleanup(self.owner.close)
        self.assertEqual(self.owner.generation, generation + 1)
        self.assertTrue(self.owner.heartbeat(True))
        self.assertEqual(self.submit("original"), self.receipt)
        self.assertNotEqual(self.submit("after-" + mode), self.receipt)
        total = monotonic() - start
        self.assertLess(total, 90)
        print(f"PASS {mode} read={read_time:.3f}s redundancy={rebuilt:.3f}s protected_accept={total:.3f}s "
              f"replay_gap={marker['replay_bytes']}B generation={self.owner.generation} "
              f"matched={len(before)} tables", flush=True)

    def test_synchronous_pair(self):
        import psycopg
        from psycopg.rows import dict_row

        p = self.pair
        self.interrupt_standby()
        self.cancel_wait()
        self.owner = Coordinator(p.url, self.cfg)
        self.addCleanup(self.owner.close)
        self.assertTrue(self.owner.heartbeat(True))
        self.receipt = self.submit("original")
        self.assertTrue(self.app.inbox.run_once())
        self.assertTrue(service_api.receipt(self.api, self.digest, self.receipt)["task_id"])
        self.store.create_memory_entry(repository=self.cfg.repository, kind="convention", title="Types",
                                       content="Use type annotations", status="approved")
        with self.store.tx() as db:
            lease = consumer_leases.acquire(db, consumer_leases.MONITOR_KEY, "fixture", 10)
            lease.complete(db)
        hold = self.budget.reserve(12, 8)
        self.transition(p.a, p.b, "immediate")
        self.assertEqual(self.budget.reserve(12, 8, attempt_id=hold), hold)
        self.assertEqual(self.app.ledger.lookup(hold)["status"], "pending")
        usage = {"prompt_tokens": 10, "completion_tokens": 4}
        self.budget.settle(hold, usage)
        self.transition(p.b, p.a, "fast")
        self.budget.settle(hold, usage)
        data = self.evidence()
        self.assertEqual(len(data["api_v1_requests"]), 3)
        self.assertEqual(len(data["budget_entries"]), 1)
        self.assertEqual((data["budget_entries"][0]["status"], data["budget_entries"][0]["tokens"],
                          data["budget_entries"][0]["nano_usd"]), ("settled", 14, 18000))
        # The archived copy has the same system ID. Keep it off both service endpoints.
        archive = p.backup(p.a)
        with (archive / "postgresql.auto.conf").open("a", encoding="ascii") as f:
            f.write("\ndefault_transaction_read_only=on\n")
        p.start(p.archive, archive)
        with psycopg.connect(p.dsn(p.archive), row_factory=dict_row, target_session_attrs="read-only") as db:
            self.assertEqual(snapshot(db), data)
        print("PASS idempotent settlement, verified offline backup restored and compared", flush=True)
