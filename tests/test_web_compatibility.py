"""HTTP contracts for journal isolation, integration boundaries and stream authorization."""
from dataclasses import replace
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from super_agent.core import Application, Config
from super_agent.infrastructure import capture, journal
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.memory import ContextMemory
from super_agent.server import make_server
from tests.p1_test_paths import cleanup_temporary_directory


class ServerCase:
    dsn = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(cleanup_temporary_directory, temp)
        self.tag = uuid.uuid4().hex
        self.actor = "alice"
        self.config = Config(repository="demo/" + self.tag, allowed_actors=(self.actor, "bob"),
                             dashboard_actor=self.actor, timeline_body_access=True,
                             timeline_export_access=True, context_management_enabled=True)
        self.app = Application(Path(temp.name), self.config, database_url=self.dsn)
        self.addCleanup(self.app.close)
        self.token = secrets.token_hex(20)
        self.secret = secrets.token_hex(18)
        self.server = make_server(self.app, 0, self.token, self.secret, backend="fastapi")
        self.addCleanup(self.server.server_close)
        self.server.start()

    def request(self, path, body=None, *, auth=True, headers=None, code=200):
        fields = {"X-Super-Agent-Token": self.token} if auth else {}
        if body is not None:
            fields["Content-Type"] = "application/json"
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
        conn = HTTPConnection(*self.server.server_address, timeout=8)
        try:
            conn.request("GET" if body is None else "POST", path, body, {**fields, **(headers or {})})
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, code, path)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertNotIn(self.secret.encode(), raw)
            self.assertNotIn(self.token.encode(), raw)
            self.headers = response.headers
            return json.loads(raw)
        finally:
            conn.close()

    def submit(self, actor="alice", **kwargs):
        key = uuid.uuid4().hex
        event = dict(source="manual", external_id=key, actor=actor, repository=self.config.repository,
                     kind="issue", text="Add protocol tests", addressed=True, thread_key="web:" + key)
        result = self.request("/api/events", {**event, **kwargs})
        receipt = self.app.inbox.find("manual", key, actor=actor)
        return receipt["receipt_id"], result["thread_id"], result["task_id"]

    def project(self):
        self.tag = self.request("/api/projects?actor=alice", {
            "repository": self.config.repository, "display_name": "Test", "request_id": self.tag,
        }, code=201)["id"]

    def revoke(self):
        with self.app.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (self.tag,))


