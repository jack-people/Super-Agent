"""Independent process roles, using only loopback and explicitly isolated storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from super_agent.bootstrap.api import ApiRuntime
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import DatabaseUnavailable, UserError
from super_agent.infrastructure import service_accounts, windows_processes
from super_agent.infrastructure.postgres_store import PostgresStore
from tests.p1_test_paths import cleanup_temporary_directory

ROOT = Path(__file__).resolve().parents[1]


def wait_for(check, timeout=20):
    end = monotonic() + timeout
    while monotonic() < end:
        value = check()
        if value:
            return value
        sleep(0.1)
    raise AssertionError("role did not converge before timeout")


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


class Roles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(cleanup_temporary_directory, temp)
        self.state = Path(temp.name)

    def test_closed_owner_stops_commit_even_if_server_still_reports_lock(self):
        from contextlib import nullcontext
        from super_agent.infrastructure.coordinator import Coordinator

        owner = Coordinator.__new__(Coordinator)
        owner.lost, owner.repo, owner.instance, owner.generation = False, "repo", "first", 1
        owner.conn = Mock(closed=False)
        pool, db = Mock(), Mock()
        pool.transaction.return_value = nullcontext(db)
        db.execute.return_value.fetchone.return_value = (1,)
        with self.assertRaises(DatabaseUnavailable):
            with owner.transaction(pool):
                owner.conn.closed = True
        self.assertTrue(owner.lost)

    def test_api_rejects_unprepared_local_storage_without_side_effects(self):
        for value in (None, "", "sqlite:///other"):
            with self.assertRaises(UserError):
                ApiRuntime(self.state, Config(runtime_role="api"), value)
        with self.assertRaises(UserError):
            Application(self.state, Config(runtime_role="api"))
        self.assertFalse(list(self.state.iterdir()))
        for value in (-1, True, "5"):
            with self.assertRaises(UserError):
                Config(api_offline_max_pending=value)
        with self.assertRaises(UserError):
            Config(runtime_role="api", workspace_mode="legacy")
        with self.assertRaises(UserError):
            Config(runtime_role="coordinator", feishu_enabled=True)

    def test_api_rejects_unsafe_listeners_before_connecting(self):
        from super_agent.__main__ import main
        path = self.state / "config.json"
        path.write_text("{}", encoding="utf-8")
        for option in (["--host", "0.0.0.0"], ["--web-backend", "legacy"]):
            with (patch.object(sys, "argv", ["super_agent", "--config", str(path), "--role", "api", *option]),
                  patch("sys.stderr") as stderr, patch.object(PostgresStore, "__init__") as connect,
                  self.assertRaises(SystemExit) as exit_code):
                main()
            self.assertNotEqual(exit_code.exception.code, 0)
            self.assertIn("loopback", str(stderr.write.call_args))
            connect.assert_not_called()

    def test_windows_role_checks_never_replace_a_different_host(self):
        with (patch.object(windows_processes, "listener_pids", return_value={123}) as ports,
              patch.object(windows_processes, "lock_owner", return_value=123) as lock):
            api = Config(runtime_role="api")
            self.assertEqual(windows_processes.startup_owners(self.state, 9090, api),
                             {"host": 123, "feishu": None})
            lock.assert_called_once_with(self.state.resolve() / "api.lock")
            ports.return_value = {124}
            with self.assertRaises(UserError):
                windows_processes.startup_owners(self.state, 9090, api)
            ports.reset_mock()
            coordinator = replace(api, runtime_role="coordinator")
            windows_processes.startup_owners(self.state, 8765, coordinator)
            lock.assert_called_with(self.state.resolve() / "coordinator.lock")
            ports.assert_not_called()

    def test_single_owner_and_no_detached_worker_recovery(self):
        cfg = Config(runtime_role="coordinator", memory_background_enabled=True, workers=1)
        coordinator = Application(self.state, cfg, model_gateway=Mock())
        self.addCleanup(coordinator.close)
        worker = Application(self.state, replace(cfg, runtime_role="worker"), model_gateway=Mock())
        self.addCleanup(worker.close)
        self.assertIsNone(worker.memory_scheduler)
        with (patch.object(worker.engine, "recover", side_effect=AssertionError("global recovery")),
              patch.object(worker.inbox, "start", side_effect=AssertionError("inbox")),
              patch.object(worker.jobs, "recover_interrupted", side_effect=AssertionError("jobs"))):
            worker.start()
            worker.start()
        self.assertEqual(len(worker.workers.threads), 1)
        coordinator.start()
        coordinator.start()
        self.assertTrue(coordinator.memory_scheduler.running)
        self.assertTrue(coordinator.inbox._thread.is_alive())
        self.assertFalse(coordinator.workers.threads)
        rival = Application(self.state, replace(cfg, runtime_role="control-plane"))
        self.addCleanup(rival.close)
        with self.assertRaises(UserError):
            rival.start()
        self.assertTrue(coordinator.inbox._thread.is_alive())
        coordinator.close()
        self.assertFalse(coordinator.inbox._thread.is_alive())
        self.assertFalse(coordinator.memory_scheduler.running)

    def test_partial_start_failure_releases_threads_and_locks(self):
        cfg = Config(runtime_role="coordinator")
        app = Application(self.state, cfg)
        with patch.object(app.watchdog, "start", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                app.start()
        self.assertFalse(app.inbox._thread.is_alive())
        self.assertFalse(app.outbox.thread.is_alive())
        app.close()
        with closing(Application(self.state, cfg)) as next_app:
            next_app.start()


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_ROLES_DSN"), "requires a dedicated empty roles *_test database")
class PostgresRoles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = os.environ["SUPER_AGENT_TEST_ROLES_DSN"]
        with psycopg.connect(cls.dsn) as db:
            if not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM pg_tables WHERE schemaname='public' LIMIT 1").fetchone():
                raise RuntimeError("require dedicated empty test database")
        with TemporaryDirectory() as folder:
            with unittest.TestCase().assertRaises(UserError):
                ApiRuntime(Path(folder), Config(runtime_role="api"), cls.dsn)
            with psycopg.connect(cls.dsn) as db:
                if db.execute("SELECT 1 FROM pg_tables WHERE schemaname='public' LIMIT 1").fetchone():
                    raise AssertionError("standalone API initialized tables")
            path = Path(folder) / "empty.json"
            path.write_text("{}", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", "-m", "super_agent", "--config", str(path), "--initialize-db"],
                cwd=ROOT, env=dict(os.environ, SUPER_AGENT_DATABASE_URL=cls.dsn),
                capture_output=True, timeout=40)
            if result.returncode or b"schema ready" not in result.stdout:
                raise RuntimeError("deployment initialization failed")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)
        client = "app" + uuid4().hex
        self.credential = secrets.token_urlsafe(32)
        self.settings = dict(repository="test/" + client, workers=1, step_delay=0.01, monitor_interval_seconds=1,
                             allowed_actors=["alice", "v1:" + client], api_offline_max_pending=1,
                             managed_workspace_root=str(self.root / "projects"))
        self.config = Config(**self.settings)
        self.path = self.root / "settings.json"
        self.path.write_text(json.dumps(self.settings), encoding="utf-8")
        with closing(Application(self.root / "setup", self.config, self.dsn)) as seed:
            self.project = seed.projects.create_managed_project(
                repository=self.config.repository, owner="alice", source="manual", display_name="test")["id"]
            service_accounts.configure(seed.store, client, self.credential, [self.project], service_accounts.SCOPES,
                                       (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        self.body = {"instruction": "Add reporting tests", "project_id": self.project}

    def spawn(self, role, directory):
        log = self.root / (uuid4().hex + ".txt")
        with log.open("wb") as stdout:
            process = subprocess.Popen(
                [sys.executable, "-u", "-B", "-m", "super_agent", "--role", role, "--port", "0",
                 "--config", str(self.path), "--state-dir", str(self.root / directory)],
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, cwd=ROOT,
                env=dict(os.environ, SUPER_AGENT_DATABASE_URL=self.dsn, SUPER_AGENT_TOKEN="",
                         SUPER_AGENT_WEB_BACKEND="fastapi", PYTHONUTF8="1"),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.addCleanup(stop, process)

        def started():
            self.assertIsNone(process.poll(), f"{role} exited early")
            lines = log.read_text(encoding="utf-8", errors="replace")
            if role == "api":
                match = re.search(r"API v1: http://127\.0\.0\.1:(\d+)/api/v1", lines)
                return match and int(match[1])
            return "role=" + role in lines
        return process, wait_for(started, 35)

    def request(self, port, path, *, key=None, body=None, auth=True, status=200):
        fields = {"Authorization": "Bearer " + self.credential} if auth else {}
        if key:
            fields.update({"Idempotency-Key": key, "Content-Type": "application/json"})
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
            conn.request("POST" if key else "GET", path, json.dumps(body or self.body) if key else None, fields)
            resp = conn.getresponse()
            if status is None:
                self.assertIn(resp.status, (200, 503), path)
            else:
                self.assertEqual(resp.status, status, path)
            if resp.status == 503:
                self.assertTrue(resp.getheader("Retry-After"))
            return json.loads(resp.read())

    def test_no_schema_changes_or_runtime_services_and_query_failure_isolation(self):
        from super_agent.web_api.v1 import make_v1_server
        cfg = replace(self.config, runtime_role="api", memory_background_enabled=True)
        with (patch.object(PostgresStore, "_migrate", side_effect=AssertionError("DDL")),
              patch("super_agent.bootstrap.application.Engine", side_effect=AssertionError("engine")),
              closing(ApiRuntime(self.root / "api", cfg, self.dsn)) as app):
            self.assertFalse(hasattr(app.inbox, "run_once"))
            self.assertFalse(hasattr(app, "workers"))
            self.assertEqual([p.name for p in app.state_dir.iterdir()], ["api.lock"])
            server = make_v1_server(app, 0)
            try:
                server.start()
                port = server.server_port
                self.request(port, "/api/status", status=404)
                self.request(port, "/health/ready?extra=1", auth=False, status=401)
                self.request(port, "/health/read?extra=1", auth=False, status=401)
                self.request(port, "/health/%72eady", auth=False, status=401)
                self.request(port, "/api/v1/tasks", key="first", auth=False, status=401)
                with patch.object(app.store, "monitor_tx", side_effect=DatabaseUnavailable()):
                    self.assertTrue(self.request(port, "/health/live", auth=False)["live"])
                    self.assertEqual(self.request(port, "/health/read", auth=False, status=503), {"ready": False})
                    self.assertFalse(self.request(port, "/health/ready", auth=False, status=503)["ready"])
                self.assertTrue(self.request(port, "/health/ready", auth=False)["ready"])
                marker = app.state_dir / "api.drain"
                marker.touch()
                self.assertTrue(self.request(port, "/health/live", auth=False)["live"])
                for path in ("/health/read", "/health/ready"):
                    self.assertFalse(self.request(port, path, auth=False, status=503)["ready"])
                marker.unlink()
                self.assertEqual(self.request(port, "/health/read", auth=False), {"ready": True})
            finally:
                server.server_close()

    def test_single_coordinator_rejects_rival_and_fences_stale_writes(self):
        cfg = replace(self.config, runtime_role="coordinator")
        with (closing(Application(self.root / "owner", cfg, self.dsn)) as app,
              closing(Application(self.root / "other", cfg, self.dsn)) as other):
            app.start()
            with self.assertRaises(UserError):
                other.start()
            generation = app.store.coordinator.generation
            with self.assertRaises(DatabaseUnavailable):
                with app.store.tx() as db:
                    db.execute("UPDATE projects SET display_name='stale' WHERE id=?", (self.project,))
                    app.store.coordinator.conn.close()
            with self.assertRaises(UserError):
                app.check_running()
        with closing(Application(self.root / "new", cfg, self.dsn)) as app:
            app.start()
            self.assertGreater(app.store.coordinator.generation, generation)
            with app.store.tx(write=False) as db:
                row = db.execute("SELECT display_name FROM projects WHERE id=?", (self.project,)).fetchone()
                self.assertNotEqual(row["display_name"], "stale")

    def test_two_api_processes_and_coordinator_crash_recovery(self):
        a, first = self.spawn("api", "api-a")
        b, second = self.spawn("api", "api-b")
        post = "/api/v1/tasks"

        def health(port, expected=200):
            return self.request(port, "/health/ready", status=expected, auth=False)

        self.assertFalse(health(first)["coordinator"])
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(lambda p: self.request(p, post, key="once", status=202), [first, second] * 3))
        self.assertEqual(len({r["receipt_id"] for r in rows}), 1)
        loc = rows[0]["location"]
        self.assertTrue(health(second, 503)["backlog"])
        self.assertEqual(self.request(second, "/health/read", auth=False), {"ready": True})
        self.request(first, post, key="over-limit", status=503)
        self.request(first, post, key="once", body=dict(self.body, instruction="changed"), status=409)
        self.assertEqual(self.request(second, loc)["status"], "queued")
        stop(a)
        self.assertEqual(self.request(second, post, key="once", status=202)["location"], loc)
        coordinator, _ = self.spawn("coordinator", "control")
        wait_for(lambda: self.request(second, loc).get("task_id"))
        task = post + "/" + self.request(second, loc)["task_id"]
        self.assertEqual(self.request(second, task)["status"], "queued")

        def first_frame(port, cursor=None):
            with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
                headers = {"Authorization": "Bearer " + self.credential}
                if cursor is not None:
                    headers["Last-Event-ID"] = cursor
                conn.request("GET", task + "/stream", headers=headers)
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    name = response.readline().decode().strip()
                    data = json.loads(response.readline()[6:])
                    self.assertEqual(response.readline(), f"id: {data['cursor']}\n".encode())
                    return name, data

        name, snapshot = first_frame(second)
        self.assertEqual((name, snapshot["status"]), ("event: snapshot", "queued"))
        self.assertEqual(set(snapshot), {"task_id", "status", "created_at", "updated_at", "cursor", "reason"})
        wait_for(lambda: health(second, None)["coordinator"])
        stop(coordinator)
        # The server may process the disconnected socket after process.wait().
        wait_for(lambda: not health(second, None)["coordinator"], 10)
        self.assertFalse(health(second, 503)["coordinator"])
        self.assertTrue(self.request(second, "/health/live", auth=False)["live"])
        self.assertEqual(self.request(second, post, key="once")["location"], loc)
        self.assertEqual(self.request(second, task)["status"], "queued")
        self.request(second, post, key="another", status=503)
        job = uuid4().hex
        with closing(PostgresStore(self.dsn, config=self.config, migrate=False)) as store:
            with store.tx(write=False) as db:
                ticket = db.execute("SELECT thread_id FROM tickets WHERE id=?",
                                    (task.rsplit("/", 1)[1],)).fetchone()
            store.upsert_background_job({"id": job, "thread_id": ticket["thread_id"], "status": "running"})
        restarted, other = self.spawn("api", "api-a")
        stop(b)
        self.assertEqual(self.request(other, loc)["status"], "completed")
        self.assertEqual(self.request(other, task)["status"], "queued")
        self.spawn("coordinator", "control")
        wait_for(lambda: health(other, None)["coordinator"])
        self.spawn("worker", "execution")
        wait_for(lambda: self.request(other, task)["status"] == "ready_for_review", 30)
        name, resumed = first_frame(other, snapshot["cursor"])
        self.assertEqual((name, resumed["task_id"], resumed["status"]),
                         ("event: task.status", snapshot["task_id"], "running"))
        self.assertGreater(int(resumed["cursor"]), int(snapshot["cursor"]))
        self.assertEqual(self.request(other, post, key="once")["location"], loc)
        with closing(PostgresStore(self.dsn, config=self.config, migrate=False)) as store:
            self.assertEqual(store.get_background_job(job)["status"], "running")
            with store.tx(write=False) as db:
                for table in ("message_inbox", "tasks", "events"):
                    self.assertEqual(db.execute("SELECT count(*) AS n FROM " + table + " WHERE repository=?",
                                                (self.config.repository,)).fetchone()["n"], 1)
                self.assertEqual(db.execute("SELECT count(*) AS n FROM assignments WHERE ticket_id=?",
                                            (task.rsplit("/", 1)[1],)).fetchone()["n"], 1)
        self.assertIsNone(restarted.poll())
