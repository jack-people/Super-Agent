"""Dashboard delivery endpoints with real SQLite, immutable snapshots and a fake offline client."""
import base64
import errno
from contextlib import closing
import io
import json
from http.client import HTTPConnection
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid
import zipfile

from super_agent.application.delivery import DeliveryReview
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.tool_artifacts import ToolArtifacts
from super_agent.server import make_server


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Application(self.root, channels=[])
        self.addCleanup(self.app.close)
        config = Config(executor_mode="opensandbox", workspace_root=str(self.root), executor_command=["python"])
        self.app.engine.config = config
        self.client = Mock()
        self.client.create_sandbox.return_value = "isolated"
        self.app.engine.router.artifacts = ToolArtifacts(self.root, lambda: MockExecutor(self.client, config))
        self.api = self.app.delivery
        self.event = dict(source="manual", external_id="first", repository=config.repository,
                          actor="local-user", addressed=True, kind="issue", text="开发演示应用", thread_key="web:one")
        self.files = {"app/web.py": 'const token = document.createElement("span");',
                      "app/index.html": "<h1>App</h1>", "app/tests/test_ui.py": "pass",
                      "app/other.py": "before", ".env": "hidden", "../escape.py": "hidden",
                      "app/config.local.json": "hidden", "app/unsafe.py": "password = 'placeholder-value'"}
        self.first = self.create("one", self.event)

    def create(self, name, event):
        received = self.app.engine.receive(event)
        ticket = received["task_id"]
        self.assertTrue(ticket)
        files = {k: base64.b64encode(v.encode()).decode() for k, v in self.files.items()}
        digest = self.app.engine.router.artifacts.snapshots._compute_manifest_digest(files, [])
        manifest = dict(ticket_id=ticket, snapshot_id="snap-" + name, sha256=digest, files=files, deleted=[])
        (self.root / ("snap-" + name + ".json")).write_text(json.dumps(manifest), encoding="utf8")
        result = dict(snapshot_id="snap-" + name, snapshot_sha256=digest)
        with self.app.store.tx() as db:
            db.execute("UPDATE tasks SET status='ready_for_review',result=? WHERE id=?", (json.dumps(result), ticket))
            db.execute("UPDATE tickets SET status='ready_for_review' WHERE id=?", (ticket,))
            db.execute("UPDATE threads SET status='awaiting_review' WHERE id=?", (received["thread_id"],))
            db.execute("UPDATE mandates SET permissions_json=? WHERE ticket_id=?",
                       (json.dumps(["workspace.read", "checks.run"]), ticket))
        return ticket, digest

    def call(self, action, target=None, **data):
        ticket, digest = target or self.first
        return self.api.handle(ticket, dict(action=action, digest=digest, **data))

    def test_completion_publishes_only_filtered_files_to_output(self):
        ticket, digest = self.first
        with self.app.store.tx() as db:
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (ticket,))
        result = json.dumps(dict(snapshot_id="snap-one", snapshot_sha256=digest))
        self.app.engine.finish_managed(ticket, "ready_for_review", result=result)
        packages = list((self.root / "out").glob("*/v001-*/delivery.zip"))
        self.assertEqual(len(packages), 1)
        path = packages[0].parent
        self.assertTrue((path / "project/app/web.py").exists())
        self.assertFalse((path / "project/.env").exists())
        self.assertTrue(Path(self.call("export")["path"]).samefile(path))
        with zipfile.ZipFile(packages[0]) as saved, zipfile.ZipFile(io.BytesIO(self.call("zip"))) as downloaded:
            self.assertEqual(saved.namelist(), downloaded.namelist())
            for name in saved.namelist():
                self.assertEqual(saved.read(name), downloaded.read(name))

    @patch("super_agent.application.delivery.time.sleep")
    def test_transient_export_conflict_reuses_the_published_version(self, sleep):
        original = self.api.outputs.publish
        calls = []

        def conflict(*args, **kwargs):
            path = original(*args, **kwargs)
            calls.append(path)
            if len(calls) == 1:
                raise OSError(errno.EBUSY, "busy after rename")
            return path

        with patch.object(self.api.outputs, "publish", side_effect=conflict):
            self.api.publish_ready(self.first[0])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(len(list((self.root / "out").glob("*/v*/delivery.zip"))), 1)
        self.assertEqual(self.app.traffic.events["export_retries"], 1)

    def test_export_retry_rechecks_digest_and_never_runs_with_changed_ownership(self):
        ticket = self.first[0]

        def change():
            with self.app.store.tx() as db:
                db.execute("UPDATE tasks SET result='{}' WHERE id=?", (ticket,))

        with patch.object(self.api.outputs, "publish", side_effect=OSError(errno.EBUSY, "busy")) as publish, \
                patch("super_agent.application.delivery.time.sleep", side_effect=lambda _: change()), \
                self.assertLogs(level="WARNING"):
            self.api.publish_ready(ticket)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(self.app.traffic.events["export_failures"], 1)

    def test_export_retry_limit_and_permanent_error(self):
        for code, calls in ((errno.EBUSY, 3), (errno.ENOSPC, 1)):
            with patch.object(self.api.outputs, "publish", side_effect=OSError(code, "sensitive path")) as publish, \
                    patch("super_agent.application.delivery.time.sleep"), self.assertLogs(level="WARNING") as errors:
                self.api.publish_ready(self.first[0])
            self.assertNotIn("sensitive path", str(errors.output))
            self.assertEqual(publish.call_count, calls)

    def test_authenticated_download_and_listing(self):
        token = uuid.uuid4().hex
        server = make_server(self.app, 0, token)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for auth in (False, True):
            conn = HTTPConnection(*server.server_address, timeout=5)
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["X-Super-Agent-Token"] = token
            conn.request("POST", "/api/tasks/" + self.first[0] + "/delivery",
                         json.dumps({"action": "zip", "digest": self.first[1]}), headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200 if auth else 401)
            if auth:
                self.assertEqual(response.getheader("Content-Type"), "application/zip")
                self.assertEqual(response.getheader("Content-Disposition"), "attachment; filename=delivery.zip")
                self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            raw = response.read()
            conn.close()
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = ["app/index.html", "app/other.py", "app/tests/test_ui.py", "app/web.py"]
            self.assertEqual(archive.namelist(), names)
            self.assertEqual(archive.read("app/web.py").decode(), self.files["app/web.py"])
        for data, status in (({"action": "list"}, 200), ({"action": "file", "path": "app/web.py"}, 200),
                             ({"action": "run", "path": "app/index.html"}, 200),
                             ({"action": "zip", "digest": "0" * 64}, 400),
                             ({"action": "file", "path": "../outside"}, 400)):
            with closing(HTTPConnection(*server.server_address, timeout=5)) as conn:
                conn.request("POST", "/api/tasks/" + self.first[0] + "/delivery",
                             json.dumps({"digest": self.first[1], **data}), headers)
                response = conn.getresponse()
                self.assertEqual(response.status, status)
                value = json.loads(response.read())
                if data["action"] == "run":
                    self.assertEqual(value["entry"], "app/index.html")
                    self.assertIn("assets", value)
                elif status == 400:
                    self.assertEqual(set(value), {"error"})
                elif data["action"] == "list":
                    self.assertEqual([f["name"] for f in value["files"]], names)
                else:
                    self.assertEqual(value["text"], self.files["app/web.py"])
        listing = self.call("list")
        self.assertEqual(listing["excluded"], 4)
        self.assertEqual([f["name"] for f in listing["files"]], names)
        self.assertIn("createElement", self.call("file", path="app/web.py")["text"])
        for path in ("../escape.py", ".env", "app/unsafe.py"):
            with self.assertRaises(UserError):
                self.call("file", path=path)

    def test_diff_accept_and_stale_round(self):
        self.files["app/other.py"] = "after"
        # An explicit target plus an amendment is required for a post-review
        # revision; a bare "继续" is only a local clarification after Stage A/C.
        second = self.create("two", dict(
            self.event, kind="comment", external_id="second",
            text="继续 " + self.first[0] + "，补充界面样式"))
        diff = self.call("diff", second, path="app/other.py")["text"]
        self.assertIn("-before\n+after", diff)
        self.assertIn("继承", [row["kind"] for row in self.call("list", second)["files"]])
        with self.assertRaises(UserError):
            self.call("accept")
        for _ in range(2):
            self.assertEqual(self.call("accept", second)["status"], "accepted")
        detail = self.app.store.task(second[0])
        self.assertEqual(detail["task"]["status"], "accepted")
        self.assertEqual(detail["thread"]["status"], "accepted")
        self.assertEqual(len(self.app.store.tasks()), 2)

    def test_corrupt_snapshot_or_wrong_digest_fails_closed(self):
        with self.assertRaises(UserError):
            self.call("zip", (self.first[0], "wrong"))
        (self.root / "snap-one.json").write_text("{}", encoding="utf8")
        for action in ("run", "accept", "tests", "zip", "file"):
            with self.assertRaises(UserError):
                self.call(action)
        self.client.create_sandbox.assert_not_called()

    def test_preview_assets_are_bound_to_screened_snapshot(self):
        self.files.update({"app/game.js": "draw()", "app/styles.css": "body {display:grid}",
                           "app/level.json": "[1,2]", "app/.local.js": "hidden",
                           "app/unsafe.js": self.files["app/unsafe.py"], "app/fake.png": "not a PNG",
                           "app/large.js": "x" * 256001, "another.html": "other page"})
        target = self.create("second", {**self.event, "external_id": "second", "thread_key": "web:two"})
        page = self.call("run", target, path="app/index.html")
        self.assertEqual(page["entry"], "app/index.html")
        self.assertEqual(set(page["assets"]), {"app/game.js", "app/styles.css", "app/level.json"})
        self.assertEqual(base64.b64decode(page["assets"]["app/game.js"]), b"draw()")
        self.assertEqual(self.call("run", path="app/index.html")["assets"], {})
        with self.assertRaises(UserError):
            self.call("run", target, path="../app/index.html")
        self.client.create_sandbox.assert_not_called()

    def test_checks_and_preview_lifecycle(self):
        self.assertIsNone(self.call("list")["check"])
        self.client.run_command.return_value = dict(exit_code=1, stdout="failed", stderr="one failure")
        self.call("tests")
        self.assertEqual(DeliveryReview(self.app.engine).handle(self.first[0], {
            "action": "list", "digest": self.first[1]})["check"]["exit_code"], 1)
        self.assertEqual(self.client.create_sandbox.call_args.kwargs["network_policy"], "deny_all")
        self.assertEqual(self.client.create_sandbox.call_args.kwargs["env"], {})
        self.client.delete_sandbox.assert_called_once()
        self.assertIn("App", self.call("run", path="app/index.html")["html"])
        self.client.run_command.return_value = dict(exit_code=0, stdout=json.dumps({"status": 200, "body": "ok"}))
        session = self.call("run", path="app/web.py")["session"]
        for path in ("//elsewhere", "http://elsewhere", "/bad\nheader"):
            with self.assertRaises(UserError):
                self.call("request", session=session, method="GET", path=path)
        self.assertEqual(self.call("request", session=session, method="GET", path="/api")["body"], "ok")
        self.call("stop", session=session)
        self.assertEqual(self.client.delete_sandbox.call_count, 2)
        with self.assertRaises(UserError):
            self.call("request", session=session, method="GET", path="/")
        with self.app.store.tx() as db:
            db.execute("UPDATE mandates SET permissions_json=?", (json.dumps(["workspace.read"]),))
        with self.assertRaises(UserError):
            self.call("tests")
        self.assertFalse(self.call("list")["runnable"])

    def test_console_is_bounded_and_only_runs_listed_entries(self):
        with self.assertRaises(UserError):
            self.call("console", path="../escape.py")
        with self.assertRaises(UserError):
            self.call("console", path="app/web.py", stdin="a" * 513)
        self.client.create_sandbox.assert_not_called()
        self.client.run_command.return_value = dict(exit_code=0, stdout="hello", stderr="")
        self.assertEqual(self.call("console", path="app/web.py")["output"].strip(), "hello")
        self.client.delete_sandbox.assert_called_once()

    def test_direct_model_executor_can_run_tests_and_preview_in_sandbox(self):
        class DirectModelMockExecutor(MockExecutor):
            name = "direct_model"

        config = Config(
            executor_mode="direct_model", workspace_root=str(self.root), executor_command=["python"],
            evaluator_provider="openai_compatible", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="deepseek-v4-flash", executor_model="deepseek-v4-pro",
            evaluator_api_key_env="SA_TEST_UNUSED_KEY", opensandbox_domain="http://127.0.0.1:8080",
            opensandbox_image="python:3.12-slim",
        )
        self.app.engine.config = config
        self.app.engine.router.artifacts = ToolArtifacts(
            self.root, lambda: DirectModelMockExecutor(self.client, config))
        self.client.run_command.return_value = dict(exit_code=0, stdout="Ran 1 test in 0s\nOK", stderr="")
        result = self.call("tests")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.client.create_sandbox.call_args.kwargs["network_policy"], "deny_all")
        self.client.delete_sandbox.assert_called_once()
        self.client.run_command.return_value = dict(exit_code=0, stdout=json.dumps({"status": 200, "body": "ok"}))
        session = self.call("run", path="app/web.py")["session"]
        self.assertEqual(self.call("request", session=session, method="GET", path="/api")["body"], "ok")
        self.call("stop", session=session)


class MockExecutor:
    name = "opensandbox"

    def __init__(self, client, config):
        self.client, self.config = client, config
