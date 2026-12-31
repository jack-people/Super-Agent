"""Real loopback HTTP checks. Each adapter gets its own state and consumers."""
import base64
from dataclasses import replace
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from super_agent.core import Application, Config, UserError
from super_agent.server import make_server, web_backend
from super_agent.web_api.access import PREVIEW_HEADERS, SECURITY_HEADERS
from super_agent.web_api.asgi import create_app

EVENT = dict(source="manual", external_id="check-1", actor="local-user", repository="example/demo",
             kind="issue", addressed=True, text="Add protocol tests", thread_key="web:check-1")
ROUTES = Path(__file__).resolve().parents[1] / "docs" / "internal-http-routes.md"


class WebTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_hex(16)
        self.secret = secrets.token_hex(16)
        self.auth = {"X-Super-Agent-Token": self.token}

    def launch(self, backend="fastapi", local=False, **settings):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        runtime = Application(Path(temp.name), Config(local_dashboard_access=local, **settings))
        self.addCleanup(runtime.close)
        server = make_server(runtime, 0, self.token, self.secret, backend=backend)
        self.addCleanup(server.server_close)
        if backend == "fastapi":
            server.start()
        else:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.shutdown)
        return server, runtime

    def request(self, server, path, data=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            if data is None:
                conn.request("GET", path, headers=headers or {})
            else:
                raw = data if isinstance(data, bytes) else json.dumps(data).encode()
                conn.request("POST", path, raw, {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            body = response.read()
            expected = SECURITY_HEADERS | PREVIEW_HEADERS if path == "/preview-frame" else SECURITY_HEADERS
            for name, value in expected.items():
                self.assertEqual(response.getheader(name), value, (path, name))
            if response.getheader("Content-Type", "").startswith("application/json"):
                body = json.loads(body)
            return response.status, body, response.headers
        finally:
            conn.close()

    def test_governance_cannot_be_bypassed_by_local_access_or_advanced_settings(self):
        from super_agent.web_api.advanced import AdvancedSettings

        for kind in ("fastapi", "legacy"):
            server, app = self.launch(kind, local=True, consumer_jobs=("rsi",), executor_task_tokens=800)
            path = app.state_dir / "config.local.json"
            original = {"consumer_jobs": ["rsi"], "executor_task_tokens": 800}
            path.write_text(json.dumps(original), encoding="utf-8")
            app.advanced = AdvancedSettings(path, original)
            self.assertTrue(self.request(server, "/api/status")[1]["budget_requires_approval"])
            for headers in ({}, self.auth):
                for value in (0, 300, 900):
                    self.assertEqual(self.request(server, "/api/settings/tokens",
                                                  {"executor_task_tokens": value}, headers)[0], 400)
            route = "/api/settings/advanced"
            view = self.request(server, route)[1]
            for key, value in (("executor_task_tokens", 0), ("executor_daily_usd", 1),
                               ("verifier_permissions", ["workspace.read", "checks.run"]),
                               ("mandate_permissions", ["simulation.execute", "commands.run"]),
                               ("consumer_jobs", ["cleanup"]), ("auto_accept", True)):
                payload = dict(revision=view["revision"], changes={key: value, "workers": 3})
                self.assertEqual(self.request(server, route, payload, self.auth)[0], 400)
            self.assertEqual(app.get_task_token_limit(), 800)
            self.assertEqual(json.loads(path.read_text("utf-8")), original)
            self.assertFalse((app.state_dir / "task-token-limit").exists())
            self.assertEqual(app.engine.config.consumer_jobs, ("rsi",))

    def test_dashboard_config_scope_and_revision_on_both_listeners(self):
        from dataclasses import fields
        from super_agent.web_api.advanced import AdvancedSettings

        for kind in ("fastapi", "legacy"):
            server, runtime = self.launch(kind, local=True)
            path = runtime.state_dir / "config.local.json"
            private = secrets.token_hex(20)
            initial = {"executor_command": [private], "local_dashboard_access": True}
            path.write_text(json.dumps(initial), encoding="utf-8-sig")
            route = "/api/settings/advanced"
            headers = {}
            self.assertEqual(self.request(server, route)[0], 403)
            runtime.advanced = AdvancedSettings(path, initial, "all")
            for bad in ({"Forwarded": "for=127.0.0.1"}, {**self.auth, "X-Forwarded-For": "127.0.0.1"}):
                self.assertIn(self.request(server, route, headers=bad)[0], (401, 403))
                self.assertIn(self.request(server, route, {}, bad)[0], (401, 403))
            code, view, _ = self.request(server, route, headers=headers)
            self.assertEqual(code, 200)
            self.assertNotIn(private, json.dumps(view))
            rows = {row["key"]: row for row in view["fields"]}
            self.assertEqual(set(rows), {f.name for f in fields(Config)})
            self.assertNotIn("其他", {row["group"] for row in rows.values()})
            self.assertTrue(rows["runtime_role"]["override"])
            self.assertTrue(rows["executor_command"]["private"])
            self.assertTrue(rows["task_timeout"]["nullable"])
            rev = view["revision"]
            for change in ({"workers": True}, {"workers": 9}, {"unknown": 42}, {"memory_enabled": 1},
                           {"http_max_streams": 0}, {"postgres_pool_min_size": 10}, {"executor_command": "cmd"}):
                self.assertEqual(self.request(server, route, {"revision": rev, "changes": change}, headers)[0], 400)
            self.assertEqual(json.loads(path.read_text("utf-8-sig")), initial)
            changes = dict(workers=4, http_max_streams=37, monitor_latency_ms=999, inbox_max_pending=205,
                           evaluator_thinking=None)
            payload = {"revision": rev, "changes": changes}
            code, saved, _ = self.request(server, route, payload, headers)
            self.assertEqual(code, 200, saved.get("error"))
            self.assertNotEqual(rev, saved["revision"])
            self.assertEqual(runtime.traffic.config.http_max_streams, 37)
            self.assertEqual(runtime.monitor.cfg.monitor_latency_ms, 999)
            self.assertEqual(runtime.inbox.config.inbox_max_pending, 205)
            self.assertEqual(runtime.engine.config.workers, 2)
            self.assertTrue(next(f for f in saved["fields"] if f["key"] == "workers")["differs"])
            self.assertEqual(self.request(server, route, payload, headers)[0], 409)
            self.assertEqual(json.loads(path.read_text("utf-8")), initial | changes)
            path.write_text("{}", encoding="utf-8")
            payload["revision"] = saved["revision"]
            self.assertEqual(self.request(server, route, payload, headers)[0], 409)
            self.assertEqual(path.read_text("utf-8"), "{}")

    def test_dashboard_atomic_failure_default_file_and_template_protection(self):
        from super_agent.web_api.advanced import AdvancedSettings, handle
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.local.json"
            runtime = Application(Path(directory) / "state", Config())
            try:
                runtime.advanced = AdvancedSettings(path, {})
                self.assertEqual(handle(runtime, False)[0], 403)
                _, snapshot = handle(runtime, True)
                self.assertFalse(path.exists())
                changes = {"revision": snapshot["revision"], "changes": {"http_read_per_minute": 333}}
                original = runtime.traffic.config
                with patch("super_agent.web_api.advanced.Path.replace", side_effect=PermissionError):
                    with self.assertRaises(UserError):
                        handle(runtime, True, changes)
                self.assertFalse(path.exists())
                self.assertIs(runtime.traffic.config, original)
                self.assertEqual(handle(runtime, True, changes)[0], 200)
                self.assertEqual(json.loads(path.read_text(encoding="utf8")), changes["changes"])
                self.assertEqual(runtime.traffic.config.http_read_per_minute, 333)
                sample = Path(directory) / "default.example.json"
                sample.write_text("{}", encoding="utf8")
                runtime.advanced = AdvancedSettings(sample, {})
                with self.assertRaises(UserError):
                    handle(runtime, True, changes)
                self.assertEqual(sample.read_text(encoding="utf8"), "{}")
            finally:
                runtime.close()

    def test_config_uses_normal_dashboard_access(self):
        from super_agent.web_api.advanced import AdvancedSettings
        for kind in ("fastapi", "legacy"):
            server, runtime = self.launch(kind)
            runtime.advanced = AdvancedSettings(runtime.state_dir / "config.local.json", {})
            route = "/api/settings/advanced"
            self.assertEqual(self.request(server, route)[0], 401)
            self.assertEqual(self.request(server, route, {})[0], 401)
            self.assertEqual(self.request(server, "/api/projects/delete", {})[0], 401)
            code, view, _ = self.request(server, route, headers=self.auth)
            self.assertEqual(code, 200)
            change = {"revision": view["revision"], "changes": {"workers": 3}}
            self.assertEqual(self.request(server, route, change, self.auth)[0], 200)

    def test_delete_local_project_preserves_files_and_allows_fresh_binding(self):
        route = "/api/projects/delete"
        listing = "/api/projects?source=manual&actor=local-user"
        for kind in ("fastapi", "legacy"):
            server, runtime = self.launch(kind, local=True)
            with TemporaryDirectory() as directory:
                file = Path(directory) / "note.md"
                file.write_text("retain me", encoding="utf8")
                register = {"root_ref": directory, "repository": EVENT["repository"]}
                code, project, _ = self.request(server, "/api/projects/register", register)
                self.assertEqual(code, 201, project)
                self.assertTrue(self.request(server, listing)[1]["projects"][0]["can_delete"])
                payload = {"id": project["id"], "binding_version": project["binding_version"]}
                self.assertEqual(self.request(server, route, dict(payload, binding_version=True))[0], 400)
                self.assertEqual(self.request(server, route, dict(payload, binding_version=7))[0], 409)
                self.assertEqual(self.request(server, route, dict(payload, actor="other"))[0], 400)
                for _ in range(2):
                    code, body, _ = self.request(server, route, payload)
                    self.assertEqual((code, body), (200, {"id": project["id"], "status": "archived"}))
                self.assertEqual(self.request(server, listing)[1]["projects"], [])
                self.assertEqual(file.read_text("utf8"), "retain me")
                archived = runtime.projects.get_project(project["id"], "local-user")
                self.assertEqual(archived["binding_version"], payload["binding_version"] + 1)
                code, fresh, _ = self.request(server, "/api/projects/register", register)
                self.assertEqual(code, 201, fresh)
                self.assertNotEqual(fresh["id"], project["id"])
                self.assertEqual(self.request(server, route, payload)[0], 200)
                self.assertEqual(self.request(server, listing)[1]["projects"][0]["id"], fresh["id"])

    def test_project_delete_checks_scope_and_pending_work(self):
        server, runtime = self.launch(local=True)
        route = "/api/projects/delete"
        args = dict(owner="local-user", source="manual", repository=EVENT["repository"], display_name="Demo")
        for override in ({"owner": "other"}, {"source": "github"}, {"repository": "example/other"}):
            project = runtime.projects.create_managed_project(**(args | override))
            payload = {"id": project["id"], "binding_version": 1}
            self.assertEqual(self.request(server, route + "?actor=other", payload)[0], 400)
        project = runtime.projects.create_managed_project(**args)
        payload = {"id": project["id"], "binding_version": 1}
        runtime.inbox.accept(dict(EVENT, project_id=project["id"]))
        self.assertEqual(self.request(server, route, payload)[0], 409)
        self.assertEqual(runtime.projects.get_project(project["id"], "local-user")["status"], "active")
        self.assertTrue(Path(project["root_ref"]).is_dir())

    def test_logs_default_call_bodies_on_both_listeners(self):
        from super_agent.infrastructure import capture, journal

        for kind in ("fastapi", "legacy"):
            server, runtime = self.launch(kind, local=True)
            task = runtime.engine.receive(EVENT)["task_id"]
            with journal.for_task(runtime.store, task):
                capture.invoke("executor", lambda prompt: {"content": "sensitive reply",
                                                           "reasoning_content": self.secret}, "test prompt")
                tool = capture.Tool("read_file", {"path": "demo.py", "api_key": self.secret})
                tool.start()
                tool.finish({"ok": True, "content": "sample file", "password": self.secret})
                journal.note("verification.steps", {"other": "outside this call"})
            status, data, _ = self.request(server, "/api/logs?category=route")
            self.assertEqual(status, 200)
            self.assertEqual(data["items"][0]["category"], "route")
            self.assertNotIn(EVENT["text"], str(data))
            self.assertEqual(self.request(server, "/api/logs?actor=other")[0], 400)
            self.assertEqual(self.request(server, "/api/logs?days=1&days=7")[0], 400)
            self.assertEqual(self.request(server, "/api/logs", headers={"Forwarded": "for=127.0.0.1"})[0], 401)
            self.assertEqual(self.request(server, "/api/alerts")[0], 401)
            focus = self.request(server, "/api/logs?category=model")[1]["items"][0]["focus_id"]
            params = "?task_id=" + task + "&focus_id=" + focus
            status, page, _ = self.request(server, "/api/timeline" + params)
            self.assertEqual(status, 200)
            self.assertTrue(page["can_read_body"])
            self.assertNotIn("sensitive reply", str(page))
            self.assertNotIn("test prompt", str(page))
            bodies = {}
            for entry in page["items"]:
                if entry["content_state"] in ("available", "redacted"):
                    url = "/api/timeline/" + entry["interaction_id"] + "/body" + params
                    status, data, _ = self.request(server, url)
                    self.assertEqual(status, 200)
                    self.assertNotIn(self.secret, str(data))
                    bodies[entry["kind"]] = data["body"]
            self.assertEqual(bodies["attempt.started"]["input"], ["test prompt"])
            self.assertEqual(bodies["attempt.succeeded"]["response"], {"content": "sensitive reply"})
            self.assertEqual(bodies["model.succeeded"]["output"], {"content": "sensitive reply"})
            self.assertEqual(bodies["tool.proposed"]["arguments"], {"path": "demo.py"})
            self.assertEqual(bodies["tool.succeeded"]["result"], {"ok": True, "content": "sample file"})
            result = next(i for i in page["items"] if i["kind"] == "model.succeeded")
            path = "/api/timeline/" + result["interaction_id"] + "/body" + params
            self.assertEqual(self.request(server, path, headers=self.auth)[0], 200)
            self.assertEqual(self.request(server, path.split("&focus_id=")[0])[0], 403)
            self.assertEqual(self.request(server, "/api/timeline/export" + params)[0], 403)
            self.assertEqual(self.request(server, "/api/timeline/export" + params, headers=self.auth)[0], 403)
            self.assertEqual(self.request(server, path, headers={"Forwarded": "for=127.0.0.1"})[0], 401)
            runtime.engine.config = replace(runtime.engine.config, timeline_body_access=False, timeline_export_access=True)
            self.assertEqual(self.request(server, path)[0], 403)
            self.assertEqual(self.request(server, path, headers=self.auth)[0], 403)
            self.assertFalse(self.request(server, "/api/timeline" + params)[1]["can_read_body"])
            export = self.request(server, "/api/timeline/export" + params, headers=self.auth)
            self.assertEqual(export[0], 200)
            self.assertNotIn("sensitive reply", str(export[1]))

    def test_preview_shell_keeps_opaque_origin_and_separate_policy_on_both_listeners(self):
        for backend in ("fastapi", "legacy"):
            server, _ = self.launch(backend)
            status, shell, headers = self.request(server, "/preview-frame")
            self.assertEqual(status, 200)
            self.assertIn(b"function render(", shell)
            self.assertNotIn(self.token.encode(), shell)
            policy = headers["Content-Security-Policy"]
            for rule in ("sandbox allow-scripts;", "default-src 'none'", "frame-ancestors 'self'",
                         "worker-src 'none'", "connect-src 'none'", "form-action 'none'"):
                self.assertIn(rule, policy)
            self.assertNotIn("allow-same-origin", policy)
            dashboard = self.request(server, "/")[2]["Content-Security-Policy"]
            self.assertIn("frame-ancestors 'none'", dashboard)
            self.assertIn("img-src 'self' blob:;", dashboard)

    def test_openapi_inventory_and_auth(self):
        server, _ = self.launch(local=True)
        self.assertEqual(self.request(server, "/openapi.json")[0], 401)
        self.assertEqual(self.request(server, "/openapi.json", headers={
            **self.auth, "Forwarded": "for=127.0.0.1"})[0], 401)
        status, spec, _ = self.request(server, "/openapi.json", headers=self.auth)
        self.assertEqual(status, 200)
        paths = {(method.upper(), path) for path, methods in spec["paths"].items() for method in methods}
        expected = set(re.findall(r"^\| (GET|POST) \| \x60([^\x60]+)\x60", ROUTES.read_text("utf-8"), re.M))
        self.assertEqual(len(expected), 81)
        self.assertEqual(paths, expected)
        self.assertNotIn(self.token, json.dumps(spec))
        with self.assertLogs("super_agent.web_api.asgi", level="INFO") as logs:
            self.request(server, "/?token=" + self.token)
            self.request(server, "/api/receipts/" + self.secret, headers=self.auth)
        self.assertIn("/api/receipts/{receipt_id}", str(logs.output))
        self.assertNotIn(self.token, str(logs.output))
        self.assertNotIn(self.secret, str(logs.output))
        self.assertIn("202", spec["paths"]["/api/events"]["post"]["responses"])
        for path in ("/docs", "/redoc", "/v1/tasks", "/api/status/"):
            self.assertEqual(self.request(server, path)[0], 404)

    def test_two_isolated_http_adapters(self):
        old, _ = self.launch("legacy")
        new, _ = self.launch()

        def compare(path, data=None, headers=None, status=200):
            a, b = [self.request(s, path, data, headers) for s in (old, new)]
            self.assertEqual(a[:2], b[:2], path)
            self.assertEqual(b[0], status, path)
            for key in ("Content-Type", "Location", "Set-Cookie"):
                self.assertEqual(a[2].get(key), b[2].get(key), key)
            return b

        compare("/")
        self.assertIsNone(compare("/?token=wrong", status=302)[2].get("Set-Cookie"))
        redirect = compare("/?token=" + self.token, status=302)
        login = compare("/api/auth/session", {"token": self.token})
        self.assertEqual(login[2]["Set-Cookie"], redirect[2]["Set-Cookie"])
        cookie = {"Cookie": login[2]["Set-Cookie"].split(";")[0]}
        self.assertIn("HttpOnly", login[2]["Set-Cookie"])
        self.assertTrue(compare("/api/status", headers=cookie)[1]["authenticated"])
        self.assertIn("Max-Age=0", compare("/api/auth/logout", {}, cookie)[2]["Set-Cookie"])
        for path in ("/api/sidebar", "/api/tasks", "/api/events", "/api/threads", "/api/assignments",
                     "/api/notifications", "/api/memory", "/api/metrics/history", "/api/rsi/experiments",
                     "/api/route-traces", "/api/logs", "/api/recovery/choices/unknown"):
            compare(path, headers=self.auth)
        for path in ("/api/route-traces", "/api/logs", "/api/receipts", "/api/settings/models",
                     "/api/settings/agent-flows", "/api/settings/skills", "/api/fs/dirs", "/api/dependencies"):
            compare(path, status=401)
        compare("/api/settings/agent-test", {}, status=401)
        compare("/api/settings/skills", {}, status=401)
        skills = compare("/api/settings/skills", headers=self.auth)[1]
        created = compare("/api/settings/skills", {"action": "save", "id": "review", "revision": skills["revision"],
                          "name": "审查样例", "description": "本地测试", "instructions": "检查交接"}, self.auth)[1]
        self.assertIn("审查样例", [item["name"] for item in created["skills"]])
        compare("/api/settings/skills", {"action": "load", "id": []}, self.auth, 400)
        compare("/api/settings/agent-test", {}, self.auth, 400)
        large = {"action": "import", "revision": created["revision"], "files": {
            "SKILL.md": base64.b64encode(b"---\nname: large\ndescription: test\n---\nRead help").decode(),
            "references/help.txt": base64.b64encode(b"x" * 72000).decode()}}
        for server in (old, new):
            status, body, _ = self.request(server, "/api/settings/skills", large, self.auth)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["skills"][-1]["files"], ["references/help.txt"])
        path = "/api/settings/agent-flows"
        data = compare(path, headers=self.auth)[1]
        self.assertTrue(data.pop("supported"))
        data["flows"][0]["name"] = "自定义流程"
        check = {"action": "check", "flow": data["flows"][0], "revision": data["revision"]}
        compare(path, check, status=401)
        preview = compare(path, check, self.auth)[1]
        self.assertEqual(len(preview["steps"]), 2)
        self.assertTrue(preview["warnings"])
        for role in data["agents"]:
            role.update(instructions="文" * 3500, output="说明" * 300)
        self.assertGreater(len(json.dumps(data, ensure_ascii=False).encode()), 65536)
        self.assertEqual(compare(path, data, self.auth)[1]["flows"][0]["name"], "自定义流程")
        compare(path, data, self.auth, 409)
        compare(path, check, self.auth, 409)
        for header in ({"Origin": "https://example.org"}, {"Host": "example.org"},
                       {"Sec-Fetch-Site": "cross-site"}):
            compare("/api/events", EVENT, {**header, **self.auth}, 403)
        compare("/api/events", EVENT, status=401)
        compare("/api/auth/session", {"token": 123}, status=401)
        for invalid in (b"", b"{", b"[]", b"null", {}, dict(EVENT, addressed=1),
                        dict(EVENT, expected_revision=True), dict(EVENT, text="x" * 12001)):
            compare("/api/events", invalid, self.auth, 400)
        compare("/api/events", EVENT, {**self.auth, "Content-Type": "text/plain"}, 400)
        compare("/api/events", b"x" * 65537, self.auth, 400)
        compare("/api/feishu/events", {}, self.auth, 404)
        raw = b'{ "action": "ignored" }\n'
        signed = {"X-GitHub-Delivery": "probe", "X-GitHub-Event": "ping",
                  "X-Hub-Signature-256": "sha256=" + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()}
        compare("/api/github/webhook", raw, signed)
        compare("/api/github/webhook", b"{", signed, 401)
        for server in (old, new):
            code, result, _ = self.request(server, "/api/events", EVENT, self.auth)
            self.assertEqual((code, result["decision"]), (200, "accepted"))
            task = "/api/tasks/" + result["task_id"]
            self.assertEqual(self.request(server, task)[0], 200)
            self.assertEqual(self.request(server, task + "/stream?once=yes", headers=self.auth)[1].count(b"event: snapshot"), 1)
            self.assertEqual(self.request(server, task + "/cancel", {}, self.auth)[0], 200)
            async_headers = {**self.auth, "X-Super-Agent-Async": "true"}
            event = dict(EVENT, external_id="check-2", thread_key="web:check-2")
            code, received, _ = self.request(server, "/api/events", event, async_headers)
            self.assertEqual((code, received["decision"]), (202, "received"))
            duplicate = self.request(server, "/api/events", event, async_headers)[1]
            self.assertTrue(duplicate["duplicate"])
            self.assertEqual(received["receipt_id"], duplicate["receipt_id"])
            receipt = "/api/receipts/" + received["receipt_id"]
            self.assertEqual(self.request(server, receipt, headers=self.auth)[0], 200)
            self.assertEqual(self.request(server, receipt + "?actor=other", headers=self.auth)[0], 404)
            self.assertEqual(self.request(server, "/api/events", dict(event, text="conflict"), self.auth)[0], 409)

    def test_forwarded_and_wildcard_never_grant_local_access(self):
        server, app = self.launch(local=True)
        self.assertTrue(self.request(server, "/api/status")[1]["authenticated"])
        forwarded = {"X-Forwarded-For": "127.0.0.1"}
        self.assertFalse(self.request(server, "/api/status", headers=forwarded)[1]["authenticated"])
        self.assertEqual(self.request(server, "/api/status", headers=forwarded)[1]["dashboard_actor"], "")
        self.assertEqual(self.request(server, "/api/events", EVENT, forwarded)[0], 401)
        wildcard = create_app(app, "0.0.0.0", server.server_port, self.token)
        self.assertFalse(wildcard.state.access.local_dashboard("/api/events", "127.0.0.1"))
        with patch.object(app.dependency_probe, "snapshot", side_effect=RuntimeError(self.secret)):
            response = self.request(server, "/api/dependencies")
            self.assertEqual(response[:2], (500, {"error": "internal server error"}))

    def test_disconnect_shutdown_and_rebind(self):
        server, app = self.launch()
        result = app.engine.receive(EVENT)
        tid = result["thread_id"]
        path = f"/api/threads/{tid}/stream"
        self.assertEqual(self.request(server, path)[0], 401)
        self.assertTrue(self.request(server, path + "?max_events=0", headers=self.auth)[1].startswith(b"event: snapshot"))
        for shutdown in (False, True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("GET", path, headers=self.auth)
            response = conn.getresponse()
            self.addCleanup(response.close)
            self.assertEqual(response.readline(), b"event: snapshot\n")
            self.assertIn(tid, app.event_bus._subscribers)
            if shutdown:
                server.server_close()
                self.assertIn(b"data:", response.read())
            response.close()
            conn.close()
            deadline = time.monotonic() + 3
            while tid in app.event_bus._subscribers and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertNotIn(tid, app.event_bus._subscribers)
        restarted = make_server(app, server.server_port, self.token, backend="fastapi")
        self.addCleanup(restarted.server_close)
        restarted.start()
        self.assertEqual(self.request(restarted, "/api/status")[0], 200)
        with self.assertRaises(OSError):
            make_server(app, server.server_port, self.token, backend="fastapi")

    def test_cli_starts_one_runtime_and_passes_live_port_to_receiver(self):
        from super_agent import __main__ as cli
        from super_agent.infrastructure.traffic import Traffic

        with TemporaryDirectory() as temp:
            config = Path(temp) / "receiver.json"
            config.write_text(json.dumps({
                "feishu_enabled": True, "allowed_actors": ["feishu:ou_owner"],
                "feishu_allowed_chats": ["oc_team"], "outbound_channels": ["local_sink", "feishu_app"],
            }), encoding="utf-8")
            runtime = Mock(state_dir=Path(temp))
            runtime.dependency_probe.unhealthy.return_value = []
            receiver = Mock()
            receiver.poll.return_value = None
            signals = {}

            def build(directory, cfg, **kwargs):
                runtime.engine.config = cfg
                runtime.traffic = Traffic(cfg)
                return runtime

            def receive(*args, env, **kwargs):
                url = env["SUPER_AGENT_FEISHU_LOCAL_URL"]
                self.assertRegex(url, r"^http://127\.0\.0\.1:[1-9]\d*$")
                conn = http.client.HTTPConnection("127.0.0.1", int(url.rsplit(":", 1)[1]), timeout=5)
                try:
                    conn.request("GET", "/")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'nav-logs', response.read())
                finally:
                    conn.close()
                signals[cli.signal.SIGTERM]()
                return receiver

            args = ["super_agent", "--config", str(config), "--state-dir", temp,
                    "--port", "0", "--web-backend", "fastapi"]
            # Clearing the process environment loses empty Git configuration values on Windows.
            launcher_os = SimpleNamespace(name=os.name, environ={"SUPER_AGENT_TOKEN": self.token})
            with (patch.object(cli, "os", launcher_os),
                  patch.object(cli.sys, "argv", args), patch("builtins.print"),
                  patch.object(cli, "Application", side_effect=build),
                  patch.object(cli.signal, "signal", side_effect=signals.__setitem__),
                  patch("super_agent.adapters.feishu.check_dependencies"),
                  patch.object(cli, "subprocess") as process):
                process.Popen.side_effect = receive
                cli.main()
            runtime.start.assert_called_once_with()
            runtime.close.assert_called_once_with()
            receiver.terminate.assert_called_once_with()
            receiver.wait.assert_called_once_with(timeout=5)

    def test_selection_and_failed_start_release_port(self):
        self.assertEqual(web_backend("auto"), "fastapi")
        with patch("super_agent.server.find_spec", return_value=None):
            self.assertEqual(web_backend("auto"), "legacy")
        with self.assertRaises(UserError):
            web_backend("other")
        server = make_server(None, 0, self.token, backend="fastapi")
        self.addCleanup(server.server_close)
        with patch.object(server._server, "serve", side_effect=RuntimeError(self.secret)):
            with self.assertRaisesRegex(UserError, "^FastAPI listener failed to start$"):
                server.start()
        replacement = make_server(None, server.server_port, self.token, backend="legacy")
        replacement.server_close()