class JournalContract(ServerCase):
    def test_planning_call_keeps_preapproval_attempts_without_including_other_calls(self):
        self.project()
        _, _, task = self.submit(project_id=self.tag)
        original_receipt, _, _ = self.submit(project_id=self.tag)

        @capture.transport
        def request_model(client):
            with self.assertRaises(ValueError), capture.send(client, {"prompt": "first"}) as attempt:
                raise ValueError("retry")
            with capture.send(client, {"prompt": "second"}) as attempt:
                attempt.data = {"content": "answer"}
            return attempt.data

        with journal.for_task(self.app.store, task) as scope:
            scope.task = None
            scope.receipt = scope.trace = original_receipt
            capture.invoke("planner", request_model, None)
            capture.invoke("planner", lambda: "other output")
        with self.app.store.tx() as db:
            # A later approval attaches only the logical model call, not its original children.
            model = db.execute("SELECT m.interaction_id FROM model_calls m JOIN interaction_events e "
                               "ON m.interaction_id=e.interaction_id JOIN model_call_attempts a ON a.call_id=m.call_id "
                               "WHERE e.trace_id=? AND a.attempt_no=2", (original_receipt,)).fetchone()["interaction_id"]
            db.execute("UPDATE interaction_events SET task_id=? WHERE interaction_id=?", (task, model))
        params = "?task_id=" + task + "&focus_id=" + model
        page = self.request("/api/timeline" + params)
        self.assertEqual(len(page["items"]), 6)
        bodies = {}
        for entry in page["items"]:
            data = self.request("/api/timeline/" + entry["interaction_id"] + "/body" + params)
            bodies[entry["kind"], entry.get("attempt")] = data["body"]
        self.assertEqual(bodies["attempt.started", 1], {"prompt": "first"})
        self.assertEqual(bodies["attempt.failed", 1]["error_type"], "ValueError")
        self.assertEqual(bodies["attempt.started", 2], {"prompt": "second"})
        self.assertEqual(bodies["attempt.succeeded", 2]["response"]["content"], "answer")
        self.assertEqual(bodies["model.succeeded", None]["output"]["content"], "answer")
        self.assertNotIn("other output", str(bodies))
        self.request("/api/timeline?focus_id=" + model, code=404)
        self.revoke()
        self.request("/api/timeline" + params, code=404)

    def test_standalone_call_requires_its_own_current_project_grant(self):
        self.project()
        scope = journal.Scope(self.app.store, uuid.uuid4().hex, "manual", self.config.repository, self.actor, self.tag)
        with journal.bind(scope):
            capture.invoke("executor", lambda: "standalone output")
            tool = capture.Tool("list_files", {})
            tool.start()
            tool.finish({"ok": True})
        logs = self.request("/api/logs?category=model&trace_id=" + scope.trace)["items"]
        params = "?focus_id=" + logs[0]["focus_id"]
        self.request("/api/timeline" + params, auth=False, code=401)
        page = self.request("/api/timeline" + params)
        self.assertEqual(len(page["items"]), 7)
        self.assertNotIn("standalone output", str(page))
        row = next(i for i in page["items"] if i["kind"] == "model.succeeded")
        path = "/api/timeline/" + row["interaction_id"] + "/body" + params
        self.assertEqual(self.request(path)["body"]["output"], "standalone output")
        self.request(path.replace(logs[0]["focus_id"], tool.event), code=404)
        self.revoke()
        self.request(path, code=404)

    def test_log_call_scope_includes_own_attempts_and_tool_results_only(self):
        from types import SimpleNamespace

        self.project()
        rid, _, task = self.submit(project_id=self.tag)
        _, _, other = self.submit()
        with journal.for_task(self.app.store, task):
            capture.invoke("executor", lambda: {"content": "private output", "reasoning_content": self.secret,
                                                "usage": {"input_tokens": 8, "output_tokens": 3}},
                           worker_turn=(4, "S02", False))
            tool = capture.Tool("read_file", {"path": "private path"}, step="S02")
            tool.start()
            with tool.dispatch():
                dispatch = capture.authorized("read_file", {}, ())
                capture.returned(dispatch, SimpleNamespace(ok=True, data="private return", code="OK",
                                                           artifact_id=None, duration_ms=1))
            tool.finish({"ok": True, "value": "private result"})
            check = capture.Tool("verification.run", {}, model=False)
            check.start()
            check.finish({"ok": False})
            journal.note("step.rejected", {"turn": 4, "step_id": "S02", "reason": "private reason"})
            capture.invoke("executor", lambda: {}, worker_turn=(5, "private step", True))
        logs = self.request("/api/logs?task_id=" + task)["items"]
        self.assertNotIn("private", str(logs))
        self.assertTrue(any(i["title"] == "步骤验收未通过" and i["problem"] for i in logs))
        self.assertTrue(any(i.get("tool") == "verification.run" for i in logs))
        calls = {i["turn"]: i for i in logs if i["category"] == "model" and "turn" in i}
        self.assertTrue(calls[5]["summary_only"])
        self.assertEqual(calls[4]["step_id"], "S02")
        self.assertEqual(calls[4]["actions"], [{"tool": "read_file", "status": "succeeded"}])
        self.assertNotIn("actions", calls[5])
        scope = "?task_id=" + task + "&focus_id=" + calls[4]["focus_id"]
        page = self.request("/api/timeline" + scope)
        self.assertNotIn("private", str(page))
        self.assertEqual(page["usage"][0]["requests"], 1)
        self.assertEqual(page["usage"][0]["tokens"], 11)
        events = {i["kind"]: i for i in page["items"]}
        self.assertEqual(len(page["items"]), 9)
        self.assertEqual(set(events), {"model.started", "attempt.started", "attempt.succeeded", "model.succeeded",
                                       "tool.proposed", "tool.started", "tool.authorized", "tool.returned", "tool.succeeded"})
        self.assertEqual(events["attempt.succeeded"]["attempt"], 1)
        self.assertEqual(events["attempt.succeeded"]["outputs"], 3)
        self.assertEqual(events["model.started"]["turn"], 4)
        self.assertEqual(events["tool.returned"]["step_id"], "S02")
        self.assertEqual({v["tool_event_id"] for k, v in events.items() if k.startswith("tool.")}, {tool.event})
        self.assertEqual(events["tool.succeeded"]["tool"], "read_file")
        self.assertEqual(page["items"], self.request("/api/timeline/export" + scope)["items"])
        self.assertEqual(page["items"], self.request("/api/timeline?receipt_id=" + rid +
                                                     "&focus_id=" + calls[4]["focus_id"])["items"])
        only_tool = self.request("/api/timeline?task_id=" + task + "&focus_id=" + tool.event)
        self.assertEqual(len(only_tool["items"]), 5)
        self.assertEqual(only_tool["usage"], [])
        fetch = "/api/timeline/" + events["tool.returned"]["interaction_id"] + "/body"
        self.assertEqual(self.request(fetch + scope)["body"]["data"], "private return")
        self.assertNotIn("reasoning_content", str(self.request(
            "/api/timeline/" + events["model.succeeded"]["interaction_id"] + "/body" + scope)))
        cursor = self.request("/api/timeline" + scope + "&limit=2")["next_cursor"]
        self.assertEqual(len(self.request("/api/timeline" + scope + "&cursor=" + cursor)["items"]), 7)
        later = scope.replace(calls[4]["focus_id"], calls[5]["focus_id"])
        self.request("/api/timeline" + later + "&cursor=" + cursor, code=404)
        self.request("/api/timeline" + scope.replace(task, other), code=404)
        self.request("/api/timeline" + scope + "&focus_id=", code=400)
        self.request(fetch + later, code=404)
        self.request("/api/timeline/" + check.event + "/body" + scope, code=404)
        self.revoke()
        self.request(fetch + scope, code=404)
        self.request("/api/timeline" + scope, code=404)

    def test_log_scope_filters_and_revocation(self):
        self.project()
        rid, _, task = self.submit(project_id=self.tag)
        other, _, outsider = self.submit(actor="bob")
        self.assertEqual(self.request("/api/logs?trace_id=" + other)["items"], [])
        self.assertEqual(self.request("/api/logs?task_id=" + outsider)["items"], [])
        path = "/api/logs?project_id=" + self.tag + "&days=1&limit=1"
        first = self.request(path)
        self.assertEqual(first["projects"], [{"id": self.tag, "name": "Test"}])
        self.assertEqual(first["items"][0]["trace_id"], rid)
        cursor = first["next_cursor"]
        self.assertTrue(cursor)
        second = self.request(path + "&cursor=" + cursor)
        self.assertNotEqual(first["items"], second["items"])
        self.request(path + "&category=route&cursor=" + cursor, code=400)
        self.request(path + "&cursor=" + cursor[:-1] + ("1" if cursor[-1] == "0" else "0"), code=400)
        trace = self.request("/api/logs?category=route&task_id=" + task)["items"]
        self.assertEqual(len(trace), 1)
        self.assertEqual(trace[0]["task_id"], task)
        self.assertTrue(trace[0]["candidates"])
        self.assertNotIn("Add protocol tests", str(trace))
        self.revoke()
        self.assertEqual(self.request(path + "&cursor=" + cursor)["items"], [])
        self.assertEqual(self.request("/api/logs?trace_id=" + rid)["items"], [])
        self.assertEqual(self.request("/api/logs?task_id=" + task)["projects"], [])

    def test_direct_answer_can_be_traced_without_a_task(self):
        self.project()
        rid, thread, task = self.submit(text="当前进度", project_id=self.tag)
        self.assertIsNone(task)
        entry = next(t for t in self.request("/api/sidebar")["threads"] if t["id"] == thread)
        self.assertEqual(entry["project_id"], self.tag)
        public = self.request("/api/sidebar", auth=False)["threads"]
        self.assertNotIn("project_id", next(t for t in public if t["id"] == thread))
        receipt = self.request("/api/timeline?receipt_id=" + rid)
        self.assertEqual(receipt["decision"], "answered")
        page = self.request("/api/timeline?thread_id=" + thread)
        self.assertEqual(page["status"], "answered")
        self.assertIn("router.answer", [entry["kind"] for entry in page["items"]])
        self.assertNotIn("当前进度", json.dumps(page, ensure_ascii=False))

    def test_page_scope_body_export_audit_and_costs(self):
        rid, thread, task = self.submit()
        other, foreign_thread, foreign_task = self.submit("bob")
        with journal.for_task(self.app.store, task):
            def synthetic():
                return {"content": "result", "reasoning_content": self.secret,
                        "usage": {"prompt_tokens": 7, "completion_tokens": 2}}
            capture.invoke("executor", synthetic)
            capture.invoke("executor", lambda: {})
            journal.note("verification.steps", {"test": "proof", "authorization": self.secret})
        scope = "?receipt_id=" + rid
        url = "/api/timeline" + scope
        self.request(url, auth=False, code=401)
        first = self.request(url + "&limit=2")
        self.assertEqual(len(first["items"]), 2)
        self.assertEqual(sum(x["tokens"] for x in first["usage"] if x["role"] == "executor"), 9)
        self.assertEqual(sum(x["unknown"] for x in first["usage"] if x["role"] == "executor"), 1)
        self.assertEqual(sum(x["attempts"] for x in first["usage"] if x["role"] == "executor"), 2)
        self.assertTrue(any(x["model_role"] == "worker" and x["operation"] == "execute_task"
                            for x in first["usage"] if x["role"] == "executor"))
        items = first["items"][:]
        cursor = first["next_cursor"]
        while cursor:
            page = self.request(url + "&limit=2&cursor=" + cursor)
            self.assertEqual(page["usage"], first["usage"])
            items.extend(page["items"])
            cursor = page["next_cursor"]
            self.assertLess(len(items), 50)
        all_ids = [row["interaction_id"] for row in items]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        for field, target in (("receipt_id", rid), ("task_id", task), ("thread_id", thread)):
            data = self.request("/api/timeline?" + field + "=" + target)
            self.assertEqual([x["interaction_id"] for x in data["items"]], all_ids)
        for field, target in (("receipt_id", other), ("task_id", foreign_task), ("thread_id", foreign_thread)):
            self.request("/api/timeline?" + field + "=" + target, code=404)
            self.request("/api/timeline/export?" + field + "=" + target, code=404)
        for suffix in ("&actor=bob", "&receipt_id=" + other, "&thread_id=" + thread,
                       "&limit=0", "&limit=51", "&limit=2&limit=3", "&limit=bad"):
            self.request(url + suffix, code=400)
        self.request(url + "&cursor=" + first["next_cursor"] + "x", code=404)
        self.request("/api/timeline?task_id=" + task + "&cursor=" + first["next_cursor"], code=404)
        entry = next(i for i in items if i["kind"] == "verification.steps")
        body_url = "/api/timeline/" + entry["interaction_id"] + "/body"
        self.assertEqual(self.request(body_url + scope)["body"], {"test": "proof"})
        self.request(body_url + "?receipt_id=" + other, code=404)
        export = self.request("/api/timeline/export" + scope)
        self.assertEqual(self.headers["Content-Disposition"], "attachment; filename=timeline.json")
        for prohibited in ("proof", "content_ref", "source_key", "Add protocol tests", '"body"'):
            self.assertNotIn(prohibited, json.dumps(export))
        with self.app.store.tx() as db:
            db.execute("UPDATE interaction_contents SET expires_at='2000-01-01' WHERE interaction_id=?",
                       (entry["interaction_id"],))
            audits = [dict(r) for r in db.execute("SELECT * FROM interaction_access_audit WHERE actor='alice'")]
        self.assertTrue({"list", "export", "body"} <= {a["operation"] for a in audits})
        self.assertIn("denied", {a["outcome"] for a in audits})
        self.assertNotIn(rid, str(audits))
        expired = self.request(body_url + scope)
        self.assertIsNone(expired["body"])
        self.assertEqual(expired["content_state"], "expired")

    def test_project_access_rechecked_on_every_page_and_stream_frame(self):
        self.project()
        rid, thread, task = self.submit(project_id=self.tag)
        page = self.request("/api/timeline?task_id=" + task + "&limit=1")
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        path = "/api/threads/" + thread + "/stream"
        conn.request("GET", path, headers={"X-Super-Agent-Token": self.token})
        stream = conn.getresponse()
        self.addCleanup(stream.close)
        self.assertEqual(stream.readline(), b"event: snapshot\n")
        first = stream.readline()
        self.assertNotIn(b"Add protocol tests", first)
        self.assertNotIn(b"payload", first)
        self.assertEqual(stream.readline(), b"id: " + json.loads(first[6:])["cursor"].encode() + b"\n")
        self.assertEqual(stream.readline(), b"\n")
        self.revoke()
        self.app.event_bus.publish(thread, "job.output", {"line": self.secret})
        self.assertEqual(stream.read().strip(), b"")
        self.assertNotIn(thread, self.app.event_bus._subscribers)
        self.request(path + "?once=true", code=404)
        self.request("/api/timeline?task_id=" + task + "&cursor=" + page["next_cursor"], code=404)
        self.request("/api/timeline/export?thread_id=" + thread, code=404)
        identity = page["items"][0]["interaction_id"]
        self.request("/api/timeline/" + identity + "/body?receipt_id=" + rid, code=404)

    def test_memory_provenance_and_forgetting(self):
        _, _, task = self.submit()
        ctx = self.app.context_store
        def publish(text):
            info = ContextMemory(ctx, ContextSettings(enabled=True)).save(
                task, info_type="user_context", content=text)["id"]
            seq = ctx.append_memory_event(task, text, info_id=info, kind="user_context")
            memory = self.app.memory.commit_decision(
                source_task_id=task, source_event_seq=seq, scope="resident", title="Style",
                content=text, memory_key="style")
            return memory["id"]

        with patch.object(self.app.memory, "sync_markdown_file"):
            old = "?memory_id=" + publish("Use comments")
            original = self.request("/api/timeline" + old)["items"][0]
            scope = "?memory_id=" + publish("Use annotations")
            previous = self.request("/api/timeline" + old)["items"][0]
            self.assertEqual(previous["memories"][0]["current_status"], "superseded")
            self.assertIsNone(self.request("/api/timeline/" + original["interaction_id"] + "/body" + old)["body"])
            item = self.request("/api/timeline" + scope)["items"][0]
            self.assertEqual("?memory_id=" + item["memories"][0]["entry_id"], scope)
            body = "/api/timeline/" + item["interaction_id"] + "/body" + scope
            self.assertEqual(self.request(body)["body"], "Use annotations")
            self.app.memory.forget(item["memories"][0]["entry_id"])
            self.assertIsNone(self.request(body)["body"])
            self.assertEqual(self.request("/api/timeline" + scope)["items"][0]["memories"][0]["current_status"],
                             "forgotten")


