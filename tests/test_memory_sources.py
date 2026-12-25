"""The identical source-order contract runs on independent SQLite and PostgreSQL connections."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock
import uuid

from super_agent.application.memory import MemoryService
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure.interactions import INTERACTION_TABLES, record, scope_id
from super_agent.infrastructure.sqlite_store import Store
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.memory import ContextMemory
from super_agent.runtime.context.models import MemoryCandidate
from super_agent.runtime.context.storage import ContextStore, migrate_context_schema
from super_agent.runtime.memory_worker import MemoryExtractionWorker
from tests.memory_support import bind_task


class SourceContract:
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = "demo/" + uuid.uuid4().hex
        self.service = self.connect()
        self.store = self.service.store
        self.ctx = self.service.context_store
        self.a, self.b = self.task(), self.task()

    def connect(self):
        store = self.open_store()
        self.addCleanup(store.close)
        service = MemoryService(store, Config(repository=self.repo), self.root, context_store=ContextStore(store))
        service.sync_markdown_file = Mock()
        return service

    def task(self, **kwargs):
        task = uuid.uuid4().hex
        bind_task(self.store, task, repo=self.repo, **kwargs)
        return task

    def info(self, task, text, context=None):
        return ContextMemory(context or self.ctx, ContextSettings(enabled=True)).save(
            task, info_type="user_context", content=text)["id"]

    def append(self, task, text):
        info = self.info(task, text)
        return self.ctx.append_memory_event(task, text, info_id=info, kind="user_context")

    def decide(self, task, seq=1, *, service=None, value="new", **kwargs):
        return (service or self.service).commit_decision(
            source_task_id=task, source_event_seq=seq, scope="resident", title="Style",
            content=value, memory_key="style", **kwargs)

    def worker(self, task, scope="resident", service=None):
        def decide(packet):
            event = packet["events"][-1]
            return [dict(repository="foreign", subject_id="other", project_id="untrusted",
                         owner_id="mallory", scope=scope, title="Style", content=event["summary"],
                         source_event_seq=event["seq"], memory_key="style", source_version=999999,
                         evidence_refs=["info:" + event["info_id"]])]
        result = MemoryExtractionWorker(service or self.service, worker_id="test", decide=decide).process_task(task)
        return result["decisions"][0]

    def active(self):
        return self.store.list_memory_entries(repository=self.repo, status="approved")

    def rows(self, sql, *args):
        with self.store.tx(write=False) as db:
            return [dict(row) for row in db.execute(sql, args).fetchall()]

    def race(self, left, right):
        barrier = Barrier(2)

        def run(fn):
            barrier.wait(timeout=10)
            return fn()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, (left, right)))

    def test_a2_b1_restart_and_spoofed_model_identity(self):
        self.append(self.a, "initial")
        self.assertEqual(self.append(self.a, "short"), 2)
        first = self.worker(self.a)
        self.assertEqual(self.append(self.b, "detailed"), 1)
        updated = self.worker(self.b, service=self.connect())
        self.assertTrue(first["applied"] and updated["applied"])
        self.assertGreater(updated["source_version"], first["source_version"])
        self.assertEqual(updated["supersedes"], first["id"])
        item, = self.active()
        self.assertEqual((item["owner_id"], item["subject_id"], item["project_id"], item["content"]),
                         ("alice", "alice", None, "detailed"))
        self.assertEqual(self.rows("SELECT relation FROM event_relations WHERE origin_id=? AND target_id=?",
                                   updated["interaction_id"], first["interaction_id"]), [{"relation": "corrects"}])

    def test_late_index_repair_does_not_refresh_a_fact(self):
        original = self.info(self.a, "old")
        self.append(self.b, "new")
        self.assertTrue(self.worker(self.b)["applied"])
        self.ctx.append_memory_event(self.a, "repaired", info_id=original)
        self.assertEqual(self.worker(self.a)["reason"], "older_source_event")
        self.assertEqual(self.active()[0]["content"], "new")

    def test_equal_cursors_replay_conflict_and_explicit_target(self):
        self.append(self.a, "first")
        self.append(self.b, "second")
        first = self.decide(self.a)
        self.assertEqual(self.decide(self.a)["reason"], "duplicate_source_event")
        self.assertTrue(self.decide(self.a, value="conflict")["review_required"])
        updated = self.decide(self.b, expected_interaction_id=first["interaction_id"])
        self.assertEqual(updated["revision"], 2)
        self.append(self.a, "third")
        self.assertEqual(self.decide(self.a, 2, expected_interaction_id=first["interaction_id"])["reason"],
                         "correction_target_changed")
        self.assertEqual(len(self.rows("SELECT * FROM memory_reviews WHERE scope_id=?",
                                       scope_id(self.repo, "resident", "alice", "alice"))), 2)

    def test_concurrent_first_publication_and_empty_owner_key(self):
        other = self.connect()
        self.append(self.a, "old")
        self.append(self.b, "new")
        results = self.race(lambda: self.decide(self.a, value="old"),
                            lambda: self.decide(self.b, service=other))
        self.assertTrue(results[1]["applied"])
        self.assertEqual([x["content"] for x in self.active()], ["new"])
        self.race(lambda: self.service.propose(title="Shared", content="x", approve=True),
                  lambda: other.propose(title="Shared", content="y", approve=True))
        shared, = [x for x in self.active() if x["owner_id"] is None]
        self.assertEqual(shared["revision"], 2)

    def test_concurrent_producers_and_idempotent_append(self):
        other = self.connect().context_store
        ids = self.race(lambda: self.info(self.a, "x"), lambda: self.info(self.b, "y", other))
        versions = self.rows("SELECT source_version FROM interaction_versions WHERE scope_id=? ORDER BY 1",
                             scope_id(self.repo, "resident", "alice", "alice"))
        self.assertEqual([v["source_version"] for v in versions], [1, 2])
        self.assertEqual(self.race(lambda: self.ctx.append_memory_event(self.a, "one", info_id=ids[0]),
                                   lambda: other.append_memory_event(self.a, "one", info_id=ids[0])), [1, 1])

    def test_project_and_owner_scopes_are_independent(self):
        tasks = [self.a, self.task(project="p2"), self.task(actor="bob")]
        for task in tasks:
            self.append(task, "example")
            self.assertEqual(self.worker(task, scope="project")["source_version"], 1)
        self.assertEqual({(r["project_id"], r["owner_id"]) for r in self.active()},
                         {("project-1", "alice"), ("p2", "alice"), ("project-1", "bob")})

    def test_recheck_binding_validity_and_ambiguous_evidence(self):
        orphan = uuid.uuid4().hex
        self.append(orphan, "unknown")
        self.assertEqual(self.worker(orphan)["reason"], "unknown_source_scope")
        self.append(self.a, "old")
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET actor='other' WHERE id=?", (self.a,))
        self.assertEqual(self.worker(self.a)["reason"], "source_binding_changed")
        self.append(self.b, "one")
        self.append(self.b, "two")
        refs = ["info:" + self.info(self.b, name) for name in ("one", "two")]
        self.assertEqual(self.decide(self.b, 2, evidence_refs=refs)["reason"], "ambiguous_evidence")
        self.ctx.set_info_status(refs[0][5:], "stale")
        self.assertEqual(self.decide(self.b)["reason"], "invalid_source")
        self.assertEqual(self.active(), [])

    def test_proposal_keeps_original_order_and_forget_blocks_delayed_work(self):
        proposal = self.service.propose(scope="resident", owner_id="alice", title="Style",
                                        content="pending", memory_key="style")
        self.append(self.a, "new")
        current = self.decide(self.a)
        with self.assertRaises(UserError):
            self.service.approve(proposal["id"])
        self.append(self.b, "in flight")
        self.service.forget(current["id"])
        self.assertEqual(self.worker(self.b)["reason"], "older_source_event")
        with self.assertRaises(UserError):
            self.service.approve(current["id"])
        self.assertFalse(self.active())
        self.append(self.b, "fresh")
        self.assertTrue(self.worker(self.b)["applied"])

    def test_candidate_approval_rechecks_head_and_revokes_only_linked_entry(self):
        def submit(task):
            cid = uuid.uuid4().hex
            self.ctx.save_candidate(MemoryCandidate(candidate_id=cid, task_id=task, project=self.repo,
                                    title="Shared", content="same", source_version="v1", evidence_refs=[],
                                    status="pending_review"))
            return cid
        old, fresh = submit(self.a), submit(self.b)
        promoted = self.service.approve(fresh)
        self.assertTrue(self.service.approve(fresh)["deduped"])
        with self.assertRaises(UserError):
            self.service.approve(old)
        other = self.service.approve(submit(self.task(project="p2")))
        self.assertEqual(self.service.revoke(fresh)["revoked_memory_entries"], [promoted["id"]])
        self.assertEqual([i["id"] for i in self.active()], [other["id"]])

    def test_archived_fact_and_replayed_evidence_survive_restart(self):
        self.append(self.a, "old")
        item = self.decide(self.a)
        self.append(self.b, "delayed")
        self.service.revoke(item["id"])
        result = self.decide(self.b, service=self.connect())
        self.assertEqual(result["reason"], "older_source_event")
        self.assertFalse(self.active())

    def test_ticket_review_rechecks_project_and_preserves_pending_on_failure(self):
        with self.store.tx() as db:
            self.store.propose_ticket_memory(db, task_id=self.a, thread_id="thread", repository=self.repo,
                                             project_id="project-1", title="Summary", content="result")
            db.execute("UPDATE tasks SET project_id='other' WHERE id=?", (self.a,))
        entry, = self.store.list_memory_entries(repository=self.repo)
        with self.assertRaises(UserError):
            self.service.approve(entry["id"])
        self.assertEqual(self.rows("SELECT status FROM memory_entries WHERE id=?", entry["id"]),
                         [{"status": "pending_review"}])

    def test_history_import_cannot_assign_a_new_version(self):
        from super_agent.infrastructure.memory_versions import seed_baseline
        with self.store.tx() as db:
            db.execute("INSERT INTO memory_entries(id,repository,kind,title,content,status,created_at,updated_at,"
                       "owner_id,scope,subject_id,memory_key,source_event_seq,revision) "
                       "VALUES(?,?,'lesson','Style','prior','forgotten','t','t','alice','resident',"
                       "'alice','style',700,3)", (self.a, self.repo))
            seed_baseline(db, self.store.backend)
            seed_baseline(db, self.store.backend)
        self.assertEqual(self.rows("SELECT source_version FROM memory_evidence WHERE entry_id=?", self.a),
                         [{"source_version": 0}])
        old = self.service.commit_decision(owner_id="alice", scope="resident", title="Style",
                                           memory_key="style", content="late", source_event_seq=800)
        self.assertEqual(old["reason"], "incomparable_source")
        self.append(self.b, "new")
        self.assertEqual(self.worker(self.b)["revision"], 4)

    def test_same_model_source_cannot_replace_a_correction_in_flight(self):
        self.append(self.a, "old")
        self.append(self.b, "new")
        other = self.connect()

        def delayed(packet):
            self.worker(self.b, service=other)
            return [{"scope": "resident", "title": "Style", "content": "old",
                     "source_event_seq": 1, "memory_key": "style"}]

        worker = MemoryExtractionWorker(self.service, worker_id="delayed", decide=delayed)
        self.assertEqual(worker.process_task(self.a)["decisions"][0]["reason"], "older_source_event")
        self.assertEqual(self.active()[0]["content"], "new")

    def test_duplicate_unowned_baseline_is_retained_for_review(self):
        from super_agent.infrastructure.memory_versions import seed_baseline
        with self.store.tx() as db:
            for rev, entry in enumerate((self.a, self.b), start=1):
                db.execute("INSERT INTO memory_entries(id,repository,kind,title,content,status,created_at,"
                           "updated_at,scope,memory_key,revision) VALUES(?,?,'lesson','Style','prior',"
                           "'approved','t','t','project','style',?)", (entry, self.repo, rev))
            seed_baseline(db, self.store.backend)
        self.assertEqual([x["id"] for x in self.active()], [self.b])
        self.assertEqual(self.rows("SELECT status FROM memory_entries WHERE id=?", self.a),
                         [{"status": "pending_review"}])
        with self.assertRaises(UserError):
            self.service.approve(self.a)

    def test_schema_replay_and_transaction_rollback(self):
        args = dict(source="test", key=self.repo, kind="fact", scopes=[self.repo])
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.store.tx() as db:
                record(db, **args)
                raise RuntimeError("abort")
        with self.store.tx() as db:
            event = record(db, **args)
            self.assertEqual(record(db, **args), event)
            for table in INTERACTION_TABLES:
                db.execute(f"SELECT * FROM {table} LIMIT 0")
        self.assertEqual(self.rows("SELECT last_version FROM interaction_counters WHERE scope_id=?", self.repo),
                         [{"last_version": 1}])
        self.assertFalse(self.rows("SELECT id FROM events WHERE id=?", event))


class SQLiteSourceTests(SourceContract, unittest.TestCase):
    def open_store(self):
        return Store(self.root / "memory.sqlite")

    @unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_MIGRATION_DSN"), "requires an empty *_test target")
    def test_offline_copy_keeps_version_and_tombstone(self):
        from psycopg.conninfo import conninfo_to_dict
        from scripts.migrate_sqlite_to_postgres import migrate
        from super_agent.infrastructure.postgres_store import PostgresStore
        dsn = os.environ["SUPER_AGENT_TEST_MIGRATION_DSN"]
        if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
            self.skipTest("requires a dedicated *_test database")
        self.append(self.a, "one")
        self.append(self.b, "late")
        self.service.forget(self.worker(self.a)["id"])
        self.store.close()
        counts = migrate(self.root / "memory.sqlite", dsn, apply=True)
        self.assertEqual(counts["copied"]["memory_evidence"], 2)
        target = PostgresStore(dsn)
        self.addCleanup(target.close)
        ctx = ContextStore(target)
        service = MemoryService(target, Config(repository=self.repo), self.root, context_store=ctx)
        self.assertEqual(self.worker(self.b, service=service)["reason"], "older_source_event")
        ctx.append_memory_event(self.b, "fresh", info_id=self.info(self.b, "new", ctx))
        self.assertEqual(self.worker(self.b, service=service)["revision"], 2)

    def test_v5_baseline_replay_and_reopen(self):
        self.append(self.a, "old")
        with self.store.tx() as db:
            for table in reversed(INTERACTION_TABLES):
                db.execute(f"DROP TABLE {table}")
            db.execute("DELETE FROM ctx_schema_version WHERE version=6")
            db.execute("INSERT INTO memory_entries(id,repository,kind,title,content,status,created_at,updated_at,"
                       "owner_id,scope,subject_id,memory_key,source_event_seq,revision) "
                       "VALUES('old',?,'lesson','Style','prior','approved','t','t','alice','resident',"
                       "'alice','style',900,4)", (self.repo,))
            migrate_context_schema(db)
        restarted = self.connect()
        self.assertEqual(self.worker(self.a, service=restarted)["reason"], "unversioned_source")
        self.assertEqual(self.rows("SELECT source_version FROM memory_evidence"), [{"source_version": 0}])
        self.append(self.b, "new")
        self.assertEqual(self.worker(self.b)["revision"], 5)
        self.assertEqual(len(self.rows("SELECT * FROM memory_evidence")), 2)


class PostgreSQLSourceTests(SourceContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.getenv("SUPER_AGENT_TEST_POSTGRES_DSN")
        if not cls.dsn:
            raise unittest.SkipTest("requires an isolated *_test database")
        from psycopg.conninfo import conninfo_to_dict
        if not conninfo_to_dict(cls.dsn).get("dbname", "").endswith("_test"):
            raise unittest.SkipTest("use a dedicated *_test database")

    def open_store(self):
        from super_agent.infrastructure.postgres_store import PostgresStore
        return PostgresStore(self.dsn)
