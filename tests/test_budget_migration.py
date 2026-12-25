"""Offline migration checks. Only a fresh dedicated PostgreSQL test database may be used."""
from argparse import Namespace
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import migrate_worker_budget as migration
from scripts.backup.backup_sqlite import backup_sqlite
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure.budget_import import MigrationError, read_source
from super_agent.infrastructure.postgres_store import PostgresStore
from super_agent.infrastructure.process_lock import StateLock
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.models import TaskState
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.direct_model_executor import DirectModelExecutor
from super_agent.runtime.worker_budget import BudgetExceeded, budget_ledger


BASIC = """
CREATE TABLE charges(id INTEGER PRIMARY KEY,task TEXT,day TEXT,tokens INTEGER,nano_usd INTEGER,pending INTEGER);
INSERT INTO charges VALUES(1,'old-task','2025-01-01',30,71,0),(2,'old-task','2025-01-02',90,131,1);
"""
MIXED = """
ALTER TABLE charges ADD COLUMN attempt_id TEXT;
UPDATE charges SET attempt_id='reserved' WHERE id=2;
CREATE TABLE charge_source(id INTEGER,provider TEXT,role TEXT);
INSERT INTO charge_source VALUES(1,'example','executor');
CREATE TABLE charge_usage(id INTEGER,prompt_tokens INTEGER,completion_tokens INTEGER);
INSERT INTO charge_usage VALUES(1,20,10);
CREATE TABLE model_activity(task TEXT,role TEXT,provider TEXT,inputs INTEGER,outputs INTEGER,attempt_id TEXT);
INSERT INTO model_activity VALUES('old-task','router','example',4,1,NULL),
 ('old-task','router','example',4,1,NULL),('old-task','review','example',NULL,NULL,'aux');
"""


