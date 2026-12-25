"""Dashboard settings, usage and deletion against an isolated service."""
import json
import tempfile
import threading
import unittest
import uuid
from http.client import HTTPConnection
from pathlib import Path

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.worker_budget import WorkerBudget, task_token_limit
from super_agent.server import make_server


class SidebarApiTests(unittest.TestCase):
    def test_invalid_override_does_not_silently_disable_the_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app = Application(root, Config(executor_task_tokens=3000), channels=[])
            try:
                self.assertEqual(app.get_task_token_limit(), 3000)
                (root / "task-token-limit").write_bytes(b"bad value")
                self.assertIsNone(app.get_task_token_limit())
                with self.assertRaises(UserError):
                    task_token_limit(root, 3000)
                app.set_task_token_limit(0)
                self.assertEqual(task_token_limit(root, 3000), 0)
            finally:
                app.close()

    def test_token_limit_authorization_validation_restart_and_usage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = uuid.uuid4().hex
            settings = "/api/settings/tokens"
            for local in (False, True):
                app = Application(root, Config(local_dashboard_access=local), channels=[])
                server = make_server(app, 0, token)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()

                def request(path, body=None, auth=False):
                    conn = HTTPConnection(*server.server_address, timeout=5)
                    try:
                        headers = {"Content-Type": "application/json"}
                        if auth:
                            headers["X-Super-Agent-Token"] = token
                        if body is None:
                            conn.request("GET", path, headers=headers)
                        else:
                            conn.request("POST", path, json.dumps(body), headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

                try:
                    endpoint = "/api/settings/models"
                    if not local:
                        self.assertEqual(request(endpoint)[0], 401)
                        self.assertEqual(request(endpoint, {"roles": {}})[0], 401)
                        models = request(endpoint, auth=True)[1]
                        self.assertEqual(models["roles"]["executor"]["provider"], "deepseek")
                        self.assertNotIn("endpoint", json.dumps(models))
                        self.assertNotIn("api_key", json.dumps(models))
                        library_url = "/api/settings/model-library"
                        custom = dict(name="Local", model="local:one", kind="api",
                                      base_url="http://127.0.0.1:11434/v1")
                        for action in ("discover", "verify", "save", "remove"):
                            self.assertEqual(request(library_url, dict(action=action, profile=custom))[0], 401)
                        status, updated = request(library_url, dict(action="save", profile=custom), True)
                        self.assertEqual(status, 200)
                        profile = updated["profiles"][0]
                        self.assertFalse(profile["has_key"])
                        self.assertNotIn("slot", profile)
                        self.assertEqual(request(library_url, dict(action="save",
                            profile=dict(custom, command="unsupported")), True)[0], 400)
                        roles = models["roles"]
                        roles["planner"]["deepseek"] = "custom-plan"
                        self.assertEqual(request(endpoint, {"roles": roles}, True)[0], 200)
                        self.assertEqual(request(endpoint, {"roles": {}, "command": "unused"}, True)[0], 400)
                        self.assertEqual(request("/api/status")[1]["executor_task_tokens"], 0)
                        limit = {"executor_task_tokens": 50000}
                        self.assertEqual(request(settings, limit)[0], 401)
                        for bad in (-1, None, False, 3.5, "5000", 2**53):
                            self.assertEqual(request(settings, {"executor_task_tokens": bad}, True)[0], 400)
                        self.assertEqual(request(settings, dict(limit, executor_task_usd=0), True)[0], 400)
                        self.assertEqual(request(settings, limit, True), (200, limit))
                        event = dict(source="manual", actor="local-user", repository="example/demo", kind="issue",
                                     external_id="usage", text="Add dashboard test", addressed=True)
                        tid = app.engine.receive(event)["task_id"]
                        ledger = WorkerBudget(root / "worker-budget.sqlite", tid, app.engine.config)
                        ledger.settle(ledger.reserve(200, 100), dict(prompt_tokens=50, completion_tokens=15))
                    else:
                        self.assertEqual(request(endpoint)[1]["profiles"], [profile])
                        self.assertEqual(request(library_url, dict(action="remove",
                            profile={"id": profile["id"]}))[1]["profiles"], [])
                        self.assertEqual(request(endpoint)[1]["roles"]["planner"]["deepseek"], "custom-plan")
                        self.assertEqual(request(endpoint, {"roles": roles})[0], 200)
                        self.assertEqual(request("/api/status")[1]["executor_task_tokens"], 50000)
                        self.assertEqual(request(settings, {"executor_task_tokens": 0})[0], 200)
                        self.assertEqual(request("/api/status")[1]["executor_task_tokens"], 0)
                    for url in ("/api/sidebar", "/api/tasks", "/api/tasks/" + tid):
                        code, body = request(url)
                        self.assertEqual(code, 200)
                        task = body["task"] if "task" in body else body["tasks"][0]
                        self.assertEqual(task["token_usage"]["total_tokens"], 65)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()
                    app.close()

    def test_delete_requires_auth_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Application(Path(folder), channels=[])
            token = uuid.uuid4().hex
            server = make_server(app, 0, token)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(body=None, auth=False):
                conn = HTTPConnection(*server.server_address, timeout=5)
                try:
                    if body is None:
                        conn.request("GET", "/api/sidebar")
                    else:
                        headers = {"Content-Type": "application/json"}
                        if auth:
                            headers["X-Super-Agent-Token"] = token
                        conn.request("POST", "/api/sidebar/delete", json.dumps(body), headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            try:
                event = dict(source="manual", actor="local-user", repository="example/demo", kind="issue",
                             external_id="demo", thread_key="web:delete", text="请说明", addressed=True)
                tid = app.engine.receive(event)["thread_id"]
                item = {"kind": "thread", "id": tid}
                self.assertEqual(request(item)[0], 401)
                self.assertEqual(request()[1]["threads"][0]["id"], tid)
                self.assertEqual(request(dict(item, kind="bad"), True)[0], 400)
                self.assertEqual(request(dict(item, id="missing"), True)[0], 404)
                self.assertEqual(request(item, True)[0], 200)
                self.assertEqual(request()[1]["threads"], [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                app.close()
            reopened = Application(Path(folder), channels=[])
            try:
                self.assertEqual(reopened.store.threads(sidebar=True), [])
                self.assertEqual(reopened.store.thread(tid)["thread"]["id"], tid)
            finally:
                reopened.close()
