"""Durable cursors, loss of wakeups and real HTTP reconnects on isolated stores."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent.application.event_bus import ThreadEventBus
from super_agent.domain.errors import DatabaseUnavailable
from super_agent.infrastructure.sqlite_store import Store
from super_agent.server import make_server
from super_agent.web_api import live
from tests.test_web_compatibility import ServerCase


def frames(raw):
    parsed = []
    for packet in raw.strip().split("\n\n"):
        if not packet or packet.startswith(":"):
            continue
        fields = dict(line.split(": ", 1) for line in packet.splitlines())
        data = json.loads(fields["data"])
        if fields["id"] != data["cursor"]:
            raise AssertionError("SSE and JSON disagree")
        parsed.append((fields["event"], data))
    return parsed


class Recovery(ServerCase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        _, self.thread, self.task = self.submit()
        self.store = self.app.store
        self.path = "/api/threads/" + self.thread + "/stream"

    def get(self, cursor=None, *, query="once=1", server=None, path=None):
        headers = {"X-Super-Agent-Token": self.token}
        if cursor is not None:
            headers["Last-Event-ID"] = str(cursor)
        with closing(HTTPConnection(*(server or self.server).server_address, timeout=6)) as conn:
            conn.request("GET", (path or self.path) + "?" + query, headers=headers)
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
                raw = response.read().decode()
                self.assertNotIn(self.secret, raw)
                return frames(raw)

    def test_resume_across_transports_and_origins_with_filtered_gaps(self):
        legacy = make_server(self.app, 0, self.token, backend="legacy")
        self.addCleanup(legacy.server_close)
        thread = threading.Thread(target=legacy.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(legacy.shutdown)
        _, other, foreign = self.submit("bob")
        name, snap = self.get(server=legacy)[0]
        self.assertEqual((name, snap["reason"]), ("snapshot", "initial"))
        anchor = snap["cursor"]
        self.assertGreater(int(anchor), 0)
        bus = self.app.event_bus
        sub = bus.subscribe(self.thread)
        self.addCleanup(bus.unsubscribe, self.thread, sub)
        first = bus.publish(self.thread, "worker.progress", {"task_id": self.task, "private": self.secret})
        self.assertEqual(sub.get(timeout=2)["seq"], first["seq"])
        unrelated = self.store.append_realtime_event(other, "job.output", "b", {"line": self.secret})
        self.store.append_realtime_event(self.thread, "private", "b", {"line": self.secret})
        self.store.append_realtime_event(self.thread, "task.status", "b", {"task_id": foreign})
        last = self.store.append_realtime_event(self.thread, "task.status", "b",
                                                {"task_id": self.task, "status": "running", "error": self.secret})
        page = self.get(anchor, query="cursor=0&once=yes&max_events=1")
        self.assertEqual([(k, d["seq"]) for k, d in page], [("worker.progress", first["seq"])])
        replay = self.get(query="once=1&cursor=" + page[0][1]["cursor"], server=legacy,
                          path="/api/tasks/" + self.task + "/stream")
        self.assertEqual([(k, d["seq"]) for k, d in replay], [("task.status", last)])
        self.assertEqual(self.get(last), [])
        for stale in (unrelated, last + 1):
            snapshot = self.get(stale)
            self.assertEqual(len(snapshot), 1)
            self.assertEqual(snapshot[0][1]["reason"], "cursor_unavailable")
            self.assertEqual(snapshot[0][1]["cursor"], str(last))
        self.request("/api/threads/" + other + "/stream?once=1&cursor=" + anchor, code=404)

    def test_invalid_cursor_and_mixed_actor(self):
        for bad in ("", "-1", "+3", "01.0", "9" * 20, "9223372036854775808"):
            self.request(self.path + "?once=1", code=400, headers={"Last-Event-ID": bad})
        self.request(self.path + "?once=1&cursor=1&cursor=2", code=400)
        with self.assertRaisesRegex(live.UserError, "ambiguous"):
            live.cursor(["1", "2"])
        position = self.get()[0][1]["cursor"]
        with self.store.tx() as db:
            db.execute("UPDATE events SET payload=? WHERE task_id=?", (json.dumps({"actor": "bob"}), self.task))
        self.request(self.path + "?once=1&cursor=" + position, code=404)

    def test_subscription_gap_queue_overflow_duplicate_wakeup_and_remote_commit(self):
        stream = live.dashboard_stream(self.app, self.thread, {"max_events": ["6"]}, [])
        snap = frames(stream.read())[0][1]
        self.assertEqual(snap["cursor"], str(self.store.latest_realtime_event_seq()))
        bus = self.app.event_bus
        ids = [bus.publish(self.thread, "worker.progress", {"task_id": self.task})["seq"]]
        stream.subscribe()
        self.addCleanup(stream.close)
        for _ in range(4):
            ids.append(bus.publish(self.thread, "worker.progress", {"task_id": self.task})["seq"])
        bus.publish_local(self.thread, "worker.progress", {"task_id": self.task}, ids[0])
        # A second instance commits while no cross-process tailer is present.
        with self.store.tx(write=False) as db:
            path = db.execute("PRAGMA database_list").fetchone()["file"]
        with closing(Store(path)) as other:
            ids.append(other.append_realtime_event(self.thread, "task.status", "b", {"task_id": self.task}))
        observed = []
        while not stream.done:
            self.assertTrue(stream.due())
            observed.append(frames(stream.read())[0][1]["seq"])
        self.assertEqual(observed, ids)
        self.assertEqual(sorted(set(ids)), ids)

    def test_idle_poll_without_bus_wakeup_and_heartbeat_auth(self):
        stream = live.dashboard_stream(self.app, self.thread, {}, [])
        stream.read()
        stream.subscribe()
        self.addCleanup(stream.close)
        with (patch.object(self.store, "database_metrics", return_value={"active": 1, "pool_max": 1}),
              patch.object(self.store, "latest_realtime_event_seq") as probe):
            self.assertIsNone(stream.read())
            probe.assert_not_called()
        self.assertIsNone(stream.read())
        with patch.object(stream.scope, "authorize", wraps=stream.scope.authorize) as authorize:
            self.assertIsNone(stream.read())
            authorize.assert_not_called()
            seq = self.store.append_realtime_event(self.thread, "worker.progress", "remote", {"task_id": self.task})
            stream.next_poll = 0
            self.assertTrue(stream.due())
            self.assertEqual(frames(stream.read())[0][1]["seq"], seq)
            authorize.assert_called_once()
        self.assertIsNone(stream.read())
        with self.store.tx() as db:
            db.execute("UPDATE thread_bindings SET owner='bob' WHERE thread_id=?", (self.thread,))
        with patch.object(live, "HEARTBEAT_SECONDS", 0), self.assertRaises(KeyError):
            stream.read()

    def test_job_commit_snapshot_and_bounded_replay(self):
        bus, jobs = self.app.event_bus, self.app.jobs
        sub = bus.subscribe(self.thread)
        self.addCleanup(bus.unsubscribe, self.thread, sub)
        with patch.object(jobs, "_launch") as launch:
            jobs.start_job(self.thread, notify_thread=False, simulated_steps=2)
        lease = launch.call_args.args[0]
        created = sub.get(timeout=2)
        self.assertEqual(created["type"], "job.started")
        self.assertEqual(created["seq"], self.store.latest_realtime_event_seq())
        jobs.leases.output(lease, "token=" + self.secret, 1)
        _, snap = self.get()[0]
        self.assertEqual(snap["jobs"][0]["output_lines"], ["[redacted]"])
        self.assertEqual(int(snap["cursor"]), sub.get(timeout=2)["seq"])
        jobs.leases.output(lease, "next", 2)
        jobs.leases.finish(lease, "completed")
        stream = live.dashboard_stream(self.app, self.thread, {"once": ["yes"]}, [snap["cursor"]])
        self.assertEqual(frames(stream.read())[0][1]["payload"]["line"], "next")
        late = bus.publish(self.thread, "worker.progress", {"task_id": self.task})
        name, done = frames(stream.read())[0]
        self.assertEqual(name, "job.completed")
        self.assertTrue(stream.done)
        self.assertEqual(self.get(done["cursor"])[0][1]["seq"], late["seq"])

    def test_retention_and_full_purge_rebase_then_resume(self):
        old = self.get()[0][1]["cursor"]
        with self.store.tx() as db:
            for _ in range(2100):
                self.store.write_realtime_event(db, self.thread, "worker.progress", "b", {})
        name, snap = self.get(old)[0]
        self.assertEqual((name, snap["reason"]), ("snapshot", "cursor_unavailable"))
        self.assertEqual(snap["tickets"][0]["id"], self.task)
        seq = self.store.append_realtime_event(self.thread, "task.status", "b", {"task_id": self.task})
        self.assertEqual(self.get(snap["cursor"])[0][1]["seq"], seq)
        with self.store.tx() as db:
            db.execute("DELETE FROM realtime_events")
        self.assertEqual(self.get(seq)[0][1]["cursor"], "0")

    def test_failure_never_invents_cursor_and_access_checked_between_frames(self):
        stream = live.dashboard_stream(self.app, self.thread, {}, [])
        before = frames(stream.read())[0][1]["cursor"]
        stream.subscribe()
        self.addCleanup(stream.close)
        with patch.object(self.store, "append_realtime_event", side_effect=DatabaseUnavailable()):
            self.assertFalse(self.app.event_bus.publish(self.thread, "worker.progress", {}))
        self.assertTrue(stream.due())
        self.assertEqual(frames(stream.read())[0][1]["cursor"], before)
        for _ in range(2):
            self.store.append_realtime_event(self.thread, "task.status", "b", {"task_id": self.task})
        self.assertEqual(frames(stream.read())[0][0], "task.status")
        with self.store.tx() as db:
            db.execute("UPDATE thread_bindings SET owner='bob' WHERE thread_id=?", (self.thread,))
        with self.assertRaises(KeyError):
            stream.read()


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_EVENTS_DSN"), "isolated PostgreSQL event database required")
class PostgresOrdering(unittest.TestCase):
    def test_second_writer_cannot_overtake_uncommitted_id(self):
        from psycopg.conninfo import conninfo_to_dict
        from super_agent.infrastructure.postgres_store import PostgresStore
        dsn = os.environ["SUPER_AGENT_TEST_EVENTS_DSN"]
        self.assertTrue(conninfo_to_dict(dsn).get("dbname", "").endswith("_test"))
        tid = uuid4().hex
        with closing(PostgresStore(dsn)) as one, closing(PostgresStore(dsn)) as two:
            writer = ThreadEventBus(two)
            entered = threading.Event()
            lock = two.lock_event_key

            def attempt(*args):
                entered.set()
                return lock(*args)

            with ThreadPoolExecutor(max_workers=1) as pool, patch.object(two, "lock_event_key", attempt):
                with one.tx() as db:
                    first = one.write_realtime_event(db, tid, "worker.progress", "a", {})
                    pending = pool.submit(writer.publish, tid, "worker.progress")
                    self.assertTrue(entered.wait(3))
                    self.assertFalse(pending.done())
                    self.assertLess(two.latest_realtime_event_seq(), first)
                second = pending.result(timeout=5)["seq"]
            self.assertGreater(second, first)
            with one.tx(write=False) as db:
                head, rows = one.realtime_window(db, tid, first)
                self.assertEqual(head, second)
                self.assertEqual([r["seq"] for r in rows], [second])
                third = two.append_realtime_event(tid, "worker.progress", "b", {})
                self.assertEqual(one.realtime_window(db, tid, second), (second, []))
            self.assertEqual(one.latest_realtime_event_seq(), third)