class SQLiteTimeline(JournalContract, unittest.TestCase):
    def test_local_metadata_only_and_missing_identity(self):
        self.assertEqual(self.request("/api/status")["dashboard_actor"], self.actor)
        rid, thread, task = self.submit()
        scope = "?receipt_id=" + rid
        self.app.engine.config = replace(self.config, local_dashboard_access=True, timeline_export_access=False)
        data = self.request("/api/timeline" + scope, auth=False)
        self.assertFalse(data["can_read_body"])
        body = "/api/timeline/" + data["items"][0]["interaction_id"] + "/body" + scope
        self.request(body, auth=False, code=403)
        self.request("/api/timeline/export" + scope, code=403)
        self.app.engine.config = replace(self.config, dashboard_actor="")
        self.assertEqual(self.request("/api/status")["dashboard_actor"], "")
        self.request("/api/timeline" + scope, code=404)
        self.request("/api/tasks/" + task + "/stream?once=1", code=404)
        self.app.engine.config = replace(self.config, dashboard_source="github")
        self.request("/api/timeline" + scope, code=404)

    def test_model_group_revision_and_legacy_compatibility(self):
        path = "/api/settings/models"
        before = self.request(path)
        groups = before["groups"]
        self.assertEqual(set(before["roles"]), {
            "executor", "planner", "rsi_planner", "experiment_evaluator", "router", "tool_planner",
            "context_review", "step_verifier", "test_generator", "verifier", "summary", "memory", "watchdog",
        })
        self.assertEqual(before["schema_version"], 2)
        groups["core"]["router"]["deepseek"] = "new-router"
        groups["overrides"]["summary"] = dict(before["roles"]["summary"], deepseek="only-summary")
        payload = {"groups": groups, "revision": before["revision"]}
        self.request(path, payload, auth=False, code=401)
        self.request(path, {"groups": groups}, code=400)
        self.request(path, dict(payload, roles=before["roles"]), code=400)
        self.request(path, dict(payload, groups=dict(groups, command="invalid")), code=400)
        saved = self.request(path, payload)
        self.assertNotEqual(saved["revision"], before["revision"])
        self.assertEqual(saved["roles"]["tool_planner"]["deepseek"], "new-router")
        self.assertEqual(saved["roles"]["summary"]["deepseek"], "only-summary")
        self.request(path, payload, code=409)
        self.request(path, {"roles": before["roles"]}, code=409)
        self.request("/api/settings/model-library", {"action": "remove", "profile": {"id": "unused"},
                     "revision": before["revision"]}, code=409)
        self.assertEqual(self.request(path), saved)
        saved["roles"]["memory"]["deepseek"] = "new-memory"
        edited = self.request(path, {"roles": saved["roles"], "revision": saved["revision"]})
        self.assertEqual(edited["roles"], saved["roles"])
        self.assertEqual(set(edited["groups"]["overrides"]), {"summary", "memory"})

    def test_cli_diagnostics_and_role_profile(self):
        path = "/api/settings/model-library"
        settings = self.request("/api/settings/models")
        self.assertIn("agy", {v["id"] for v in settings["cli_adapters"]})
        self.request(path, {"action":"inspect","profile":{"adapter_id":"agy","command":"invalid"}}, code=400)
        with patch("super_agent.adapters.cli_registry.command", return_value=["fixture"]), \
                patch("super_agent.adapters.cli_process.run", return_value=(0,"gemini-demo","")):
            result = self.request(path, {"action":"refresh","profile":{"adapter_id":"agy"}})
            self.assertEqual(result["models"], ["gemini-demo"])
            self.assertEqual(result["source"], "live")
            saved = self.request(path, {"action":"save","profile":{"kind":"cli","adapter_id":"agy",
                                 "model":"gemini-demo","effort":"high","additional_models":["gemini-other"]},
                                 "revision":settings["revision"]})
            self.assertEqual([p["model"] for p in saved["profiles"]],["gemini-demo","gemini-other"])
            self.assertEqual(saved["profiles"][0]["effort"], "high")

    def test_settings_models_and_channel_validation_do_not_echo(self):
        settings = self.request("/api/settings/models")
        self.assertEqual(self.request("/api/settings/models", {"roles": settings["roles"]}), settings)
        self.request("/api/settings/tokens", {"executor_task_tokens": True}, code=400)
        self.request("/api/settings/tokens", {"executor_task_tokens": "77"}, code=400)
        self.assertEqual(self.request("/api/settings/tokens", {"executor_task_tokens": 77})["executor_task_tokens"], 77)
        path = "/api/settings/model-library"
        profile = {"model": "sample", "kind": "api", "base_url": "https://example.invalid/v1",
                   "name": "demo", "enabled": True, "key": self.secret}
        self.request(path, {"action": "save", "profile": dict(profile, enabled=1)}, code=400)
        result = self.request(path, {"action": "save", "profile": profile})
        public = result["profiles"][0]
        self.assertTrue(public["has_key"])
        self.assertNotIn("slot", public)
        self.assertNotIn("key", public)
        with patch("super_agent.model_library.open_request", side_effect=OSError(self.secret)):
            self.request(path, {"action": "verify", "profile": profile}, code=400)
        self.request(path, {"action": "remove", "profile": {"id": public["id"]}})
        with patch.object(self.app.github_poller, "_fetch_endpoint", side_effect=RuntimeError(self.secret)):
            self.assertTrue(self.request("/api/github/poll", {})["errors"])
            self.request("/api/status")
        webhook = "/api/github/webhook"
        for raw, code in ((b'{ "action": "closed" }\n', 200), (b'{"repository":1}', 400),
                          (b'{"issue":{"title":[]}}', 400), (b'{"comment":{"body":1}}', 400)):
            headers = {"X-GitHub-Delivery": self.tag, "X-GitHub-Event": "ping",
                       "X-Hub-Signature-256": "sha256=" + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()}
            self.request(webhook, raw, headers=headers, auth=False, code=code)
            self.request(webhook, raw.rstrip() + b" ", headers=headers, auth=False, code=401)
            self.request(webhook, raw, headers={**headers, "X-GitHub-Event": ""}, auth=False, code=400)
        self.request(webhook, b"x"*65537, auth=False, code=400)

    def test_stream_heartbeat_and_bounded_job_output(self):
        _, thread, task = self.submit()
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        with patch("super_agent.web_api.live.HEARTBEAT_SECONDS", 0.05):
            conn.request("GET", "/api/tasks/" + task + "/stream?max_events=1",
                         headers={"X-Super-Agent-Token": self.token})
            stream = conn.getresponse()
            self.addCleanup(stream.close)
            self.assertEqual(stream.readline(), b"event: snapshot\n")
            self.assertTrue(stream.readline().startswith(b"data: "))
            self.assertRegex(stream.readline(), rb"^id: [0-9]+\n$")
            self.assertEqual(stream.readline(), b"\n")
            self.assertEqual(stream.readline(), b": keepalive\n")
            self.app.event_bus.publish(thread, "job.output", {
                "line": "progress token=" + self.secret, "private": self.secret})
            frames = stream.read()
            self.assertIn(b"event: job.output", frames)
            self.assertIn(b"progress [redacted]", frames)
            self.assertNotIn(self.secret.encode(), frames)
            self.assertNotIn(thread, self.app.event_bus._subscribers)

    def test_stream_boundaries_and_foreign_delivery(self):
        _, thread, task = self.submit()
        _, other, foreign = self.submit("bob")
        for params in ("max_events=-1", "once=1&once=no", "once=maybe", "max_events=huge",
                       "max_events=", "once=&once=true"):
            self.request("/api/threads/" + thread + "/stream?" + params, code=400)
        self.request("/api/tasks/" + foreign + "/stream?once=1", code=404)
        self.request("/api/threads/" + other + "/stream?max_events=0", code=404)
        with self.app.store.tx() as db:
            db.execute("INSERT INTO thread_events(thread_id,event_id,kind,received_at) "
                       "SELECT ?,event_id,kind,received_at FROM thread_events WHERE thread_id=?", (thread, other))
        self.request("/api/tasks/" + task + "/stream?once=1", code=404)
        with patch.object(self.app.delivery, "handle") as execute:
            self.request("/api/tasks/" + foreign + "/delivery", {"action": "zip", "digest": "0"*64}, code=404)
            for invalid in ({"action": "file", "path": "../other"}, {"action": "file", "path": []},
                            {"action": "request", "session": True}, {"action": "zip", "digest": "bad"},
                            {"action": "accept", "unexpected": self.token}):
                self.request("/api/tasks/" + task + "/delivery", {"digest": "0"*64, **invalid}, code=400)
            execute.assert_not_called()


@unittest.skipUnless(os.environ.get("SUPER_AGENT_TEST_POSTGRES_DSN"), "dedicated PostgreSQL test instance required")
class PostgresTimeline(JournalContract, unittest.TestCase):
    def setUp(self):
        from psycopg.conninfo import conninfo_to_dict
        self.dsn = os.environ["SUPER_AGENT_TEST_POSTGRES_DSN"]
        if not conninfo_to_dict(self.dsn).get("dbname", "").endswith("_test"):
            self.fail("a dedicated *_test database is required")
        super().setUp()
