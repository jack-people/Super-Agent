"""Real loopback v1 requests. Fixtures never use a running service or remote model."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from http.client import HTTPConnection
import os
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from super_agent.application.evaluation import EventDecision
from super_agent.core import Application, Config, UserError
from super_agent.infrastructure import service_accounts as accounts
from super_agent.runtime.workers import execution_state
from super_agent.server import make_server
from super_agent.web_api.v1 import make_v1_server
from tests.p1_test_paths import cleanup_temporary_directory

ROOT = "/api/v1"
POST = ROOT + "/tasks"


class Contract:
    dsn = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(cleanup_temporary_directory, temp)
        self.root = Path(temp.name)
        self.tag = uuid.uuid4().hex
        self.a, self.b = "app" + self.tag, "other" + self.tag
        self.token, self.second, self.marker = [secrets.token_urlsafe(32) for _ in range(3)]
        self.config = Config(repository="example/" + self.tag,
                             allowed_actors=("alice", "v1:" + self.a, "v1:" + self.b))
        self.app = Application(self.root, self.config, database_url=self.dsn)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.project = self.create_project()
        self.grant()
        self.server = make_v1_server(self.app, 0)
        self.addCleanup(self.server.server_close)
        self.server.start()
        self.body = {"project_id": self.project, "instruction": "Add reporting tests"}
        self.key = secrets.token_hex(12)

    def create_project(self):
        return self.app.projects.create_managed_project(
            repository=self.config.repository, owner="alice", source="manual", display_name=uuid.uuid4().hex)["id"]

    def grant(self, scopes=accounts.SCOPES, projects=None):
        accounts.configure(self.store, self.a, self.token, projects or [self.project], scopes, self.expires)

    def request(self, path, data=None, *, token=None, key=None, expect=200, headers=None, server=None):
        fields = {}
        if token is None:
            token = self.token
        if token:
            fields["Authorization"] = "Bearer " + token
        if data is not None:
            fields["Content-Type"] = "application/json"
            if key is None or key:
                fields["Idempotency-Key"] = key or self.key
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode()
        conn = HTTPConnection(*(server or self.server).server_address, timeout=12)
        try:
            conn.request("GET" if data is None else "POST", path, body=data, headers={**fields, **(headers or {})})
            response = conn.getresponse()
            raw = response.read()
            self.assertIn(response.status, expect if isinstance(expect, tuple) else (expect,), path)
            for forbidden in (self.marker, self.token, self.second, self.key):
                self.assertNotIn(forbidden.encode(), raw)
            value = json.loads(raw)
            if not server:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertTrue(response.headers["X-Request-ID"])
                if response.status >= 400:
                    self.assertEqual(set(value), {"code", "message", "request_id", "retryable"})
                    self.assertEqual(value["request_id"], response.headers["X-Request-ID"])
                    self.assertEqual(value["retryable"], response.status in (429, 503))
                    if response.status in (429, 503):
                        self.assertGreaterEqual(int(response.headers["Retry-After"]), 1)
                elif data:
                    self.assertEqual(response.headers["Location"], value["location"])
            return value
        finally:
            conn.close()

    def complete(self, **kwargs):
        admission = self.request(POST, self.body, expect=202, **kwargs)
        for _ in range(120):
            value = self.request(admission["location"])
            if value["status"] not in ("processing", "queued"):
                self.assertEqual(value["status"], "completed")
                return admission, value
            time.sleep(0.04)
        self.fail("Consumer did not finish")

    def test_admission_rotation_task_filter_and_revocation(self):
        with patch.object(self.app.inbox, "wake"):
            with ThreadPoolExecutor(max_workers=6) as pool:
                batch = list(pool.map(lambda _: self.request(POST, self.body, expect=202), range(6)))
            self.assertEqual(len({r["receipt_id"] for r in batch}), 1)
            self.assertEqual(set(batch[0]), {"receipt_id", "location", "status"})
            self.request(POST, dict(self.body, instruction="Different"), expect=409)
            claim = self.app.inbox.repository.claim(batch[0]["receipt_id"])
            self.assertIsNotNone(claim)
            self.app.inbox._dispatch(claim)
        loc = batch[0]["location"]
        data = self.request(loc)
        self.assertEqual(data["decision"], "accepted", data)
        tid = data["task_id"]
        task = POST + "/" + tid
        self.assertEqual(self.request(task)["status"], "queued")
        old, self.token = self.token, secrets.token_urlsafe(32)
        accounts.change_token(self.store, self.a, self.token)
        self.request(loc, token=old, expect=401)
        self.assertEqual(self.request(POST, self.body)["location"], loc)
        with self.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM tasks WHERE actor=?",
                                        ("v1:" + self.a,)).fetchone()["n"], 1)
            row = db.execute("SELECT token_digest FROM api_v1_clients WHERE client_id=?", (self.a,)).fetchone()
            self.assertNotEqual(row["token_digest"], self.token)
            db.execute("UPDATE tasks SET status='ready_for_review',result=?,error=? WHERE id=?",
                       (json.dumps({"stdout": self.marker, "changed_files": [self.marker], "worktree": self.marker}),
                        self.marker, tid))
        summary = self.request(task)
        self.assertEqual(set(summary), {"task_id", "status", "created_at", "updated_at", "summary"})
        self.assertEqual(summary["summary"]["changed_files"], 1)
        accounts.configure(self.store, self.b, self.second, [self.project], accounts.SCOPES, self.expires)
        self.request(loc, token=self.second, expect=404)
        self.request(task, token=self.second, expect=404)
        with patch.object(self.app.inbox, "wake"):
            self.assertNotEqual(self.request(POST, self.body, token=self.second, expect=202)["location"], loc)
        with self.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE principal=?", ("v1:" + self.a,))
        self.request(POST, self.body, expect=404)
        self.request(loc, expect=404)
        self.request(task, expect=404)

    def test_progress_is_scoped_redacted_and_rechecks_revocation(self):
        _, receipt = self.complete()
        task = receipt["task_id"]
        path = POST + "/" + task + "/stream"
        accounts.configure(self.store, self.b, self.second, [self.project], accounts.SCOPES, self.expires)
        self.request(path, token=self.second, expect=404)
        self.request(path, token="", expect=401)
        self.request(path, headers={"Last-Event-ID": "-1"}, expect=422)
        self.request(path + "?cursor=0", expect=422)
        self.grant(scopes=["receipts:read"])
        self.request(path, expect=403)
        self.grant(scopes=["tasks:read"])
        with self.store.tx(write=False) as db:
            thread = db.execute("SELECT thread_id FROM tickets WHERE id=?", (task,)).fetchone()["thread_id"]
        start = self.store.append_realtime_event(thread, "thread.event", "first", {})
        for name, fields in [("job.output", {"task_id": task, "line": self.marker}),
                             ("task.status", {"task_id": uuid.uuid4().hex, "status": "failed"}),
                             ("task.status", {"task_id": task, "status": self.marker})]:
            self.store.append_realtime_event(thread, name, "other", fields)
        seq = self.store.append_realtime_event(thread, "task.status", "other", {
            "task_id": task, "status": "running", "error": self.marker})
        conn = HTTPConnection(*self.server.server_address, timeout=6)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={"Authorization": "Bearer " + self.token, "Last-Event-ID": str(start)})
        response = conn.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.readline(), b"event: task.status\n")
        self.assertEqual(json.loads(response.readline()[6:]),
                         {"task_id": task, "cursor": str(seq), "status": "running"})
        self.assertEqual(response.readline(), f"id: {seq}\n".encode())
        self.assertEqual(response.readline(), b"\n")
        self.assertEqual(self.request(POST + "/" + task)["status"], "queued")
        accounts.change_token(self.store, self.a, secrets.token_urlsafe(32))
        self.app.event_bus.publish(thread, "worker.progress", {"task_id": task})
        self.assertEqual(response.read(), b"")
        self.request(path, expect=401, headers={"Last-Event-ID": str(seq)})

    def test_different_projects_and_stale_binding(self):
        other = self.create_project()
        self.request(POST, dict(self.body, project_id=other), expect=404)
        self.grant(projects=[self.project, other])
        with patch.object(self.app.inbox, "wake"):
            one = self.request(POST, self.body, expect=202)
            two = self.request(POST, dict(self.body, project_id=other), expect=202)
        self.assertNotEqual(one["receipt_id"], two["receipt_id"])
        with self.store.tx() as db:
            db.execute("UPDATE projects SET binding_version=binding_version+1 WHERE id=?", (self.project,))
        self.request(one["location"], expect=404)
        self.request(POST, self.body, expect=404)
        self.assertEqual(self.request(two["location"])["status"], "queued")

    def test_admission_rollback_and_response_loss(self):
        insert = self.app.inbox.insert_service_request

        def abort(db, event):
            insert(db, event)
            raise RuntimeError(self.marker)

        with patch.object(self.app.inbox, "insert_service_request", side_effect=abort):
            self.request(POST, self.body, expect=503)
        with self.store.tx(write=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM message_inbox WHERE actor=?", ("v1:" + self.a,)).fetchone())
        with patch.object(self.app.inbox, "wake", side_effect=RuntimeError(self.marker)):
            self.request(POST, self.body, expect=503)
        with self.store.tx(write=False) as db:
            first = db.execute("SELECT receipt_id FROM api_v1_requests WHERE client_id=?", (self.a,)).fetchone()
        with patch.object(self.app.inbox, "wake"):
            recovered = self.request(POST, self.body, expect=202)
        self.assertEqual(first["receipt_id"], recovered["receipt_id"])


class SQLiteAPI(Contract, unittest.TestCase):
    def test_boundaries_errors_and_openapi(self):
        self.assertIsNone(Config().api_v1_port)
        for invalid in (-1, True, "8766", 65536):
            with self.assertRaises(UserError):
                replace(self.config, api_v1_port=invalid)
        self.request(POST, self.body, token="", expect=401)
        self.request(POST, self.body, token=self.second, expect=401)
        self.request(POST, self.body, key="", expect=422)
        self.request(POST, self.body, key="a"*129, expect=422)
        for data in (b"{", b"[]", b'{"project_id":"a","project_id":"b","instruction":"Add"}',
                     dict(self.body, instruction=1), dict(self.body, instruction="  "),
                     dict(self.body, instruction="\x00"), dict(self.body, instruction="x"*12001)):
            self.request(POST, data, expect=422)
        for key in ("actor", "thread_key", "source", "repository", "path", "executor_provider", "api_key", "choice_id"):
            self.request(POST, {**self.body, key: self.marker}, expect=422)
        self.request(POST, b"x"*65537, expect=413)
        self.request(POST, self.body, headers={"Content-Type": "text/plain"}, expect=422)
        self.request(POST, self.body, headers={"Origin": "https://example.invalid"}, expect=403)
        self.request(POST, self.body, headers={"X-Forwarded-For": "127.0.0.1"}, expect=403)
        self.request(POST + "?token=invalid", self.body, expect=422)
        self.request(ROOT + "/openapi.json", token="", expect=401)
        spec = self.request(ROOT + "/openapi.json")
        stream = POST + "/{task_id}/stream"
        self.assertEqual(set(spec["paths"]), {POST, POST + "/{task_id}", ROOT + "/receipts/{receipt_id}", stream})
        self.assertIn("text/event-stream", spec["paths"][stream]["get"]["responses"]["200"]["content"])
        self.assertEqual(spec["paths"][POST]["post"]["security"], [{"ServiceToken": []}])
        for path in ("/", "/docs", "/openapi.json", "/api/status", "/api/settings/models", "/api/timeline",
                     "/api/threads", POST + "/unknown/stream", POST + "/unknown/delivery"):
            self.request(path, expect=404)
        with self.assertLogs("super_agent.web_api.v1", "INFO") as log:
            with patch("super_agent.application.service_api.submit", side_effect=RuntimeError(self.marker)):
                self.request(POST, dict(self.body, instruction=self.marker), expect=503)
        for value in (self.token, self.marker, self.key):
            self.assertNotIn(value, str(log.output))

    def test_scope_expiry_and_revocation_before_routing(self):
        self.grant(["tasks:submit"])
        with patch.object(self.app.inbox, "wake"):
            loc = self.request(POST, self.body, expect=202)["location"]
        self.request(loc, expect=403)
        self.request(POST + "/" + "0"*32, expect=403)
        self.grant(["receipts:read"])
        self.request(POST, self.body, expect=403)
        self.assertEqual(self.request(loc)["status"], "queued")
        self.assertTrue(self.app.inbox.run_once())
        self.assertEqual(self.request(loc)["status"], "failed")
        with self.store.tx() as db:
            self.assertFalse(db.execute("SELECT 1 FROM events").fetchone())
            db.execute("UPDATE api_v1_clients SET expires_at='2000-01-01' WHERE client_id=?", (self.a,))
        self.request(loc, expect=401)
        self.grant()
        accounts.change_token(self.store, self.a)
        self.request(loc, expect=401)
        self.request(POST, self.body, expect=401)

    def test_control_intents_and_model_proposal_cannot_mutate_prior_task(self):
        _, result = self.complete()
        tid = result["task_id"]
        for text in ("取消所有任务", "暂停任务 " + tid, "继续 " + tid, "确认需求 1", "撤权", "当前进度"):
            self.request(POST, dict(self.body, instruction=text), key="other", expect=403)
        with patch.object(self.app.engine.router, "_evaluate", return_value=EventDecision("cancel", "test", subject=tid)):
            _, value = self.complete(key="model")
            self.assertEqual(value["decision"], "rejected")
        self.assertEqual(self.request(POST + "/" + tid)["status"], "queued")
        self.assertFalse(self.store.db.execute("SELECT 1 FROM task_directives").fetchone())

    def test_result_variants(self):
        for decision, expected, extra in (
                ("answered", "answered", {"final_answer": "ok"}),
                ("clarify", "clarify", {"clarification_prompt": "Which report?"}),
                ("clarify", "pending_approval", {"requirements": {"status": "draft", "plan": {"questions": []}},
                                                  "clarification_prompt": self.marker}),
                ("rejected", "rejected", {})):
            with patch.object(self.app.engine.router, "_evaluate", return_value=EventDecision(decision, self.marker, **extra)):
                _, value = self.complete(key=expected)
            self.assertEqual(value["decision"], expected)
            self.assertNotIn("task_id", value)
            if expected == "pending_approval":
                self.assertEqual(value["next_action"], "manual_intervention")
            if expected == "answered":
                self.assertEqual(value["answer"], "ok")

    def test_sensitive_answer_and_forged_task_association(self):
        answer = "Done. <think>" + self.marker + "</think> /private/" + self.marker + " Cookie: " + self.marker
        with patch.object(self.app.engine.router, "_evaluate",
                          return_value=EventDecision("answered", "test", final_answer=answer)):
            _, value = self.complete(key="answer")
        self.assertIn("Done", value["answer"])
        admission, receipt = self.complete()
        tid = receipt["task_id"]
        with self.store.tx() as db:
            db.execute("UPDATE thread_bindings SET owner='someone' WHERE thread_id="
                       "(SELECT thread_id FROM tickets WHERE id=?)", (tid,))
        self.request(POST + "/" + tid, expect=404)
        self.request(admission["location"], expect=404)
        self.assertIsNone(self.app.engine.claim())

    def test_reserved_names_and_separate_listener(self):
        server = make_server(self.app, 0, self.second, backend="fastapi")
        self.addCleanup(server.server_close)
        server.start()
        headers = {"X-Super-Agent-Token": self.second}
        self.request(POST, self.body, token=self.second, expect=401)
        self.request(POST, self.body, server=server, headers=headers, expect=404)
        event = dict(source="manual", actor="alice", repository=self.config.repository, addressed=True,
                     external_id="ordinary", text="Add tests", kind="issue", thread_key="web:test")
        for key in ("actor", "external_id", "thread_key"):
            self.request("/api/events", {**event, key: "v1:" + self.a}, server=server, headers=headers, expect=400)
        self.assertEqual(self.request("/api/status", server=server)["allowed_actors"], ["alice"])
        self.assertEqual(self.request("/api/events", event, server=server, headers=headers)["decision"], "accepted")

    def test_revoked_after_claim(self):
        _, value = self.complete()
        task = self.app.engine.claim()
        self.assertEqual(task["id"], value["task_id"])
        self.assertIsNotNone(execution_state(self.app.engine, task["id"], task["assignment_id"]))
        accounts.change_token(self.store, self.a)
        self.assertIsNone(execution_state(self.app.engine, task["id"], task["assignment_id"]))
        with patch.object(self.app.workers.executor, "execute") as execute:
            self.app.workers.execute(task)
            execute.assert_not_called()

    def test_revoked_before_claim(self):
        _, value = self.complete()
        accounts.change_token(self.store, self.a)
        self.assertIsNone(self.app.engine.claim())
        self.assertEqual(self.store.task(value["task_id"])["task"]["status"], "failed")
        with self.assertRaises(UserError):
            self.app.engine.retry(value["task_id"])

    def test_inspection_runs_through_worker(self):
        self.body["instruction"] = "Check the report"
        _, value = self.complete()
        with patch.object(self.app.memory, "recall") as recall:
            task = self.app.engine.claim()
            recall.assert_not_called()
        self.assertEqual(task["id"], value["task_id"])
        self.app.workers.execute(task)
        self.assertEqual(self.request(POST + "/" + task["id"])["status"], "inspection_completed")

    def test_provisioning_cli_and_reopen(self):
        from super_agent import v1_admin
        from super_agent.infrastructure.store_factory import create_store
        from super_agent.application import service_api

        args = ["--state-dir", str(self.root)]
        with patch.object(v1_admin, "os", SimpleNamespace(environ={"SUPER_AGENT_V1_PROVISION_TOKEN": self.second})):
            v1_admin.main(args + ["grant", self.b, "--project", self.project, "--expires", self.expires,
                                  "--scope", "tasks:submit", "--scope", "receipts:read"])
            with patch.object(self.app.inbox, "wake"):
                ack = self.request(POST, self.body, token=self.second, expect=202)
            v1_admin.os.environ["SUPER_AGENT_V1_PROVISION_TOKEN"] = self.marker
            v1_admin.main(args + ["rotate", self.b])
            self.request(ack["location"], token=self.second, expect=401)
            reopened = create_store(self.root)
            try:
                state = SimpleNamespace(store=reopened, engine=self.app.engine)
                result = service_api.receipt(state, accounts.fingerprint(self.marker), ack["receipt_id"])
                self.assertEqual(result["status"], "queued")
            finally:
                reopened.close()
            with patch.object(self.app.inbox, "wake"):
                self.assertEqual(self.request(POST, self.body, token=self.marker, expect=202), ack)
            v1_admin.main(args + ["revoke", self.b])
            self.request(ack["location"], token=self.marker, expect=401)

    def test_project_capacity_is_shared_but_reads_and_other_projects_continue(self):
        other = self.create_project()
        accounts.configure(self.store, self.b, self.second, [self.project, other], accounts.SCOPES, self.expires)
        config = replace(self.config, inbox_project_max_pending=1)
        with patch.object(self.app.inbox, "wake"), patch.object(self.app.engine, "config", config):
            first = self.request(POST, self.body, expect=202)
            self.request(POST, self.body, token=self.second, expect=429)
            self.assertEqual(first, self.request(POST, self.body, expect=202))
            self.assertEqual(self.request(first["location"])["status"], "queued")
            self.request(POST, dict(self.body, project_id=other), token=self.second, expect=202)
            self.assertEqual(self.app.traffic.snapshot()["events"]["duplicate_hits"], 1)
        self.assertNotIn(self.project, str(self.app.monitor.snapshot()))

    def test_rate_by_credential_and_project(self):
        self.app.traffic.config = replace(self.config, http_submit_per_minute=1)
        accounts.configure(self.store, self.b, self.second, [self.project], accounts.SCOPES, self.expires)
        with patch.object(self.app.inbox, "wake"):
            first = self.request(POST, self.body, expect=202)
            self.request(POST, self.body, expect=429)
            self.request(POST, self.body, token=self.second, expect=429)
            self.assertEqual(self.request(first["location"])["status"], "queued")
            self.assertFalse(self.app.traffic.active)

    def test_overload_is_retryable(self):
        from super_agent.application import service_api

        entered, release = threading.Event(), threading.Event()
        submit = service_api.submit

        def hold(*args):
            entered.set()
            release.wait(8)
            return submit(*args)

        with patch.object(self.app.inbox, "wake"):
            prior = self.request(POST, self.body, key="previous-" + self.key, expect=202)
        with patch("super_agent.web_api.v1.LIMIT", 1):
            server = make_v1_server(self.app, 0)
            self.addCleanup(server.server_close)
            server.start()
        with patch.object(service_api, "submit", side_effect=hold), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.request, POST, self.body, server=server, expect=202)
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(self.request(POST, self.body, server=server, expect=429)["retryable"])
                self.assertEqual(self.request(prior["location"], server=server)["status"], "queued")
            finally:
                release.set()
            self.assertTrue(first.result()["receipt_id"])

    @unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_V1_MIGRATION_DSN"), "requires an empty v1 *_test target")
    def test_migration_retains_account_grants_and_original_task(self):
        from psycopg.conninfo import conninfo_to_dict
        from scripts.migrate_sqlite_to_postgres import migrate
        from super_agent.application import service_api
        from super_agent.infrastructure.postgres_store import PostgresStore
        dsn = os.environ["SUPER_AGENT_TEST_V1_MIGRATION_DSN"]
        if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
            self.fail("a dedicated *_test target is required")
        ack, receipt = self.complete()
        source = self.root / "offline.sqlite"
        backup = sqlite3.connect(source)
        try:
            with self.store.lock:
                self.store.db.backup(backup)
        finally:
            backup.close()
        counts = migrate(source, dsn, apply=True)["copied"]
        self.assertEqual([counts[k] for k in ("api_v1_requests", "api_v1_clients")], [1, 1])
        migrated = PostgresStore(dsn)
        self.addCleanup(migrated.close)
        state = SimpleNamespace(store=migrated, engine=self.app.engine, inbox=None)
        digest = accounts.fingerprint(self.token)
        self.assertEqual(service_api.receipt(state, digest, ack["receipt_id"]), receipt)
        self.assertEqual(service_api.task(state, digest, receipt["task_id"])["status"], "queued")
        self.assertEqual(service_api.submit(state, digest, self.key, **self.body)[1]["location"], ack["location"])


class ListenerTests(unittest.TestCase):
    def test_cli_uses_one_lifecycle_and_releases_both_ports(self):
        from super_agent import __main__ as cli
        from super_agent.web_api.host import WebServer

        with TemporaryDirectory() as temp:
            path = Path(temp) / "test.json"
            path.write_text('{"runtime_role":"control-plane"}', encoding="utf-8")
            args = ["super_agent", "--config", str(path), "--state-dir", temp,
                    "--port", "0", "--api-v1-port", "0", "--web-backend", "fastapi"]
            signals, ports = {}, []
            runtime = None

            def build(*args, **kwargs):
                nonlocal runtime
                runtime = Application(*args, **kwargs)
                return runtime

            def capture(line, **kwargs):
                if not line.startswith(("API v1: ", "Dashboard (auto-login): ")):
                    return
                port = int(line.split("127.0.0.1:", 1)[1].split("/")[0])
                ports.append(port)
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/")
                    self.assertEqual(conn.getresponse().status, 401 if len(ports) == 1 else 200)
                finally:
                    conn.close()
                if len(ports) == 2:
                    signals[cli.signal.SIGTERM]()

            with (patch.object(cli, "os", SimpleNamespace(name="posix", environ={})),
                  patch.object(cli.sys, "argv", args), patch("builtins.print", side_effect=capture),
                  patch.object(cli, "Application", side_effect=build) as factory,
                  patch.object(cli.signal, "signal", side_effect=signals.__setitem__)):
                cli.main()
            self.assertEqual(factory.call_count, 1)
            self.assertFalse(runtime.inbox._thread.is_alive())
            self.assertEqual(len(set(ports)), 2)
            for port in ports:
                server = WebServer(None, "127.0.0.1", port, secrets.token_hex(24), "")
                server.server_close()


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_POSTGRES_DSN"), "requires an isolated PostgreSQL *_test database")
class PostgresAPI(Contract, unittest.TestCase):
    def setUp(self):
        from psycopg.conninfo import conninfo_to_dict
        self.dsn = os.environ["SUPER_AGENT_TEST_POSTGRES_DSN"]
        if not conninfo_to_dict(self.dsn).get("dbname", "").endswith("_test"):
            self.fail("a dedicated *_test database is required")
        super().setUp()
