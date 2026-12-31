"""Through the real approval, dispatch, tool loop, sandbox adapter and acceptance boundary."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from super_agent import agent_flows as flows, model_management as models
from super_agent.bootstrap.application import Application
from super_agent.domain.errors import ModelSettingsConflict, UserError
from super_agent.domain.events import validate_event
from super_agent.infrastructure.execution_lease import Execution
from super_agent.web_api.queries import task_detail
from tests import test_direct_model_executor as dm


class Chat(dm.FakeChatClient):
    def complete(self, messages, tools=None, budget=None):
        return super().complete(messages, tools)


class FlowTests(unittest.TestCase):
    def setUp(self):
        temp = dm.git_temporary_directory()
        self.root = Path(temp.__enter__())
        self.addCleanup(temp.__exit__, None, None, None)
        self.directory = self.root / "state"
        self.directory.mkdir()
        self.helper = dm.DirectModelExecutorTests()
        self.config = self.helper._config(self.root / "repo", max_attempts=3, context_management_enabled=True,
                                          context_takeover_enabled=False, executor_review_enabled=True,
                                          evaluator_mode="model_gateway")

    def test_model_removal_checks_saved_roles_including_unused_ones(self):
        profile = dict(kind="api", base_url="http://127.0.0.1:9/v1", model="sample",
                       key="", name="Sample", window=65536, enabled=True)
        key = models.manage(self.directory, self.config, "save", profile)["profiles"][0]["id"]
        data = flows.catalog(self.directory)
        role = next(a for a in data["agents"] if a["id"] == "developer")
        role["provider"] = key
        data = flows.save(self.directory, self.config, data)
        for action, args in (("save", dict(profile, id=key, enabled=False)), ("remove", {"id": key})):
            with self.assertRaisesRegex(UserError, "开发工程师.*开发与评审"):
                models.manage(self.directory, self.config, action, args)
            self.assertTrue(models.settings(self.directory, self.config)["profiles"][0]["enabled"])
        data["flows"] = []
        data = flows.save(self.directory, self.config, data)
        with self.assertRaisesRegex(UserError, "开发工程师"):
            models.manage(self.directory, self.config, "remove", {"id": key})
        next(a for a in data["agents"] if a["id"] == "developer")["provider"] = "inherit"
        flows.save(self.directory, self.config, data)
        self.assertFalse(models.manage(self.directory, self.config, "remove", {"id": key})["profiles"])

    def test_catalog_opt_in_and_validation(self):
        initial = flows.catalog(self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])
        agent = deepcopy(initial["agents"][0])
        agent.update(id="custom", name="新角色", provider="deepseek", model="chosen-id")
        updated = deepcopy(initial)
        updated["agents"].append(agent)
        updated["flows"][0]["nodes"].insert(0, {"agent": "custom"})
        saved = flows.save(self.directory, self.config, updated)
        with self.assertRaises(ModelSettingsConflict):
            flows.save(self.directory, self.config, initial)
        with models.model_session(self.directory, self.config) as ctx:
            ref = flows.freeze(ctx, "develop", ctx.choose("executor"))
            self.assertEqual(ref["nodes"][0]["choice"]["model"], "chosen-id")
            self.assertNotIn("instructions", json.dumps(ref))
        for invalid in ([], [{"agent": "unknown"}], [{"agent": "reviewer"}], [{"confirm": "first"}],
                        [{"agent": "custom", "tool": "run_command"}]):
            bad = deepcopy(saved)
            bad["flows"][0]["nodes"] = invalid
            with self.assertRaises(UserError):
                flows.save(self.directory, self.config, bad)
        self.assertEqual(flows.catalog(self.directory), saved)
        with self.assertRaises(UserError):
            validate_event(self.helper.event(source="github", agent_flow_id="develop"))
        with self.assertRaises(UserError):
            validate_event(self.helper.event(agent_flow_id="../outside"))

    def test_check_editor_draft_is_read_only_and_uses_saved_roles(self):
        data = flows.catalog(self.directory)
        data["agents"][2].update(skills=[dict(id="testing", mode="always")], tools=[])
        saved = flows.save(self.directory, self.config, data)
        draft = deepcopy(saved["flows"][1])
        draft["nodes"] = [{"agent": "developer"}, {"confirm": "交接"}]
        with models.model_session(self.directory, self.config) as ctx:
            result = flows.check(ctx, draft, saved["revision"])
            self.assertEqual(result["steps"][0]["skills"], 1)
            self.assertEqual(result["steps"][1]["permission"], "confirm")
            self.assertIn("无法写入", result["warnings"][0])
            self.assertNotIn("instructions", json.dumps(result))
            with self.assertRaises(ModelSettingsConflict):
                flows.check(ctx, draft, "stale")
            with self.assertRaises(UserError):
                flows.check(ctx, dict(draft, nodes=[{"agent": "reviewer"}]), saved["revision"])
            for choice in ("agent:reviewer", "agent:unknown"):
                with self.assertRaises(UserError):
                    flows.freeze(ctx, choice, ctx.choose("executor"))
        for source, choice in (("github", "agent:developer"), ("manual", "agent:"), ("manual", "agent:../a")):
            with self.assertRaises(UserError):
                validate_event(self.helper.event(source=source, agent_flow_id=choice))
        self.assertFalse((self.directory / "skill-versions").exists())
        self.assertFalse((self.directory / "flow-versions").exists())
        self.assertEqual(flows.catalog(self.directory), saved)

    def test_check_preload_and_unavailable_cli(self):
        data = flows.catalog(self.directory)
        data["agents"][2].update(provider="codex", model="worker-test",
                                 skills=[dict(id=s, mode="always") for s in ("testing", "review", "frontend")])
        saved = flows.save(self.directory, self.config, data)
        with models.model_session(self.directory, self.config) as ctx:
            with patch.object(flows.codex_cli, "executable", return_value=None):
                result = flows.check(ctx, saved["flows"][0], saved["revision"])
                self.assertIn("Codex CLI", str(result["warnings"]))
            with patch.object(flows.skill_library, "version", return_value={"instructions": "x" * 12000}):
                with self.assertRaisesRegex(UserError, "第 1 步.*32000"):
                    flows.check(ctx, saved["flows"][0], saved["revision"])

    def test_single_agent_requires_approval_and_independent_review(self):
        self.start([dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
                    dm._reply_text("notes.md ready")], flow="agent:developer")
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual(task["agent_flow"]["id"], "agent:developer")
        self.assertEqual(len(task["agent_flow"]["nodes"]), 1)
        self.assertTrue(self.gateway.called)
        self.assertEqual(flows.catalog(self.directory)["flows"], [])

    def start(self, replies, flow="develop", steps=None):
        dm._init_git_repo(self.root / "repo")
        app = self.app = Application(self.directory, self.config)
        sandbox = dm.LocalSandboxClient()
        self.addCleanup(sandbox.close)
        self.addCleanup(app.close)
        executor = app.workers.executor
        if getattr(executor, "client", None):
            executor.client.close()
        executor.client = sandbox
        self.chat = executor.chat_client = Chat(replies)
        if steps:
            catalog = flows.catalog(self.directory)
            catalog["flows"][0]["nodes"] = steps
            flows.save(self.directory, self.config, catalog)
        event = self.helper.event(thread_key="web:test")
        with patch("super_agent.application.requirements.analyze", return_value=dm._draft()):
            draft = app.engine.receive(dict(event, agent_flow_id=flow))
        self.assertIn("工作流", draft["clarification_prompt"])
        self.assertIsNone(app.engine.claim(worker_id="early"))
        approval = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        # Edits after the draft must not substitute unapproved instructions.
        data = flows.catalog(self.directory)
        data.update(flows=[], agents=[])
        flows.save(self.directory, self.config, data)
        self.key = app.engine.receive(dict(event, external_id="approve", text=approval))["task_id"]
        gateway = patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                        return_value=dm._verdict(dm._judgment(ref="file:notes.md")))
        self.gateway = gateway.start()
        self.addCleanup(gateway.stop)

    def run_next(self):
        worker = self.app.workers.identity(1)
        with Execution(self.app.store, worker, 60, self.app.workers._pulse).lifetime():
            claimed = self.app.engine.claim(worker_id=worker)
            self.assertIsNotNone(claimed)
            self.assertIn("agent_flow", claimed)
            self.app.workers.execute(claimed)
        return task_detail(self.app, self.key)["task"]

    def test_role_loads_frozen_skill_and_passes_only_result_to_reviewer(self):
        data = flows.catalog(self.directory)
        agent = next(a for a in data["agents"] if a["id"] == "developer")
        agent.update(skills=[dict(id="testing", mode="auto")], tools=["write_file"], output="include changed files")
        flows.save(self.directory, self.config, data)
        self.start([dm._reply_tool(("load_skill", {"id": "testing"})),
                    dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
                    dm._reply_text("notes.md ready"), dm._reply_text('{"passed":true,"feedback":"done"}')])
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        flow = task["agent_flow"]
        self.assertEqual(flow["activity"]["0"]["tools"], ["load_skill", "write_file"])
        skill = flow["activity"]["0"]["skills"][0]
        self.assertEqual(skill["version"], flow["nodes"][0]["skills"][0]["version"])
        self.assertIn("include changed files", str(self.chat.requests[0]))
        self.assertNotIn("read_file", str(self.chat.requests[0]["tools"]))
        self.assertIn("notes.md ready", str(self.chat.requests[-1]))
        self.assertNotIn("load_skill", str(self.chat.requests[-1]))
        self.assertTrue(self.gateway.called)

    def test_confirm_before_write_then_rework(self):
        self.start([
            dm._reply_tool(("write_file", {"path": "forbidden.md", "content": "bad"})),
            dm._reply_text("plan-one"), dm._reply_tool(("write_file", {"path": "notes.md", "content": "v1"})),
            dm._reply_text("draft"), dm._reply_text('{"passed":false,"feedback":"fix-one"}'),
            dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
            dm._reply_text("delivered"), dm._reply_text('{"passed":true,"feedback":"done"}'),
        ], "confirm")
        first = self.run_next()
        self.assertEqual(first["status"], "paused", first.get("error"))
        self.assertEqual(first["agent_flow"]["outputs"], ["plan-one"])
        self.assertNotIn("write_file", str(self.chat.requests[0]["tools"]))
        self.assertIn("PERMISSION_DENIED", str(self.chat.requests[1]))
        self.gateway.assert_not_called()
        with self.assertRaises(UserError):
            self.app.engine.control(self.key, "resume")
        with self.assertRaises(UserError):
            self.app.engine.control(self.key, "resume", confirmation="stale")
        self.assertIsNone(self.app.engine.claim(worker_id="early"))
        token = json.loads(first["result"])["flow_confirmation"]
        self.app.engine.control(self.key, "resume", confirmation=token)
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual(task["agent_flow"]["repairs"], 1)
        self.assertIn("plan-one", str(self.chat.requests[2]))
        self.assertIn("fix-one", str(self.chat.requests[5]))
        tree = Path(json.loads(task["result"])["worktree"])
        self.assertFalse((tree / "forbidden.md").exists())
        self.assertEqual((tree / "notes.md").read_text(), "v2")
        self.assertTrue(self.gateway.called)

    def test_failed_review_resumes_without_rerunning_writer(self):
        self.start([dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
                    dm._reply_text("file ready"), dm._reply_text("malformed"),
                    dm._reply_text('{"passed":true,"feedback":"done"}')])
        task = self.run_next()
        self.assertEqual(task["status"], "failed", task.get("error"))
        self.assertEqual(task["agent_flow"]["cursor"], 1)
        self.app.engine.retry(self.key)
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual(len(self.chat.requests), 4)
        self.assertIn("file ready", str(self.chat.requests[3]))
        self.assertEqual((Path(json.loads(task["result"])["worktree"]) / "notes.md").read_text(), "v2")

    def test_manual_return_repeats_confirmation_and_expires_old_approval(self):
        self.start([dm._reply_text("first plan"), dm._reply_text("revised plan"),
                    dm._reply_tool(("write_file", {"path": "notes.md", "content": "v2"})),
                    dm._reply_text("delivered"), dm._reply_text('{"passed":true,"feedback":"done"}')], "confirm")
        first = self.run_next()
        token = json.loads(first["result"])["flow_confirmation"]
        self.app.engine.control(self.key, "resume", confirmation=token, feedback="revisit compatibility")
        second = self.run_next()
        self.assertEqual(second["agent_flow"]["outputs"], ["revised plan"])
        self.assertIn("revisit compatibility", str(self.chat.requests[1]))
        self.assertIn("first plan", str(self.chat.requests[1]))
        renewed = json.loads(second["result"])["flow_confirmation"]
        with self.assertRaises(UserError):
            self.app.engine.control(self.key, "resume", confirmation=token)
        with self.assertRaises(UserError):
            self.app.engine.control(self.key, "resume", confirmation=renewed, feedback="again")
        self.app.engine.control(self.key, "resume", confirmation=renewed)
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))

    def test_rework_stops_at_limit(self):
        self.start([dm._reply_text("submitted"),
                    dm._reply_text('{"passed":false,"feedback":"missing"}')] * 2)
        task = self.run_next()
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["agent_flow"]["repairs"], 1)
        self.gateway.assert_not_called()

    def test_independent_rejection_reopens_manual_check(self):
        self.config = replace(self.config, verifier_max_revisions=2)
        self.start([msg for v in ("v1", "v2") for msg in (
                       dm._reply_tool(("write_file", {"path": "notes.md", "content": v})),
                       dm._reply_text("submitted"))],
                   steps=[{"agent": "developer"}, {"confirm": "提交复核"}])
        self.gateway.side_effect = [dm._verdict(dm._judgment("failed", "fix wording", "file:notes.md")),
                                    dm._verdict(dm._judgment(ref="file:notes.md"))]
        for index in range(2):
            task = self.run_next()
            self.assertEqual(task["status"], "paused", task.get("error"))
            self.assertEqual(task["agent_flow"]["repairs"], index)
            self.app.engine.control(self.key, "resume", confirmation=json.loads(task["result"])["flow_confirmation"])
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))

    def test_unmanaged_task_runs_explicit_flow_and_retains_default(self):
        config = replace(self.config, executor_review_enabled=False, context_management_enabled=False,
                         evaluator_mode="rules")
        dm._init_git_repo(self.root / "repo")
        self.app = Application(self.directory, config)
        self.addCleanup(self.app.close)
        executor = self.app.workers.executor
        executor.client = dm.LocalSandboxClient()
        self.addCleanup(executor.client.close)
        executor.chat_client = Chat([dm._reply_tool(("write_file", {"path": "notes.md", "content": "done"})),
                                     dm._reply_text("file"), dm._reply_text('{"passed":true,"feedback":"done"}')])
        self.key = self.app.engine.receive(self.helper.event(agent_flow_id="develop"))["task_id"]
        task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.app.engine.receive(self.helper.event(external_id="plain", thread_key="thread:plain"))
        self.assertNotIn("agent_flow", self.app.engine.claim(worker_id="another"))

    def test_v2_independent_checks_and_confirmation_after_writing(self):
        from tests import test_execution_book_scenario as scenario
        dm._init_git_repo(self.root / "repo")
        self.config = scenario.ExecutionBookScenarioTests()._config(self.root / "repo")
        app = self.app = Application(self.directory, self.config)
        self.addCleanup(app.close)
        app.engine.router.planner = scenario.StubPlanner([scenario.scenario_proposal()])
        executor = app.workers.executor
        executor.client = dm.LocalSandboxClient()
        self.addCleanup(executor.client.close)
        calls = []
        executor.case_verifier = scenario.passing_case_verifier(calls)
        executor.chat_client = Chat([
            dm._reply_tool(("write_file", {"path": "app.py", "content": "def run():\n    return 'v2'\n"})),
            dm._reply_text("修改完成"), dm._reply_text('{"passed":true,"feedback":"done"}')])
        catalog = flows.catalog(self.directory)
        catalog["flows"][0]["nodes"].insert(1, {"confirm": "确认修改"})
        flows.save(self.directory, self.config, catalog)
        event = self.helper.event(thread_key="test:v2")
        draft = app.engine.receive(dict(event, agent_flow_id="develop"))
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        self.key = app.engine.receive(dict(event, external_id="confirm", text=confirm))["task_id"]
        first = self.run_next()
        self.assertEqual(first["status"], "paused", first.get("error"))
        self.assertEqual(calls, [])
        token = json.loads(first["result"])["flow_confirmation"]
        app.engine.control(self.key, "resume", confirmation=token)
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=scenario.final_verifier(calls, [dm._verdict(dm._judgment(ref="file:app.py"))])):
            task = self.run_next()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual([item["step_id"] for item in calls], ["S01", "FINAL"])
        self.assertEqual(len(app.engine.router.planner.calls), 1)
        self.assertEqual(len(executor.chat_client.requests), 3)