class SourceTests(unittest.TestCase):
    def test_legacy_combined_only_and_no_invented_prices(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(BASIC)
            first, pending = read_source(db, "source").values()
            self.assertEqual(first["tokens"], 30)
            self.assertIsNone(first["inputs"])
            self.assertIsNone(first["provider"])
            self.assertIsNone(pending["input_price"])
            self.assertIsNone(pending["tokens"])
            self.assertEqual((pending["status"], pending["reserved_nano_usd"]), ("unknown", 131))

    def test_bad_rows_are_not_skipped(self):
        for sql in ("UPDATE charges SET pending=2", "UPDATE charges SET tokens=-1",
                    "UPDATE charge_usage SET prompt_tokens=3", "UPDATE charge_usage SET id=2",
                    "UPDATE charge_source SET id=12", "INSERT INTO charge_usage SELECT * FROM charge_usage",
                    "UPDATE model_activity SET attempt_id='reserved' WHERE attempt_id='aux'",
                    "UPDATE model_activity SET inputs=NULL", "ALTER TABLE charges ADD COLUMN cents INTEGER",
                    "CREATE TABLE unexpected(payload TEXT)", "UPDATE charges SET task=NULL"):
            with self.subTest(sql=sql), closing(sqlite3.connect(":memory:")) as db:
                db.executescript(BASIC + MIXED + sql)
                with self.assertRaises(MigrationError):
                    read_source(db, "source")

    def test_cli_does_not_print_raw_errors(self):
        output = StringIO()
        with patch.object(migration, "run", side_effect=ValueError("private input")), redirect_stdout(output):
            self.assertEqual(migration.main(["preflight"]), 1)
        self.assertEqual(json.loads(output.getvalue()), {"ok": False, "error": "ValueError"})


class MigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_BUDGET_MIGRATION_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires dedicated PostgreSQL budget migration *_test database")
        import psycopg
        with psycopg.connect(cls.dsn) as db:
            if not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema') "
                    "AND schemaname NOT LIKE 'pg_%' LIMIT 1").fetchone():
                raise RuntimeError("refusing non-test or non-empty database")

    def setUp(self):
        import psycopg
        schema = "trial_" + uuid4().hex
        with psycopg.connect(self.dsn) as db:
            db.execute("CREATE SCHEMA " + schema)
        self.url = psycopg.conninfo.make_conninfo(self.dsn, options="-csearch_path=" + schema)
        if "SUPER_AGENT_DATABASE_URL" in os.environ:
            self.addCleanup(os.environ.__setitem__, "SUPER_AGENT_DATABASE_URL", os.environ["SUPER_AGENT_DATABASE_URL"])
        else:
            self.addCleanup(os.environ.pop, "SUPER_AGENT_DATABASE_URL", None)
        os.environ["SUPER_AGENT_DATABASE_URL"] = self.url
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.file = self.root / "worker-budget.sqlite"
        self.key = str(uuid4())
        self.cfg = Config(postgres_budget_ledger_id=self.key)
        self.args = Namespace(ledger_id=self.key, snapshot=self.root / "copy.sqlite", state_dir=self.root,
                              timezone="UTC", writers_stopped=True, backups_verified=True, batch_size=2, config=None)
        self.store = PostgresStore(self.url)
        self.addCleanup(self.store.close)
        with self.store.tx() as db:
            db.execute("INSERT INTO events(id,source,external_id,repository,payload,decision,reason,created_at) "
                       "VALUES('e','manual','e','demo','{}','accept','','now')")
            db.execute("INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at) "
                       "VALUES('old-task','e','demo','actor','title','text','failed','now','now')")
            db.execute("INSERT INTO ctx_checkpoints(task_id,revision,created_at,budget_ref) "
                       "VALUES('old-task',1,'now',?)", (str(self.file),))
        self.context = ContextStore(self.store)
        self.context.create_state(TaskState(task_id="old-task", budget_ref=str(self.file)))
        with closing(sqlite3.connect(self.file)) as db:
            db.executescript(BASIC + MIXED)
        backup_sqlite(self.file, self.args.snapshot)

    def command(self, action):
        self.args.action = action
        return migration.run(self.args)

    def activate(self):
        for action in ("import", "verify", "activate"):
            self.command(action)
        return budget_ledger(self.store, self.cfg, self.root)

    def test_preflight_readonly_and_required_freeze(self):
        before = self.file.read_bytes()
        results = self.command("preflight")
        self.assertNotIn("old-task", json.dumps(results))
        self.assertEqual((results["rows"], results["references"]), (5, 2))
        self.assertEqual(results["totals"]["tokens"], 40)
        self.assertEqual(results["totals"]["reserved_tokens"], 90)
        self.assertEqual(self.file.read_bytes(), before)
        with self.store.tx() as db:
            self.assertFalse(db.execute("SELECT 1 FROM budget_ledgers").fetchone())
        with closing(StateLock(self.root)), self.assertRaises(UserError):
            self.command("import")
        self.args.backups_verified = False
        with self.assertRaises(MigrationError):
            self.command("import")

    def test_idempotence_activation_and_verified_rollback(self):
        self.assertEqual(self.command("import")["inserted"], 5)
        self.assertEqual(self.command("import")["inserted"], 0)
        with self.assertRaises(MigrationError):
            self.command("activate")
        with self.assertRaises(UserError):
            budget_ledger(self.store, Config(), self.root)
        self.assertEqual(self.command("verify")["verified_rows"], 5)
        self.command("activate")
        ledger = budget_ledger(self.store, self.cfg, self.root)
        ledger.verify(str(self.file), task="old-task")
        with self.assertRaises(UserError):
            ledger.verify(str(self.file), task="different")
        self.assertEqual(ledger.usage(["old-task"])["old-task"]["total_tokens"], 40)
        self.assertEqual(ledger.worker("old-task", self.cfg).snapshot()["task_tokens"], 120)
        self.assertFalse(self.command("verify")["live_writes"])
        with closing(sqlite3.connect(self.file)) as db:
            for sql in ("DELETE FROM charges", "UPDATE charge_source SET role='a'",
                        "DELETE FROM charge_usage", "INSERT INTO model_activity(task) VALUES('new')"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
        with self.assertRaises(MigrationError):
            self.command("rollback")
        self.command("freeze")
        with self.assertRaises(UserError):
            ledger.worker("new", self.cfg).reserve(5, 6)
        self.command("resume")
        self.command("freeze")
        self.assertEqual(self.command("rollback")["state"], "retired")
        self.command("rollback")
        self.assertFalse(budget_ledger(self.store, Config(), self.root).postgres)
        with closing(sqlite3.connect(self.file)) as db:
            self.assertEqual(db.execute("UPDATE charges SET tokens=1").rowcount, 2)
        with self.assertRaises(UserError):
            budget_ledger(self.store, self.cfg, self.root)

    def test_only_charges_source_and_barrier_for_missing_aux_table(self):
        with closing(sqlite3.connect(self.file)) as db:
            db.executescript("DROP TABLE model_activity;DROP TABLE charge_source;DROP TABLE charge_usage;")
        self.args.snapshot = self.root / "basic.sqlite"
        backup_sqlite(self.file, self.args.snapshot)
        ledger = self.activate()
        self.assertIsNone(ledger.usage(["old-task"])["old-task"]["prompt_tokens"])
        with closing(sqlite3.connect(self.file)) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO model_activity(task) VALUES('stale')")
        self.command("freeze")
        self.command("rollback")

    def test_failed_batch_restart_and_closed_connection(self):
        import psycopg
        original = migration.metadata

        def disconnect(db, *args, **kwargs):
            result = original(db, *args, **kwargs)
            db.execute("""CREATE FUNCTION stop_batch() RETURNS trigger LANGUAGE plpgsql AS $$
                          BEGIN IF NEW.kind='activity' THEN RAISE EXCEPTION 'batch failure'; END IF;
                          RETURN NEW; END $$""")
            db.execute("CREATE TRIGGER stop_batch BEFORE INSERT ON budget_entries "
                       "FOR EACH ROW EXECUTE FUNCTION stop_batch()")
            return result

        with patch.object(migration, "metadata", disconnect), self.assertRaises(psycopg.Error):
            self.command("import")
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT count(*) AS n FROM budget_entries").fetchone()["n"], 2)
            db.execute("DROP TRIGGER stop_batch ON budget_entries")
        with self.assertRaises(MigrationError):
            self.command("verify")
        self.assertEqual(self.command("import")["inserted"], 3)
        self.command("verify")
        self.command("activate")
        with closing(PostgresStore(self.url)) as restarted:
            ledger = budget_ledger(restarted, self.cfg, self.root)
            ledger.verify(str(self.file), task="old-task")
            restarted.close()
            with self.assertRaises(DatabaseUnavailable):
                ledger.worker("new", self.cfg).reserve(10, 1)
        self.assertFalse(self.command("status")["live_writes"])

    def test_same_total_swapped_rows_and_source_drift(self):
        self.command("import")
        self.command("verify")
        with self.store.tx() as db:
            db.execute("UPDATE budget_entries SET inputs=outputs,outputs=inputs WHERE kind='activity'")
        for action in ("activate", "verify", "import"):
            with self.assertRaises(MigrationError):
                self.command(action)
        with self.store.tx() as db:
            db.execute("UPDATE budget_entries SET inputs=outputs,outputs=inputs WHERE kind='activity'")
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("UPDATE charges SET nano_usd=nano_usd+1")
        with self.assertRaises(MigrationError):
            self.command("activate")
        self.assertEqual(self.command("status")["state"], "staging")

    def test_old_checkpoint_and_state_are_bound_to_the_exact_task(self):
        ledger = self.activate()
        # Restore only needs the ledger and the worktree. No Git or sandbox process is launched.
        executor = DirectModelExecutor.__new__(DirectModelExecutor)
        executor.set_budget_ledger(ledger, self.root)
        manager = JITContextManager(self.context, task_id="old-task")
        work = self.root / "empty"
        work.mkdir()
        executor._restore_resume_state(manager, work)
        self.assertEqual(manager.state.budget_ref, ledger.reference)
        self.assertEqual(self.context.get_checkpoint("old-task").budget_ref, str(self.file))
        self.assertTrue(manager.save_checkpoint(snapshot_sha256="", snapshot_ref="", budget_ref=str(self.file))["ok"])
        self.assertEqual(self.context.get_checkpoint("old-task").budget_ref, ledger.reference)
        with self.store.tx() as db:
            db.execute("UPDATE budget_entries SET nano_usd=99 WHERE status='settled' AND kind='charge'")
        with self.assertRaises(MigrationError):
            ledger.verify(str(self.file), task="old-task")
        with self.assertRaisesRegex(RuntimeError, "budget_unavailable"):
            executor._restore_resume_state(JITContextManager(self.context, task_id="old-task"), work)

    def test_unknown_reference_missing_task_and_backup_tampering(self):
        with self.store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET budget_ref='elsewhere.sqlite'")
        with self.assertRaises(MigrationError):
            self.command("preflight")
        self.assertFalse((self.root / "elsewhere.sqlite").exists())
        with self.store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET task_id='different',budget_ref=?", (str(self.file),))
        with self.assertRaises(MigrationError):
            self.command("import")
        with self.store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET task_id='old-task'")
        with self.args.snapshot.open("ab") as out:
            out.write(b"modified")
        with self.assertRaises(MigrationError):
            self.command("import")

    def test_failed_initialization_with_only_auxiliary_history(self):
        with closing(sqlite3.connect(self.file)) as db:
            db.executescript("DELETE FROM charge_source;DELETE FROM charge_usage;DELETE FROM charges;")
        with self.assertRaises(MigrationError):
            self.command("preflight")
        with self.store.tx() as db:
            db.execute("DELETE FROM ctx_checkpoints")
        self.assertEqual(self.command("preflight")["rows"], 3)
        self.args.snapshot = self.root / "aux.sqlite"
        backup_sqlite(self.file, self.args.snapshot)
        self.activate().verify(str(self.file), task="old-task")

    def test_historical_resolution_requires_actual_cost_and_blocks_rollback(self):
        ledger = self.activate()
        with self.assertRaises(BudgetExceeded):
            ledger.worker("old-task", self.cfg).reserve(1, 1)
        args = dict(operator="test", evidence="record", usage={"prompt_tokens": 11, "completion_tokens": 6})
        with self.assertRaises(UserError):
            ledger.resolve("reserved", **args)
        self.assertFalse(self.command("status")["live_writes"])
        ledger.resolve("reserved", **args, confirmed_nano_usd=217)
        self.assertEqual(ledger.lookup("reserved")["nano_usd"], 217)
        ledger.verify(str(self.file), task="old-task")
        self.command("freeze")
        with self.assertRaisesRegex(MigrationError, "new business"):
            self.command("rollback")
        self.command("resume")
        self.assertTrue(self.command("verify")["live_writes"])

    def test_first_reservation_protects_even_after_release(self):
        ledger = self.activate()
        key = ledger.worker("new", self.cfg).reserve(3, 5)
        self.assertTrue(self.command("status")["live_writes"])
        ledger.resolve(key, operator="operator", evidence="cancelled", not_sent=True)
        self.command("freeze")
        with self.assertRaises(MigrationError):
            self.command("rollback")
        self.assertEqual(self.command("status")["state"], "frozen")
        self.command("resume")
        self.assertEqual(ledger.lookup(key)["status"], "released")

    def test_first_auxiliary_call_protects_against_stale_rollback(self):
        ledger = self.activate()
        with self.store.tx() as db:
            ledger.begin_activity(db, "next", "next", "summary", "example",
                                  Namespace(task="old-task", trace="trace"), 12)
        self.assertTrue(self.command("status")["live_writes"])
        self.command("freeze")
        with self.assertRaises(MigrationError):
            self.command("rollback")

    def test_publication_failure_recover_audit_and_rollback(self):
        self.args.config = self.root / "config.json"
        self.args.config.write_text('{"workers":2}', "utf-8")
        self.command("import")
        self.command("verify")
        self.args.publish_config = True
        with patch.object(migration, "publish_config", side_effect=OSError()), self.assertRaises(OSError):
            self.command("activate")
        with self.assertRaises(UserError):
            budget_ledger(self.store, Config(), self.root)
        self.assertTrue(self.command("verify")["configured"])
        self.assertEqual(json.loads(self.args.config.read_text("utf-8")),
                         {"workers": 2, "postgres_budget_ledger_id": self.key})
        self.args.publish_config = False
        with closing(StateLock(self.root)):
            self.assertEqual(self.command("audit")["verified_rows"], 5)
        self.command("freeze")
        self.args.publish_config = True
        self.command("rollback")
        self.assertEqual(json.loads(self.args.config.read_text("utf-8"))["postgres_budget_ledger_id"], "")

    def test_cutover_disconnect_after_old_file_fenced_and_retry(self):
        import psycopg
        self.command("import")
        self.command("verify")
        transaction = migration.Maintenance.tx

        @contextmanager
        def interrupt(store, **kwargs):
            with transaction(store, **kwargs) as db:
                yield db
                with closing(sqlite3.connect(self.file)) as source:
                    if source.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
                        store.conn.close()
                        raise psycopg.OperationalError("lost connection before commit")

        with patch.object(migration.Maintenance, "tx", interrupt), self.assertRaises(psycopg.OperationalError):
            self.command("activate")
        self.assertEqual(self.command("status")["state"], "staging")
        with closing(sqlite3.connect(self.file)) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM charges")
        self.command("activate")
        self.assertFalse(self.command("status")["live_writes"])

    def test_new_day_limits_count_only_todays_spend_and_keep_task_history(self):
        ledger = self.activate()
        task = ledger.worker("old-task", self.cfg)
        self.assertEqual(task.snapshot()["daily_estimated_usd"], 0)
        self.assertEqual(task.snapshot()["task_tokens"], 120)
        ledger.resolve("reserved", operator="ops", evidence="never-sent", not_sent=True)
        key = task.reserve(1, 1)
        with self.store.tx() as db:
            db.execute("UPDATE budget_entries SET billing_day=billing_day-1 WHERE attempt_id=?", (key,))
        old_day = ledger.lookup(key)["billing_day"]
        task.settle(key, {"prompt_tokens": 9, "completion_tokens": 1})
        self.assertEqual(ledger.lookup(key)["billing_day"], old_day)
        self.assertEqual(task.snapshot()["daily_estimated_usd"], 0)
        self.assertEqual(task.snapshot()["task_tokens"], 40)
        ledger.verify(str(self.file), task="old-task")

    def test_abort_before_publication_and_new_snapshot(self):
        self.command("import")
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("UPDATE charges SET nano_usd=30")
        with self.assertRaises(MigrationError):
            self.command("verify")
        self.command("abort")
        self.assertFalse(budget_ledger(self.store, Config(), self.root).postgres)
        self.args.ledger_id = self.key = str(uuid4())
        self.args.snapshot = self.root / "next.sqlite"
        backup_sqlite(self.file, self.args.snapshot)
        self.assertEqual(self.command("import")["inserted"], 5)
        self.command("verify")
        self.command("activate")
        with self.assertRaises(MigrationError):
            self.command("abort")
