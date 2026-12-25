"""Offline journal cutover contract. Never call a real provider or access a user's state directory."""
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.memory import ContextMemory
from super_agent.runtime.context.storage import ContextStore
from super_agent.runtime.memory_worker import MemoryExtractionWorker
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from super_agent import memory_admin as admin
from super_agent.application.memory import MemoryService
from super_agent.core import Application, Config, UserError
from super_agent.infrastructure import journal, memory_feed as feed
from super_agent.runtime.journal_memory import JournalMemoryWorker
from super_agent.runtime.worker_budget import BudgetExceeded
from tests.memory_support import bind_task
from tests.test_fastapi import EVENT


def proposals(packet):
    return [{"memory_key": "style", "title": "type hints", "content": e["text"],
             "source_event_seq": e["seq"], "evidence_refs": [e["evidence_ref"]]}
            for e in packet["events"]]


class Contract:
    dsn = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.repo = "demo/" + uuid4().hex
        self.cfg = Config(repository=self.repo, memory_background_enabled=True, memory_background_mode="active",
                          memory_background_owner_id="worker-identity", memory_auto_publish_enabled=True,
                          allowed_actors=("local-user", "second"), context_management_enabled=False)
        self.calls = []
        self.gateway = Mock()
        self.gateway.complete_text.side_effect = self.complete
        self.app = Application(self.folder, self.cfg, database_url=self.dsn, model_gateway=self.gateway)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.worker = self.app.memory_scheduler.pool.worker

    def complete(self, system, user, **kwargs):
        packet = json.loads(user)
        self.calls.append(packet)
        return json.dumps({"decisions": proposals(packet)})

    def worker_for(self, *, shadow=False, decide=proposals, policy=feed.POLICY, **config):
        cfg = replace(self.cfg, **config)
        return JournalMemoryWorker(MemoryService(self.store, cfg, self.folder), decide=decide,
                                   limit=12, lease_seconds=30, dry_run=shadow, publish_limit=1,
                                   publish_scopes=cfg.memory_auto_publish_scopes, policy=policy)

    def source(self, text="Always use type hints.", actor="local-user", project=None,
               kind="router.input", task=None, payload=None):
        scope = journal.Scope(self.store, uuid4().hex, "manual", self.repo, actor, project, task=task)
        event = dict(EVENT, actor=actor, repository=self.repo, text=text)
        if project:
            event["project_id"] = project
        with self.store.tx() as db:
            return scope.event(db, kind, uuid4().hex, event if payload is None else payload)[0]

    def rows(self, sql, params=()):
        with self.store.tx(write=False) as db:
            return [dict(row) for row in db.execute(sql, params).fetchall()]

    def run_worker(self, worker=None):
        worker = worker or self.worker
        return [worker.process_task(partition) for partition in worker.discover(50)]

    def entries(self, status="approved"):
        return self.store.list_memory_entries(repository=self.repo, status=status)

    def test_no_task_no_context_owner_and_replay(self):
        self.assertIsNone(self.app.context_store)
        data = dict(EVENT, repository=self.repo, external_id=uuid4().hex, thread_key="web:" + uuid4().hex,
                    text="Always use type hints.")
        _, ack = self.app.inbox.submit_sync(data)
        self.assertIsNone(ack.get("task_id"))
        scheduler = self.app.memory_scheduler
        self.assertEqual(scheduler.status()["source"], "journal")
        result = scheduler.run_once()[0].result(timeout=10)
        self.assertEqual(result["outcomes"], ["published"])
        self.assertFalse(scheduler.run_once())
        self.assertTrue(self.app.inbox.accept(data)["duplicate"])
        self.assertFalse(scheduler.run_once())
        self.assertEqual(len(self.calls), 1)
        entry, = self.entries()
        self.assertEqual(entry["owner_id"], "local-user")
        row, = self.rows("SELECT s.*,e.interaction_id AS evidence FROM memory_log_sources s JOIN memory_evidence e "
                         "ON s.root_id=e.interaction_id WHERE e.entry_id=?", (entry["id"],))
        self.assertNotEqual(row["root_id"], row["interaction_id"])
        self.assertIn(row["interaction_id"], entry["evidence_json"])
        self.assertEqual(self.app.memory.recall(self.repo, "", actor="local-user")["memories"][0]["id"], entry["id"])
        self.assertFalse((self.app.memory.recall(self.repo, "", actor="second") or {}).get("memories"))
        report = admin.compare(self.store, self.cfg)
        self.assertEqual(report["usage"]["publish"]["attempts"], 1)
        self.assertNotIn(data["text"], json.dumps(report))
        self.assertEqual(len(self.calls), 1)

    def test_shadow_does_not_publish_or_advance_active_and_no_feedback(self):
        self.source()
        for kind in ("memory.recalled", "model.succeeded", "watchdog.input", "router.answer",
                     "verification.steps", "tool.failed"):
            self.source(kind=kind)
        shadow = self.worker_for(shadow=True, decide=self.worker.decide)
        self.run_worker(shadow)
        self.assertFalse(self.run_worker(shadow))
        self.assertFalse(self.entries(None))
        self.assertEqual(admin.compare(self.store, self.cfg)["summary"]["added"], 1)
        self.assertEqual(len(self.calls), 1)
        self.run_worker()
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.run_worker())
        self.assertFalse(self.run_worker(shadow))
        report = admin.compare(self.store, self.cfg)
        for mode in ("publish", "shadow"):
            self.assertEqual(report["usage"][mode]["attempts"], 1)
            self.assertEqual(report["usage"][mode]["unknown_usage"], 1)

    def test_unavailable_untrusted_and_revoked_sources(self):
        missing = self.source()
        expired = self.source()
        changed = self.source()
        self.source(actor="v1:service")
        self.source(actor="outsider")
        self.source(text="Always use type hints. password=" + uuid4().hex)
        self.source(text="x" * 9000)
        self.source(kind="tool.succeeded")
        self.source(kind="execution.accepted")
        with self.store.tx() as db:
            db.execute("DELETE FROM interaction_bodies WHERE content_ref=?", ("body:" + missing,))
            db.execute("UPDATE interaction_contents SET expires_at=? WHERE interaction_id=?",
                       (journal.stamp(-5), expired))
            db.execute("UPDATE interaction_bodies SET body='{}' WHERE content_ref=?", ("body:" + changed,))
        self.run_worker()
        self.assertFalse(self.calls)
        self.assertFalse(self.entries(None))
        self.assertFalse(self.run_worker())
        reasons = {x["publish"]["reason"] for x in admin.compare(self.store, self.cfg)["items"]}
        self.assertEqual(reasons, {"missing_or_changed", "expired_or_unavailable", "unauthorized",
                                   "unsafe_or_oversize", "input_limit", "unverified_result"})

    def test_race_only_one_send_and_separate_actors(self):
        self.source()
        self.source(actor="second")
        barrier = Barrier(2)
        worker = self.worker_for(decide=self.worker.decide)
        partition = self.worker.discover(10)[0]

        def run(w):
            barrier.wait(5)
            return w.process_task(partition)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(run, [worker, self.worker]))
        self.assertEqual(sum(x["processed"] for x in results), 1)
        self.assertEqual(len(self.calls), 1)
        self.run_worker()
        self.assertEqual({r["owner_id"] for r in self.entries()}, {"local-user", "second"})
        self.assertTrue(all(len(call["events"]) == 1 for call in self.calls))

    def test_late_completion_and_forgotten_replay(self):
        first = self.source()
        worker = self.worker_for()
        batch = worker._claim(worker.discover(1)[0])
        events, origins = worker._prepare(batch)
        self.source("Always prefer type hints.")
        self.run_worker()
        self.assertEqual(worker._finish(batch, events, origins, {1: dict(proposals({"events": list(events.values())})[0],
                          scope="resident", kind="convention")}, 1), ["stale_or_unversioned"])
        row, = self.entries()
        self.assertEqual(row["content"], "Always prefer type hints.")
        self.app.memory.forget(row["id"])
        self.source("Always keep type hints.")
        self.run_worker()
        self.assertFalse(self.entries())
        self.assertTrue(self.rows("SELECT 1 FROM memory_log_items WHERE root_id=?", (first,)))
        self.assertFalse(self.run_worker())
        self.assertEqual(len(self.entries("forgotten")), 1)
        self.assertNotIn("Always prefer", self.app.memory.read_markdown_memory())

    def test_forgery_and_unsupported_facts_require_review(self):
        self.source()

        def forged(packet):
            return [dict(proposals(packet)[0], owner_id="second")]

        self.assertEqual(self.run_worker(self.worker_for(decide=forged))[0]["outcome"], "invalid_decision")
        self.assertFalse(self.entries(None))
        self.source("Tests passed for type hints.")
        self.run_worker()
        self.assertFalse(self.entries())
        pending, = self.entries("pending_review")
        self.app.memory.approve(pending["id"])
        self.assertEqual(len(self.entries()), 1)

    def test_project_scope_revoked_during_inference_and_before_approval(self):
        project = self.app.projects.create_managed_project(
            repository=self.repo, owner="local-user", source="manual", display_name="fixture")["id"]
        self.source(project=project)
        self.source()
        def propose(packet):
            return [dict(proposals(packet)[0], scope="project")]
        worker = self.worker_for(decide=propose, memory_background_project_id=project)
        self.run_worker(worker)
        pending, = self.entries("pending_review")
        self.source(project=project)
        def revoke(packet):
            with self.store.tx() as db:
                db.execute("DELETE FROM project_access WHERE project_id=?", (project,))
            return propose(packet)
        worker.decide = revoke
        self.assertEqual(self.run_worker(worker)[0]["outcomes"], ["binding_changed"])
        with self.assertRaises(UserError):
            self.app.memory.approve(pending["id"])
        self.assertFalse(self.entries())
        self.assertEqual(len(self.worker.discover(10)), 1)

    def test_expiration_before_commit_and_idempotent_retry(self):
        identity = self.source()
        def expire(packet):
            with self.store.tx() as db:
                db.execute("UPDATE interaction_contents SET expires_at=? WHERE interaction_id=?",
                           (journal.stamp(-5), identity))
            return proposals(packet)
        worker = self.worker_for(decide=expire)
        self.assertEqual(self.run_worker(worker)[0]["outcomes"], ["expired_or_unavailable"])
        self.assertFalse(self.entries(None))
        self.assertFalse(self.run_worker())

    def test_expired_claim_unknown_call_fencing_and_manual_resolution(self):
        self.source()
        w = self.worker
        part = w.discover(1)[0]
        abandoned = w._claim(part)
        def expire(batch):
            with self.store.tx() as db:
                db.execute("UPDATE memory_log_batches SET lease_until=? WHERE batch_id=?", (journal.stamp(-1), batch))
        expire(abandoned)
        self.assertEqual(w.discover(1), [part])
        with self.assertRaises(UserError):
            w._prepare(abandoned)
        batch = w._claim(part)
        events, origins = w._prepare(batch)
        expire(batch)
        self.assertFalse(w.discover(1))
        with self.assertRaises(UserError):
            w._finish(batch, events, origins, {}, 1)
        self.assertEqual(admin.compare(self.store, self.cfg)["review"][0]["reason"], "send_unknown")
        admin.resolve(self.store, self.repo, batch, "confirmed-not-sent")
        with self.assertRaises(UserError):
            admin.resolve(self.store, self.repo, batch, "confirmed-not-sent")
        self.run_worker()
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(w.discover(1))

    def test_unknown_never_automatically_replayed_and_budget_rejection_backs_off(self):
        self.source()
        w = self.worker_for(decide=Mock(side_effect=TimeoutError()))
        self.assertEqual(self.run_worker(w)[0]["outcome"], "send_unknown")
        self.assertFalse(self.run_worker(w))
        batch = admin.compare(self.store, self.cfg)["review"][0]["batch_id"]
        admin.resolve(self.store, self.repo, batch, "close")
        self.assertFalse(self.run_worker(w))
        self.source()
        w.decide = Mock(side_effect=BudgetExceeded("limited"))
        self.assertEqual(self.run_worker(w)[0]["outcome"], "not_sent")
        self.assertFalse(self.run_worker(w))
        self.assertEqual(w.decide.call_count, 1)

    def test_rollback_is_atomic_after_send_and_no_blind_replay(self):
        self.source()
        with patch("super_agent.runtime.journal_memory._mark", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                self.run_worker()
        self.assertFalse(self.entries(None))
        self.assertFalse(self.run_worker())
        self.assertEqual(len(self.calls), 1)
        with self.store.tx() as db:
            db.execute("UPDATE memory_log_batches SET lease_until=? WHERE repository=?", (journal.stamp(-1), self.repo))
        self.assertFalse(self.run_worker())
        self.assertTrue(admin.compare(self.store, self.cfg)["review"])

    def test_explicit_handover_and_drain(self):
        self.source()
        admin.switch(self.store, self.repo, "context", 1)
        self.assertFalse(self.run_worker())
        with self.assertRaises(UserError):
            admin.switch(self.store, self.repo, "journal", 1)
        with self.store.tx(write=False) as db:
            before = admin.inventory(db, self.repo)
        result = admin.switch(self.store, self.repo, "journal", 2)
        self.assertEqual(before["entries_digest"], result["entries_digest"])
        part = self.worker.discover(1)[0]
        self.worker._claim(part)
        with self.assertRaises(UserError):
            admin.switch(self.store, self.repo, "paused", 3)
        with self.store.tx() as db:
            db.execute("UPDATE memory_log_batches SET lease_until=? WHERE repository=?", (journal.stamp(-1), self.repo))
        admin.switch(self.store, self.repo, "paused", 3)
        self.assertFalse(self.run_worker())
        admin.switch(self.store, self.repo, "journal", 4)
        self.run_worker()
        self.assertEqual(len(self.entries()), 1)
        with self.assertRaises(UserError):
            admin.switch(self.store, self.repo, "context", 5)

    def test_old_trial_and_archived_context_hand_over_same_original(self):
        task = uuid4().hex
        bind_task(self.store, task, repo=self.repo, actor="local-user", project=None)
        scope = journal.Scope(self.store, task, "manual", self.repo, "local-user", task=task)
        text = "Always use type hints."
        with self.store.tx() as db:
            origin, _ = scope.event(db, "router.input", task, dict(EVENT, repository=self.repo, text=text))
        context = ContextStore(self.store)
        info = ContextMemory(context, ContextSettings(enabled=True)).save(
            task, info_type="user_context", content=text, source_step="instruction", content_ref="user_prompt")
        context.append_memory_event(task, "first", info_id=info["id"], kind="user_context")
        admin.switch(self.store, self.repo, "context", 1)
        old = MemoryExtractionWorker(
            MemoryService(self.store, self.cfg, self.folder, context_store=context),
            worker_id="old", dry_run=True, managed=True, decide=lambda _: [
                dict(kind="convention", scope="resident", memory_key="style", title="type hints",
                     source_event_seq=1, content=text)])
        self.assertEqual(old.process_task(task)["outcome"], "candidate")
        with self.store.tx() as db:
            db.execute("UPDATE ctx_info SET content='',summary='',status='archived' WHERE object_id=?", (info["id"],))
        self.run_worker(self.worker_for(shadow=True))
        report = admin.compare(self.store, self.cfg)
        self.assertEqual(report["summary"]["matched"], 1)
        self.assertEqual(report["items"][0]["root_id"], origin)
        self.assertFalse(self.entries(None))
        admin.switch(self.store, self.repo, "journal", 2)
        self.assertFalse(old.enabled())
        self.run_worker()
        self.assertEqual(self.entries()[0]["content"], text)
        self.assertEqual(len(self.calls), 1)

    def test_handover_never_repeats_finished_or_uncertain_legacy_work(self):
        admin.switch(self.store, self.repo, "context", 1)
        context = ContextStore(self.store)
        service = MemoryService(self.store, self.cfg, self.folder, context_store=context)
        worker = MemoryExtractionWorker(service, worker_id="legacy", managed=True, decide=lambda packet: [])
        for done in (True, False):
            task = uuid4().hex
            bind_task(self.store, task, repo=self.repo, actor="local-user", project=None)
            scope = journal.Scope(self.store, task, "manual", self.repo, "local-user", task=task)
            text = "Always use type hints."
            with self.store.tx() as db:
                scope.event(db, "router.input", task, dict(EVENT, repository=self.repo, text=text))
            info = ContextMemory(context, ContextSettings(enabled=True)).save(
                task, info_type="user_context", content=text, source_step="instruction", content_ref="user_prompt")
            context.append_memory_event(task, "input", info_id=info["id"], kind="user_context")
            if done:
                self.assertEqual(worker.process_task(task)["processed"], 1)
            else:
                service.prepare_context_batch(task_id=task, worker_id="stale", limit=1, lease_seconds=60,
                                              exclusive=True)
                with self.assertRaises(UserError):
                    admin.switch(self.store, self.repo, "journal", 2)
                with self.store.tx() as db:
                    db.execute("UPDATE ctx_memory_progress SET lease_until=? WHERE task_id=?", (journal.stamp(-1), task))
        admin.switch(self.store, self.repo, "journal", 2)
        self.assertFalse(worker.enabled())
        self.run_worker()
        report = admin.compare(self.store, self.cfg)
        self.assertEqual({item["publish"]["reason"] for item in report["items"]},
                         {"previously_consumed", "legacy_call_unresolved"})
        self.assertFalse(self.calls)
        self.assertFalse(self.run_worker())

    def test_offline_cli_does_not_call_model_or_print_bodies(self):
        self.source()
        cfg = self.folder / "settings.json"
        cfg.write_text(json.dumps({"repository": self.repo}), encoding="utf-8")
        for args in (["inventory"], ["compare", "--since", "2025-12-01T08:00:00+08:00"]):
            with patch.object(admin, "os") as environment, patch("builtins.print") as output:
                environment.environ = {"SUPER_AGENT_DATABASE_URL": self.dsn}
                admin.main(["--state-dir", str(self.folder), "--config", str(cfg), *args])
            report = json.loads(output.call_args.args[0])
            self.assertEqual(report["policy"], feed.POLICY)
            self.assertNotIn("type hints", str(report))
        self.assertFalse(self.calls)

    def test_history_mapping_keeps_admission_version_and_done_items(self):
        data = dict(EVENT, repository=self.repo, external_id=uuid4().hex, thread_key="web:" + uuid4().hex,
                    text="Always use type hints.")
        self.app.inbox.submit_sync(data)
        root = admin.compare(self.store, self.cfg)["items"][0]["root_id"]
        with self.store.tx() as db:
            db.execute("DELETE FROM memory_log_sources WHERE root_id=?", (root,))
        self.assertEqual(len(admin.compare(self.store, self.cfg)["unmapped_inputs"]), 1)
        for count in (1, 0):
            self.assertEqual(admin.map_history(self.store, self.repo, journal.stamp(-60), 1)["mapped"], count)
        self.run_worker()
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(len(self.calls), 1)

    def test_recall_records_original_revision_and_stale_handoff_is_filtered(self):
        origin = self.source()
        self.run_worker()
        entry, = self.entries()
        user = journal.Scope(self.store, uuid4().hex, "manual", self.repo, "local-user")
        with journal.bind(user):
            self.app.memory.recall(self.repo, "", actor="local-user", route_event_id="route")
        edge, = self.rows("SELECT r.* FROM event_relations r JOIN interaction_events e "
                          "ON e.interaction_id=r.origin_id WHERE e.kind='memory.recalled' AND r.target_id=?", (origin,))
        self.assertEqual(edge["fragment"], entry["id"] + ":1")
        MemoryService(self.store, self.cfg, self.folder).forget(entry["id"])
        packet = self.app.memory.recall(self.repo, "", actor="local-user", claim_event_id="route")
        self.assertFalse((packet or {}).get("memories"))
        shadow = self.worker_for(shadow=True, decide=self.worker.decide, policy="new")
        self.run_worker(shadow)
        self.assertFalse(self.run_worker(shadow))
        self.assertEqual(len(self.calls), 1)

    def test_review_requires_unchanged_proposal_and_held_send_cannot_be_replayed(self):
        self.source("Tests passed for type hints.")
        self.run_worker()
        entry, = self.entries("pending_review")
        with self.store.tx() as db:
            db.execute("UPDATE memory_entries SET content='changed' WHERE id=?", (entry["id"],))
        with self.assertRaises(UserError):
            self.app.memory.approve(entry["id"])
        self.gateway.complete_text.side_effect = lambda *a, **kw: "bad reply"
        self.source()
        self.run_worker()
        batch = admin.compare(self.store, self.cfg)["review"][0]["batch_id"]
        with self.assertRaises(UserError):
            admin.resolve(self.store, self.repo, batch, "confirmed-not-sent")
        admin.resolve(self.store, self.repo, batch, "close")
        self.assertFalse(self.run_worker())

    def test_shadow_budget_and_byte_limits(self):
        self.source("x" * 6900)
        self.source("y" * 6900)
        self.source("\\" * 6800)
        decide = Mock(return_value=[])
        worker = self.worker_for(shadow=True, decide=decide, memory_shadow_daily_calls=1)
        self.run_worker(worker)
        self.run_worker(worker)
        self.assertFalse(self.run_worker(worker))
        self.assertEqual(decide.call_count, 1)
        reasons = {item["shadow"]["reason"] for item in admin.compare(self.store, self.cfg)["items"]}
        self.assertEqual(reasons, {"input_limit", "shadow_limit", "no_candidate"})

    def test_markdown_repair_does_not_reinvoke_model(self):
        project = self.app.projects.create_managed_project(
            repository=self.repo, owner="local-user", source="manual", display_name="fixture")["id"]
        self.source(project=project)
        decide = Mock(side_effect=lambda packet: [dict(proposals(packet)[0], scope="project")])
        worker = self.worker_for(decide=decide, memory_auto_publish_scopes=("project",))
        with patch.object(worker.memory, "sync_markdown_file", side_effect=OSError):
            self.assertEqual(self.run_worker(worker)[0]["outcomes"], ["published"])
        self.assertFalse(self.run_worker(worker))
        self.assertEqual(decide.call_count, 1)
        path = worker.memory._project_memory_file(project, "local-user")
        self.assertIn("type hints", path.read_text(encoding="utf-8"))

    def test_verified_snapshot_excludes_model_claim(self):
        task = uuid4().hex
        bind_task(self.store, task, repo=self.repo, actor="local-user", project=None)
        snapshot = uuid4().hex * 2
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='accepted' WHERE id=?", (task,))
            db.execute("INSERT INTO threads(id,title,status,created_at,updated_at) VALUES(?,'test','open',?,?)",
                       (task, journal.stamp(0), journal.stamp(0)))
            db.execute("INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,'accepted',?,?)",
                       (task, task, journal.stamp(0), journal.stamp(0)))
            db.execute("INSERT INTO artifacts(id,ticket_id,sha256,kind,uri,created_at) VALUES(?,?,?,'workspace-snapshot',?,?)",
                       (uuid4().hex, task, snapshot, "test", journal.stamp(0)))
        self.source(kind="execution.accepted", task=task,
                    payload={"result": {"snapshot_sha256": snapshot, "summary": "not evidence"}})
        self.run_worker()
        self.assertIn(snapshot, str(self.calls))
        self.assertNotIn("not evidence", str(self.calls))
        self.assertFalse(self.entries())


class SQLiteJournalMemory(Contract, unittest.TestCase):
    pass


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_JOURNAL_MEMORY_DSN"), "requires a dedicated empty *_test database")
class PostgresJournalMemory(Contract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = os.environ["SUPER_AGENT_TEST_JOURNAL_MEMORY_DSN"]
        with psycopg.connect(cls.dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing non-test or non-empty database")
