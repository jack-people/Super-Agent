"""Many-to-many subscriptions wired into storage, routing and delivery (Phase 6 item 3)."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.engine import Engine
from super_agent.application.evaluation import EvaluationPipeline
from super_agent.application.router import Router
from super_agent.config import Config
from super_agent.infrastructure.sqlite_store import Store


def _event(external_id, text, thread="a", **changes):
    return dict({"source": "feishu", "actor": "feishu:ou_owner", "repository": "example/demo", "text": text,
                 "external_id": str(external_id), "addressed": True, "kind": "issue",
                 "thread_key": "feishu:oc_team:" + thread}, **changes)


class SubscriptionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-subs-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "s.sqlite")
        self.addCleanup(self.store.close)
        self.engine = Engine(self.store, Config(allowed_actors=["feishu:ou_owner"], step_delay=0), evaluator=EvaluationPipeline())
        self.seq = 0

    def send(self, text, thread="a", **changes):
        self.seq += 1
        return self.engine.receive(_event(self.seq, text, thread, **changes))

    def _add_event(self, thread_id, decision, task_id, external):
        """Insert a routed event directly to model a Thread this Router would not produce itself."""
        self.seq += 1
        with self.store.tx() as db:
            stamp = "2026-12-14T10:00:00.000+00:00"
            db.execute("INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?)",
                       (f"ev-{external}", "manual", external, "example/demo", json.dumps({"text": external}),
                        decision, "seeded", task_id, stamp))
            db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) VALUES(?,?,?,?)",
                       (thread_id, f"ev-{external}", "issue", stamp))

    def test_assignment_subscribes_to_several_threads_with_independent_cursors(self):
        first = self.send("开发象棋", "a")
        other = self.send("象棋规则是什么", "b")
        aid = self.engine.claim()["assignment_id"]
        thread_b = other["thread_id"]
        with self.store.tx() as db:
            self.store.subscribe(db, aid, thread_b)

        self._add_event(first["thread_id"], "continued", first["task_id"], "in-a")
        self._add_event(thread_b, "continued", first["task_id"], "in-b-target")
        self._add_event(thread_b, "answered", None, "in-b-observation")
        self._add_event(thread_b, "continued", "some-other-task", "in-b-other-write")

        delivered = self.store.poll_assignment_events(aid)
        self.assertEqual([ev["id"] for ev in delivered], ["ev-in-a", "ev-in-b-target"])
        # Cursors advanced per subscription: nothing is delivered twice.
        self.assertEqual(self.store.poll_assignment_events(aid), [])
        self._add_event(thread_b, "continued", first["task_id"], "in-b-later")
        self.assertEqual([ev["id"] for ev in self.store.poll_assignment_events(aid)], ["ev-in-b-later"])

    def test_unsubscribe_stops_one_thread_and_keeps_the_other(self):
        first = self.send("开发象棋", "a")
        aid = self.engine.claim()["assignment_id"]
        other = self.send("象棋规则是什么", "b")
        with self.store.tx() as db:
            self.store.subscribe(db, aid, other["thread_id"])
        self.assertEqual(self.store.unsubscribe(aid, other["thread_id"]), 1)
        self._add_event(other["thread_id"], "continued", first["task_id"], "after-unsub")
        self._add_event(first["thread_id"], "continued", first["task_id"], "own-thread")
        self.assertEqual([ev["id"] for ev in self.store.poll_assignment_events(aid)], ["ev-own-thread"])
        self.assertEqual(self.store.unsubscribe(aid), 1)
        self.assertEqual(self.store.unsubscribe(aid), 0)

    def test_subscribe_is_idempotent_and_reactivates_a_closed_row(self):
        first = self.send("开发象棋", "a")
        aid = self.engine.claim()["assignment_id"]
        with self.store.tx() as db:
            one = self.store.subscribe(db, aid, first["thread_id"])
            two = self.store.subscribe(db, aid, first["thread_id"])
        self.assertEqual(one, two)
        self.assertEqual(self.store.unsubscribe(aid, first["thread_id"]), 1)
        with self.store.tx() as db:
            again = self.store.subscribe(db, aid, first["thread_id"])
        self.assertEqual(again, one)
        with self.store.tx(write=False) as db:
            rows = db.execute("SELECT status FROM subscriptions WHERE assignment_id=?", (aid,)).fetchall()
        self.assertEqual([r["status"] for r in rows], ["active"])

    def test_stale_subscriptions_are_expired(self):
        first = self.send("开发象棋", "a")
        aid = self.engine.claim()["assignment_id"]
        self.engine.finish_managed(first["task_id"], "ready_for_review", result=json.dumps({"summary": "done"}))
        with self.store.tx() as db:
            # Simulate a crash between "assignment finished" and "subscription closed".
            db.execute("UPDATE subscriptions SET status='active' WHERE assignment_id=?", (aid,))
        self.assertGreaterEqual(self.store.expire_stale_subscriptions(), 1)
        with self.store.tx(write=False) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM subscriptions WHERE status='active'").fetchone())
        self.assertEqual(self.store.expire_stale_subscriptions(), 0)


class LegacySchemaMigrationTests(unittest.TestCase):
    def test_legacy_single_thread_table_is_rebuilt_with_rows_and_cursors(self):
        tmp = TemporaryDirectory(prefix="sa-legacy-")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "legacy.sqlite"
        legacy = sqlite3.connect(path)
        legacy.executescript(
            "CREATE TABLE threads(id TEXT PRIMARY KEY, external_key TEXT UNIQUE, title TEXT NOT NULL, status TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
            "CREATE TABLE assignments(id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, executor_type TEXT NOT NULL, worker_id TEXT NOT NULL, "
            "session_id TEXT, status TEXT NOT NULL, attempt_no INTEGER NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, "
            "ended_at TEXT, error TEXT, created_at TEXT NOT NULL);"
            "CREATE TABLE subscriptions(id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id), "
            "assignment_id TEXT NOT NULL REFERENCES assignments(id), event_filter TEXT NOT NULL, status TEXT NOT NULL, "
            "last_event_seq INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, UNIQUE(assignment_id));"
            "INSERT INTO threads VALUES('thread-1','k1','t','active','2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00');"
            "INSERT INTO threads VALUES('thread-2','k2','t2','active','2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00');"
            "INSERT INTO assignments VALUES('asg-1','ticket-1','simulation','w',NULL,'interrupted',1,"
            "'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',NULL,'2026-12-01T00:00:00+00:00');"
            "INSERT INTO subscriptions VALUES('sub-1','thread-1','asg-1','*','active',17,'2026-12-01T00:00:00+00:00');"
            "INSERT INTO subscriptions VALUES('orphan','thread-1','missing-assignment','*','active',3,'2026-12-01T00:00:00+00:00');"
        )
        legacy.close()

        store = Store(path)
        self.addCleanup(store.close)
        with store.tx() as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id='sub-1'").fetchone()
            self.assertEqual((row["thread_id"], row["assignment_id"], row["last_event_seq"], row["status"]),
                             ("thread-1", "asg-1", 17, "active"))
            # The same assignment may now follow a second Thread ...
            db.execute("INSERT INTO subscriptions(id,thread_id,assignment_id,event_filter,status,last_event_seq,created_at) "
                       "VALUES('sub-2','thread-2','asg-1','*','active',0,'2026-12-14T00:00:00+00:00')")
            # ... but never the same Thread twice.
            with self.assertRaises(Exception):
                db.execute("INSERT INTO subscriptions(id,thread_id,assignment_id,event_filter,status,last_event_seq,created_at) "
                           "VALUES('sub-3','thread-2','asg-1','*','active',0,'2026-12-14T00:00:00+00:00')")
        with store.tx(write=False) as db:
            # The orphan row could never be delivered; it was dropped instead of blocking startup.
            self.assertIsNone(db.execute("SELECT 1 FROM subscriptions WHERE id='orphan'").fetchone())
        # Re-opening is a no-op.
        store.close()
        again = Store(path)
        self.addCleanup(again.close)
        with again.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM subscriptions").fetchone()["n"], 2)


class RouterSingleTargetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-route-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "s.sqlite")
        self.addCleanup(self.store.close)
        self.config = Config(allowed_actors=["feishu:ou_owner", "alice"], github_identities={"feishu:ou_owner": "alice"}, step_delay=0)
        self.engine = Engine(self.store, self.config, evaluator=EvaluationPipeline())
        self.seq = 0

    def send(self, text, thread="a", **changes):
        self.seq += 1
        return self.engine.receive(_event(self.seq, text, thread, **changes))

    def _event_id(self, external_id, source="feishu"):
        with self.store.tx(write=False) as db:
            return db.execute("SELECT id FROM events WHERE source=? AND external_id=? LIMIT 1", (source, str(external_id))).fetchone()["id"]

    def test_write_instruction_reaches_exactly_one_of_several_running_workers(self):
        first = self.send("开发象棋", "a")
        second = self.send("开发棋盘", "b")
        # Establish the fixture's ordering even when both inserts share a millisecond.
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET created_at=? WHERE id=?", ("2000-01-01T00:00:00.000+00:00", first["task_id"]))
        older = self.engine.claim(worker_id="w-old")
        newer = self.engine.claim(worker_id="w-new")
        self.assertEqual((older["id"], newer["id"]), (first["task_id"], second["task_id"]))
        # Model two Workers working in the same Thread (e.g. after an explicit merge).
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET created_at=? WHERE id=?",
                       ("2000-01-01T00:00:00.000+00:00", older["assignment_id"]))
            db.execute("UPDATE tickets SET thread_id=? WHERE id=?", (first["thread_id"], second["task_id"]))
            db.execute("UPDATE subscriptions SET thread_id=? WHERE assignment_id=?", (first["thread_id"], newer["assignment_id"]))

        # The actor's focused task in this Thread receives the write; the other Worker gets nothing.
        focused = self.send("补充：棋盘要显示坐标", "a")
        self.assertEqual(focused["decision"], "continued")
        self.assertEqual(focused["task_id"], first["task_id"])
        delivered = self.store.poll_assignment_events(older["assignment_id"])
        self.assertEqual([ev["id"] for ev in delivered], [self._event_id(self.seq)])
        self.assertEqual(self.store.poll_assignment_events(newer["assignment_id"]), [])
        self.assertEqual(self.store.poll_assignment_events(older["assignment_id"]), [])

        # Without a focus both subscriptions are candidates: still exactly one target, now made visible.
        with self.store.tx() as db:
            db.execute("DELETE FROM work_focus WHERE thread_id=?", (first["thread_id"],))
        ambiguous = self.send("补充：棋盘要显示坐标", "a")
        self.assertEqual(ambiguous["decision"], "continued")
        self.assertIn("2 active subscriptions, latest selected", ambiguous["reason"])
        self.assertEqual(ambiguous["task_id"], second["task_id"])
        self.assertEqual([ev["id"] for ev in self.store.poll_assignment_events(newer["assignment_id"])], [self._event_id(self.seq)])
        self.assertEqual(self.store.poll_assignment_events(older["assignment_id"]), [])
        self.assertEqual(self.store.poll_assignment_events(newer["assignment_id"]), [])

    def test_ci_from_a_mapped_identity_is_routed_and_from_an_unmapped_one_is_not(self):
        first = self.send("开发棋盘", "a")
        aid = self.engine.claim()["assignment_id"]
        mapped = self.send("checks failed", "a", source="github", actor="alice", kind="ci")
        self.assertEqual((mapped["decision"], mapped["task_id"]), ("continued", first["task_id"]))
        unmapped = self.send("checks failed", "a", source="github", actor="stranger", kind="ci")
        self.assertNotEqual((unmapped["decision"], unmapped.get("task_id")), ("continued", first["task_id"]))
        # Only the mapped CI event reached the Worker, exactly once.
        self.assertEqual([ev["id"] for ev in self.store.poll_assignment_events(aid)], [self._event_id(self.seq - 1, "github")])

    def test_mapped_ci_reaches_each_eligible_recipient_independently(self):
        first = self.send("开发棋盘", "a")
        self.send("开发象棋", "b")
        assignments = [self.engine.claim(worker_id=w) for w in ("a", "b")]
        with self.store.tx() as db:
            for task in assignments:
                db.execute("UPDATE tickets SET thread_id=? WHERE id=?", (first["thread_id"], task["id"]))
                db.execute("UPDATE subscriptions SET thread_id=? WHERE assignment_id=?",
                           (first["thread_id"], task["assignment_id"]))
        self.send("checks failed", "a", source="github", actor="alice", kind="ci")
        source = self._event_id(self.seq, "github")
        for task in assignments:
            aid = task["assignment_id"]
            item, = self.store.poll_assignment_events(aid, acknowledge=False)
            self.assertEqual(item["id"], source)
            self.store.ack_assignment_events(aid, item["thread_id"], item["seq"], applied=True)
            with self.store.tx(write=False) as db:
                rows = db.execute("SELECT * FROM task_directives WHERE source_id=? AND applied_at IS NOT NULL",
                                  (source,)).fetchall()
            self.assertEqual(len(rows), assignments.index(task) + 1)

    def test_route_reports_candidate_count(self):
        self.send("开发象棋", "a")
        self.engine.claim(worker_id="w1")
        with self.store.tx(write=False) as db:
            thread = self.engine.router._find_thread(db, "feishu:oc_team:a")
            target, count = self.engine.router._subscription_route(db, thread, _event(99, "继续象棋", "a"))
        self.assertEqual(count, 1)
        self.assertEqual(len(target), 3)


if __name__ == "__main__":
    unittest.main()
