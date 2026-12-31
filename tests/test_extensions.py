"""Plugin manifests, runtime boundaries, delivery and compatibility across both listeners."""
from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent import agent_flows as flows, hook_library as rules, plugin_library as plugins
from super_agent import extension_catalog, model_management, skill_library
from super_agent.application import hooks
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import ModelSettingsConflict, UserError
from super_agent.runtime.role_session import RoleSession
from super_agent.tools.registry import create_tool_registry
from tests import test_direct_model_executor as dm, test_fastapi, test_feishu_reports, test_navigation_mcp
from tests.test_tool_registry import EchoTool
from tests.tool_test_support import context_for


class Extensions(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(hooks.flush)
        self.root = Path(temp.name)
        self.cfg = dm.DirectModelExecutorTests()._config(self.root / "repo")
        self.scope = {"": "local", "p1": "demo"}
        self.plugin = plugins.BUILTINS[0]

    def change(self, action, **data):
        return plugins.manage(self.root, self.cfg,
                              dict(action=action, revision=plugins.catalog(self.root, self.cfg)["revision"], **data))

    def hook(self, action, **data):
        return rules.manage(self.root, self.cfg,
                            dict(action=action, revision=rules.snapshot(self.root, self.scope)["revision"], **data),
                            self.scope)

    def activate(self, **values):
        result = self.hook("save", rule=values)
        row = result["items"][-1]
        self.assertFalse(row["enabled"])
        return self.hook("enable", id=row["id"])["items"][-1]

    def install(self, manifest):
        self.change("install", manifest=manifest)
        return self.change("enable", id=manifest["id"])["items"][0]["binding"]

    def test_catalog_is_readonly_disabled_mcp_and_channel_scope(self):
        cfg = Config(outbound_channels=("feishu",), mcp_servers={"docs": dict(enabled=False, args=["private-arg"])})
        app = Application(self.root, cfg)
        self.addCleanup(app.close)
        result = extension_catalog.catalog(app, True, False)
        self.assertFalse(result["errors"])
        self.assertEqual(len(result["skills"]["items"]), 6)
        self.assertEqual(len(result["mcp"]["items"]), 1)
        self.assertNotIn("private-arg", json.dumps(result))
        features = result["apps"]["items"][0]["features"]
        self.assertEqual(features[0]["status"], "未开启")
        self.assertNotEqual(features[2]["status"], "未开启")
        self.assertFalse(rules.path(self.root).exists())
        self.assertFalse((self.root / "agent-plugins.json").exists())
        with self.assertRaises(UserError):
            extension_catalog.handle(app, "extensions/check", local=True, data={"type": "apps", "id": "arbitrary"})

    def test_feishu_configuration_combinations_never_claim_live_connection(self):
        from types import SimpleNamespace
        for channels in ((), ("feishu",), ("feishu_app",), ("feishu_app", "feishu")):
            with self.subTest(channels=channels):
                cfg = Config(outbound_channels=channels)
                app = SimpleNamespace(engine=SimpleNamespace(config=cfg))
                with patch("super_agent.extension_catalog.os") as env:
                    env.environ.get.return_value = ""
                    features = extension_catalog._app_rows(app, False, False)[0]["features"]
                    self.assertEqual(features[0]["status"], "未开启")
                    for idx, channel in ((1, "feishu_app"), (2, "feishu")):
                        expected = "缺少依赖或凭据" if channel in channels else "未开启"
                        self.assertEqual(features[idx]["status"], expected)
                    env.environ.get.return_value = "configured"
                    features = extension_catalog._app_rows(app, False, False)[0]["features"]
                    for idx, channel in ((1, "feishu_app"), (2, "feishu")):
                        expected = "已配置，未验证" if channel in channels else "未开启"
                        self.assertEqual(features[idx]["status"], expected)

    def test_recent_failed_delivery_is_redacted_and_single_user_only(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        db = MagicMock()
        db.execute.return_value = [dict(channel="feishu", stamp="2025", failed="2026", last_error="private-receipt")]
        store = MagicMock()
        store.tx.return_value.__enter__.return_value = db
        cfg = Config(outbound_channels=("feishu",), allowed_actors=("owner",))
        app = SimpleNamespace(store=store, engine=SimpleNamespace(config=cfg))
        features = extension_catalog._app_rows(app, False, True)[0]["features"]
        self.assertIn("投递异常", features[2]["status"])
        self.assertNotIn("private-receipt", json.dumps(features))
        app.engine.config = replace(cfg, allowed_actors=("owner", "other"))
        features = extension_catalog._app_rows(app, False, True)[0]["features"]
        self.assertNotIn("投递异常", features[2]["status"])
        store.tx.assert_called_once()

    def test_blocked_delivery_failure_restart_and_rule_disable(self):
        from super_agent.application.outbox import OutboxDispatcher
        from tests.test_agent_flows import FlowTests

        sample = FlowTests()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        self.root = sample.directory
        self.cfg = replace(sample.config, outbound_channels=("feishu",))
        rule = self.activate(name="Blocked", event="ticket.status_changed", action="feishu", status="blocked")
        sample.start([], flow="agent:developer")
        store = sample.app.store
        payload = json.dumps(dict(ticket_id=sample.key, status="blocked"))
        with store.tx() as db:
            previous = db.execute("SELECT status FROM tasks WHERE id=?", (sample.key,)).fetchone()[0]
            db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) "
                       "VALUES('blocked-event','ticket.status_changed',?,?,'pending','2099')", (sample.key, payload))
        channel = test_feishu_reports.Webhook()
        worker = OutboxDispatcher(store, config=self.cfg, channels=[channel])
        with patch.object(channel, "deliver", side_effect=TimeoutError()):
            worker.dispatch_once()
        self.hook("disable", id=rule["id"])
        with store.tx() as db:
            db.execute("UPDATE outbox SET status='pending' WHERE id='blocked-event'")
            db.execute("UPDATE outbound_deliveries SET next_retry_at='2000' WHERE milestone='blocked'")
        restarted = OutboxDispatcher(store, config=self.cfg, channels=[channel])
        restarted.dispatch_once()
        restarted.dispatch_once()
        with store.tx(write=False) as db:
            rows = db.execute("SELECT status FROM outbound_deliveries WHERE milestone='blocked'").fetchall()
            self.assertEqual([row[0] for row in rows], ["delivered"])
            self.assertEqual(db.execute("SELECT status FROM tasks WHERE id=?", (sample.key,)).fetchone()[0], previous)
        history = rules.history(self.root, self.scope, {})["items"]
        self.assertEqual([row["outcome"] for row in history], ["复用渠道投递"])
        self.assertEqual(len(channel.cards), 1)

    def test_manifest_validation_and_stale_directory(self):
        for change in (dict(command="run"), dict(schema_version=True), dict(id="../escape"), dict(name="https://host"),
                       dict(hooks=[dict(script="untrusted")]), dict(mcp_tools=["read_file"]), dict(related_apps=["other"])):
            with self.subTest(fields=list(change)), self.assertRaises(UserError):
                self.change("preview", manifest=dict(self.plugin, **change))
        self.assertEqual(list(self.root.iterdir()), [])
        rev = plugins.catalog(self.root, self.cfg)["revision"]
        self.change("install", manifest=self.plugin)
        with self.assertRaises(ModelSettingsConflict):
            plugins.manage(self.root, self.cfg, dict(action="enable", id=self.plugin["id"], revision=rev))
        with self.assertRaises(UserError):
            self.change("install", manifest=self.plugin)
        self.change("install", manifest=dict(self.plugin, id="other", skills=[dict(id="absent", mode="auto")]))
        with self.assertRaises(UserError):
            self.change("enable", id="other")

    def test_upgrade_pin_disable_uninstall_and_frozen_role(self):
        ref = self.install(self.plugin)
        data = flows.catalog(self.root)
        agent = data["agents"][0]
        agent.update(plugins=[ref], skills=[dict(id="frontend", mode="always")])
        saved = flows.save(self.root, self.cfg, data)
        ctx = model_management.ModelSession(self.root, self.cfg)
        frozen = flows.freeze(ctx, "agent:" + agent["id"], None)
        self.assertEqual(len(frozen["nodes"][0]["skills"]), 2)
        self.assertEqual(frozen["nodes"][0]["skills"][0]["mode"], "always")
        self.assertIn(agent["name"], next(s for s in skill_library.catalog(self.root)["skills"]
                                           if s["id"] == "testing")["used_by"])
        newer = dict(self.plugin, version="2.0.0", skills=[dict(id="review", mode="auto")])
        self.change("upgrade", manifest=newer)
        self.assertEqual(flows.freeze(ctx, "agent:" + agent["id"], None)["version"], frozen["version"])
        self.change("rollback", id=ref["id"], version=ref["version"])
        with self.assertRaises(UserError):
            self.change("uninstall", id=ref["id"])
        self.change("disable", id=ref["id"])
        bound = flows.resolve_agent(ctx, agent, None, "", pin=False)
        self.assertEqual([s["id"] for s in bound["skills"]], ["frontend"])
        saved["agents"][0]["plugins"] = []
        flows.save(self.root, self.cfg, saved)
        self.change("uninstall", id=ref["id"])
        self.assertEqual(len(flows.frozen(self.root, frozen)["nodes"][0]["skills"]), 2)

    def test_plugin_policy_fingerprint_and_revocation(self):
        self.cfg = replace(self.cfg, mcp_enabled=True, mcp_servers=test_navigation_mcp.settings(),
                           mandate_permissions=("mcp.access", "workspace.read"))
        key = "mcp_docs_lookup"
        ref = self.install(dict(plugins.BUILTINS[1], mcp_tools=[key]))
        data = flows.catalog(self.root)
        role = data["agents"][0]
        role.update(plugins=[ref])
        ctx = model_management.ModelSession(self.root, self.cfg)
        node = flows.resolve_agent(ctx, role, None, "", pin=False)
        other = flows.resolve_agent(ctx, data["agents"][1], None, "", pin=False)
        schemas = [dict(function={"name": key})]
        def allowed(target):
            return RoleSession(target, self.root, schemas, False, None, remote=flows.remote_tools(self.cfg)).allowed
        self.assertIn(key, allowed(node))
        self.assertNotIn(key, allowed(other))
        self.cfg.mcp_servers["docs"]["timeout_seconds"] += 1
        self.assertNotIn(key, allowed(node))
        with self.assertRaises(UserError):
            flows.resolve_agent(ctx, role, None, "", pin=False)
        self.cfg = replace(self.cfg, mandate_permissions=("workspace.read",))
        self.assertNotIn(key, allowed(node))

    @unittest.skipUnless(find_spec("jsonschema"), "optional MCP schema validator")
    def test_feishu_bundle_skill_mcp_failure_denial_and_live_revocation(self):
        from super_agent.tools.mcp.adapter import register_mcp

        key = "mcp_docs_lookup"
        grants = ("mcp.access", "workspace.read")
        self.cfg = replace(self.cfg, mcp_enabled=True, mcp_servers=test_navigation_mcp.settings(),
                           mandate_permissions=grants)
        roles = flows.catalog(self.root)
        bundle = dict(plugins.BUILTINS[1], mcp_tools=[key], hooks=self.plugin["hooks"])
        ref = self.install(bundle)
        self.assertEqual(flows.catalog(self.root), roles)
        self.assertEqual(self.cfg.mandate_permissions, grants)
        self.assertFalse(self.cfg.feishu_enabled)
        self.assertEqual(rules.rules(self.root), {})
        role = roles["agents"][0]
        role["plugins"] = [ref]
        flows.save(self.root, self.cfg, roles)
        ctx = model_management.ModelSession(self.root, self.cfg)
        node = flows.resolve_agent(ctx, role, None, "", pin=True)
        self.activate(**dict(plugins.TEMPLATES["record-tool-failure"], plugin=ref["id"], role=role["id"]))
        context = context_for(None, "mock", permissions=grants)
        registry = create_tool_registry()
        register_mcp(registry, self.cfg, context)

        def session(task):
            hooks.pin(self.root, task, "")
            observer = hooks.ToolHooks(self.root, dict(id=task))
            observer.select(node)
            context.extras["hooks"] = observer
            return RoleSession(node, self.root, [dict(function={"name": key})], False,
                               lambda name, args: registry.execute(name, args, context),
                               remote=flows.remote_tools(self.cfg))

        args = {"value": "private-query"}
        with patch("super_agent.tools.mcp.adapter.call_tool", side_effect=TimeoutError()) as remote:
            first = session("approved")
            self.assertTrue(json.loads(first.dispatch("load_skill", {"id": "requirements"}))["ok"])
            self.assertEqual(first.dispatch(key, args).code, "TIMEOUT")
            guard = self.activate(name="Stop", event="PreToolUse", role=role["id"], tool=key, action="deny")
            second = session("locked")
            self.hook("disable", id=guard["id"])
            self.assertEqual(second.dispatch(key, args).code, "PERMISSION_DENIED")
            third = session("revoked")
            context = replace(context, permissions=frozenset({"workspace.read"}))
            self.assertFalse(third.dispatch(key, args).ok)
            remote.assert_called_once()
        hooks.flush()
        rows = rules.history(self.root, self.scope, {})["items"]
        self.assertCountEqual([row["event"] for row in rows], ["PreToolUse", "PostToolUse"])
        self.assertNotIn("private-query", json.dumps(rows))

    def test_rule_trial_versions_and_scope(self):
        spec = dict(name="Report", event="ticket.status_changed", status="failed", project="p1", action="alert")
        self.assertFalse(self.hook("trial", rule=spec, sample={"project": "other"})["matched"])
        self.assertTrue(self.hook("trial", rule=spec)["matched"])
        self.assertFalse(rules.path(self.root).exists())
        for change in (dict(action="execute"), dict(project="other"), dict(tool="read_file"), dict(url="x")):
            with self.assertRaises(UserError):
                self.hook("save", rule=dict(spec, **change))
        first = self.activate(**spec)
        self.assertFalse(rules.snapshot(self.root, {""})["items"])
        changed = self.hook("save", id=first["id"], rule=dict(spec, name="B"))["items"][0]
        self.assertFalse(changed["enabled"])
        self.hook("rollback", id=first["id"], version=first["version"])
        self.assertEqual(rules.snapshot(self.root, self.scope)["items"][0]["name"], "Report")
        self.hook("delete", id=first["id"])

    def test_dispatch_frozen_guard_and_failure_isolation(self):
        rule = self.activate(name="Stop", event="PreToolUse", action="deny", project="p1")
        hooks.pin(self.root, "old", "p1")
        self.hook("disable", id=rule["id"])
        hooks.pin(self.root, "new", "p1")
        self.activate(name="Done", event="PostToolUse", action="alert", project="p1")
        registry = create_tool_registry()
        tool = EchoTool()
        registry.register(tool)
        def dispatch(key):
            ctx = context_for(None, "mock")
            ctx.extras["hooks"] = hooks.ToolHooks(self.root, dict(id=key, project_id="p1"))
            return registry.execute(tool.name, {"text": "private-body"}, ctx)
        with patch.object(tool, "execute", wraps=tool.execute) as execute:
            self.assertEqual(dispatch("old").code, "PERMISSION_DENIED")
            execute.assert_not_called()
            self.assertTrue(dispatch("new").ok)
            with patch.object(hooks.ToolHooks, "after", side_effect=RuntimeError()):
                self.assertTrue(dispatch("new").ok)
            with patch.object(hooks.ToolHooks, "before", side_effect=RuntimeError()):
                self.assertFalse(dispatch("new").ok)
            self.assertEqual(execute.call_count, 2)
        hooks.flush()
        rows = rules.history(self.root, self.scope, {})["items"]
        self.assertEqual(len(rows), 2)
        self.assertNotIn("private-body", json.dumps(rows))
        self.assertEqual(rules.history(self.root, {""}, {})["items"], [])

    def test_plugin_template_requires_matching_role_and_active_installation(self):
        ref = self.install(self.plugin)
        spec = dict(plugins.TEMPLATES["record-tool-failure"], plugin=ref["id"], role="frontend")
        self.activate(**spec)
        runner = hooks.ToolHooks(self.root, dict(id="1"))
        from super_agent.tools.result import ToolResult
        failure = ToolResult.failure("TIMEOUT", "private")
        runner.after("wrong", "read_file", failure)
        runner.select({"role_id": "frontend", "plugins": [ref]})
        runner.after("one", "read_file", failure)
        runner.after("one", "read_file", failure)
        hooks.flush()
        self.change("disable", id=ref["id"])
        runner.after("two", "read_file", failure)
        hooks.flush()
        self.assertEqual(len(rules.history(self.root, self.scope, {})["items"]), 1)

    def test_clarification_replay_reuses_delivery(self):
        sample = test_feishu_reports.ReportReplies()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        sample.store.model_settings_dir = self.root
        sample.draft("demo", deliver=False)
        with sample.store.tx(write=False) as db:
            row = db.execute("SELECT * FROM outbox WHERE topic='thread.clarification_needed'").fetchone()
            pid = db.execute("SELECT project_id FROM thread_bindings WHERE thread_id=?", (row["aggregate_id"],)).fetchone()[0]
        self.scope[pid] = "demo"
        self.cfg = sample.cfg
        self.activate(name="Send", project=pid, event="thread.clarification_needed", action="feishu")
        with sample.store.tx() as db:
            db.execute("UPDATE outbox SET created_at=? WHERE id=?", ("2099", row["id"]))
        for _ in range(2):
            with sample.store.tx() as db:
                db.execute("UPDATE outbox SET status='pending' WHERE id=?", (row["id"],))
            sample.outbox.dispatch_once()
        self.assertEqual(len(sample.webhook.cards), 1)
        history = rules.history(self.root, self.scope, {})["items"]
        self.assertEqual([i["outcome"] for i in history], ["复用渠道投递"])

    def test_real_assignment_pins_plugin_and_runs_role_hooks(self):
        from tests.test_agent_flows import FlowTests
        sample = FlowTests()
        sample.setUp()
        self.addCleanup(sample.doCleanups)
        self.cfg, self.root = sample.config, sample.directory
        ref = self.install(self.plugin)
        catalog = flows.catalog(self.root)
        developer = next(r for r in catalog["agents"] if r["id"] == "developer")
        developer.update(plugins=[ref])
        flows.save(self.root, self.cfg, catalog)
        self.activate(name="Before", event="PreToolUse", action="record", tool="write_file", role="developer")
        self.activate(name="After", event="PostToolUse", action="alert", tool="write_file", role="developer")
        sample.start([dm._reply_tool(("load_skill", {"id": "testing"})),
                      dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
                      dm._reply_text("notes.md ready")], flow="agent:developer")
        self.change("disable", id=ref["id"])
        task = sample.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        activity = task["agent_flow"]["activity"]["0"]
        self.assertEqual(activity["plugins"][0]["version"], ref["version"])
        self.assertEqual(activity["tools"], ["load_skill", "write_file"])
        hooks.flush()
        history = rules.history(self.root, self.scope, {})["items"]
        self.assertEqual([i["event"] for i in history], ["PostToolUse", "PreToolUse"])

    def test_http_parity_and_local_boundary(self):
        for kind in ("fastapi", "legacy"):
            case = test_fastapi.WebTests()
            case.setUp()
            self.addCleanup(case.doCleanups)
            server, _ = case.launch(kind)
            url = "/api/settings/"
            req = case.request
            self.assertEqual(req(server, url+"extensions")[0], 401)
            status, catalog, _ = req(server, url+"extensions", headers=case.auth)
            self.assertEqual(status, 200)
            self.assertEqual(catalog["errors"], {})
            spoof = dict(case.auth, Forwarded="for=127.0.0.1")
            data = dict(action="install", manifest=self.plugin, revision=catalog["plugins"]["revision"])
            self.assertEqual(req(server, url+"plugins", data, spoof)[0], 403)
            self.assertEqual(req(server, url+"plugins", data, case.auth)[0], 200)
            self.assertEqual(req(server, url+"plugins", data, case.auth)[0], 409)
            self.assertEqual(req(server, url+"extensions/check", dict(type="apps", id="feishu"), case.auth)[0], 200)
            self.assertEqual(req(server, url+"hooks/history", headers=spoof)[0], 403)
            self.assertEqual(req(server, url+"hooks/history", headers=case.auth)[0], 200)
