"""Skill lifecycle, prompt boundaries, least-privilege role trials and frozen task behavior."""
import base64
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
import zipfile

from super_agent import agent_flows as flows, model_management as models, skill_library as library
from super_agent.bootstrap.application import Application
from super_agent.domain.errors import ModelSettingsConflict, UserError
from super_agent.runtime.role_session import RoleSession
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget
from super_agent.web_api import operations
from tests import test_direct_model_executor as dm
from tests.test_agent_flows import Chat


SOURCE = "---\nname: example\ndescription: >-\n  An example\n  for testing\n---\nPrivate document marker"
SCRIPT = b"raise RuntimeError('never run')"


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as package:
        for path, raw in files.items():
            package.writestr(path, raw)
    return base64.b64encode(stream.getvalue()).decode()


def system(tools, writable):
    return "Host policy"


class SkillTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = dm.DirectModelExecutorTests()._config(self.root / "repo")
        self.directory = self.root / "state"
        self.directory.mkdir()

    def change(self, action, **kwargs):
        revision = library.catalog(self.directory)["revision"]
        return library.manage(self.directory, dict(action=action, revision=revision, **kwargs))

    def imported(self):
        data = self.change("import", zip=archive({"skill/SKILL.md": SOURCE, "skill/scripts/idle.py": SCRIPT,
                                                  "skill/references/help.md": "test reference"}))
        return data["skills"][-1]

    def test_crud_rollback_reference_and_legacy_config(self):
        old = flows.catalog(self.directory)
        self.assertTrue(library.catalog(self.directory)["skills"])
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertTrue(all("skills" not in role for role in old["agents"]))
        created = self.change("save", name="测试", description="说明", instructions="original")
        skill = created["skills"][-1]
        key = skill["id"]
        self.change("save", id=key, name="测试", description="说明", instructions="updated")
        with self.assertRaises(ModelSettingsConflict):
            library.manage(self.directory, dict(action="delete", id=key, revision=created["revision"]))
        self.change("rollback", id=key, version=skill["version"])
        self.assertEqual(self.change("load", id=key)["instructions"], "original")
        old["agents"][0]["skills"] = [{"id": key, "mode": "auto"}]
        saved = flows.save(self.directory, self.cfg, old)
        self.assertEqual(library.catalog(self.directory)["skills"][-1]["used_by"], [old["agents"][0]["name"]])
        with self.assertRaises(UserError):
            self.change("delete", id=key)
        del saved["agents"][0]["skills"]
        flows.save(self.directory, self.cfg, saved)
        self.change("delete", id=key)
        self.assertEqual(flows.catalog(self.directory)["agents"], saved["agents"])

    def test_archive_roundtrip_and_untrusted_paths(self):
        skill = self.imported()
        self.assertEqual(skill["description"], "An example for testing")
        out = self.change("export", id=skill["id"])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(out["zip"]))) as package:
            self.assertEqual(package.read("SKILL.md"), SOURCE.encode())
            self.assertEqual(package.read("scripts/idle.py"), SCRIPT)
        self.assertFalse((self.directory / "scripts").exists())
        folder = self.change("import", files={"folder/SKILL.md": base64.b64encode(
            SOURCE.replace("name: example", "name: 二号").encode()).decode()})
        self.assertEqual(folder["skills"][-1]["name"], "二号")
        link = zipfile.ZipInfo("assets/link")
        link.external_attr = 0o120777 << 16
        for file in ("../outside", "references/../a", "scripts/evil:ads", "C:/x", "assets/.env", link):
            with self.subTest(file=file), self.assertRaises(UserError):
                self.change("import", zip=archive({"SKILL.md": SOURCE.replace("example", "different"), file: "x"}))
        with self.assertRaises(UserError):
            self.change("import", zip=archive({"SKILL.md": SOURCE, "assets/large": b"x" * (1024 * 1024)}))
        self.assertEqual(library.catalog(self.directory), folder)

    def resolve(self, agent, prompt="", cfg=None):
        with models.model_session(self.directory, cfg or self.cfg) as ctx:
            return flows.resolve_agent(ctx, agent, ctx.choose("executor"), prompt, pin=True)

    def test_dynamic_explicit_and_frozen_skills(self):
        skill = self.imported()
        data = flows.catalog(self.directory)
        role = next(a for a in data["agents"] if a["id"] == "developer")
        role.update(skills=[dict(id=skill["id"], mode="auto")], output="handoff marker")
        flows.save(self.directory, self.cfg, data)
        with models.model_session(self.directory, self.cfg) as ctx:
            ref = flows.freeze(ctx, "develop", ctx.choose("executor"))
        self.assertNotIn("Private document marker", str(ref))
        self.assertNotIn("handoff marker", str(ref))
        self.change("save", id=skill["id"], name="example", description="new", instructions="new version")
        frozen = flows.frozen(self.directory, ref)["nodes"][0]
        session = RoleSession(frozen, self.directory, [], True, None)
        instruction, prompt = session.prompts(system, "request")
        self.assertIn("handoff marker", instruction)
        self.assertIn("An example", prompt)
        self.assertNotIn("Private document marker", prompt)
        self.assertFalse(json.loads(session.dispatch("load_skill", {"id": "review"}))["ok"])
        self.assertIn("Private document marker", session.dispatch("load_skill", {"id": skill["id"]}))
        self.assertNotIn("never run", session.dispatch("load_skill", {"id": skill["id"], "path": "scripts/idle.py"}))
        self.assertIn("test reference", session.dispatch("load_skill", {
            "id": skill["id"], "path": "references/help.md"}))
        self.assertEqual(len(session.trace["skills"]), 1)
        for mode, request, active in (("always", "", True), ("manual", "/example", True),
                                      ("manual", "/example-extra", False), ("manual", "", False)):
            role["skills"][0]["mode"] = mode
            trial = RoleSession(self.resolve(role, request), self.directory, [], True, None)
            _, prompt = trial.prompts(system, "request")
            self.assertEqual("new version" in prompt, active)
            self.assertEqual(bool(trial.trace["skills"]), active)
            if not active:
                self.assertFalse(trial.schemas)
                self.assertIn("PERMISSION_DENIED", trial.dispatch("load_skill", {"id": skill["id"]}))

    def test_tool_intersection_and_mcp_policy_pin(self):
        policy = dict(description="Look up documentation", permissions=["workspace.read"],
                      parameters={"type": "object", "properties": {}})
        server = dict(enabled=True, command=str(self.root / "test"), allowed_tools=["lookup"], tools={"lookup": policy})
        cfg = replace(self.cfg, mcp_enabled=True, mcp_servers={"docs": server},
                      mandate_permissions=("workspace.read", "mcp.access"))
        role = flows.catalog(self.directory)["agents"][0]
        role.update(tools=["list_files"], mcp=["mcp_docs_lookup"])
        node = self.resolve(role, cfg=cfg)
        seen = []
        names = ["list_files", "read_file", "write_file", "mcp_docs_lookup", "mcp_other"]
        tools = [dict(function=dict(name=n)) for n in names]
        def dispatch(name, args):
            seen.append(name)
            return "ok"
        for config, schemas, expected in ((cfg, tools, ["list_files", "mcp_docs_lookup"]),
                                          (cfg, tools[:2], ["list_files"]),
                                          (replace(cfg, executor_review_enabled=True, evaluator_mode="model_gateway"),
                                           tools, ["list_files"])):
            seen.clear()
            session = RoleSession(node, self.directory, schemas, True, dispatch, remote=flows.remote_tools(config))
            for key in names:
                session.dispatch(key, {})
            self.assertEqual(seen, expected)
        server["command"] += "2"
        session = RoleSession(node, self.directory, tools, True, dispatch, remote=flows.remote_tools(cfg))
        self.assertIn("PERMISSION_DENIED", session.dispatch("mcp_docs_lookup", {}))
        for changes in (dict(tools=["write_file"]), dict(tools=["run_command"]), dict(mcp=["mcp_other"]),
                        dict(skills=[{"id": "missing", "mode": "auto"}])):
            data = flows.catalog(self.directory)
            data["agents"][0].update(changes)
            with self.assertRaises(UserError):
                flows.save(self.directory, cfg, data)

    def test_role_limit_keeps_ledger_policy_and_counts_across_roles(self):
        def worker(configured=0):
            return WorkerBudget(self.root / "trial.db", "job", replace(self.cfg, executor_task_tokens=configured))
        self.assertIsNone(worker().task_byte_limit(100))
        first = worker().with_token_default(500)
        self.assertEqual(first.config.executor_task_tokens, 0)
        first.reserve(100, 100)
        with self.assertRaisesRegex(BudgetExceeded, "task_tokens"):
            worker().with_token_default(500).reserve(100, 100)
        self.assertEqual(worker(400).with_token_default(500).token_limit, 400)
        self.assertEqual(worker(1000).with_token_default(500).token_limit, 1000)
        self.assertIsNone(worker().task_byte_limit(100))

    def test_unsaved_trial_uses_selected_http_model_and_no_workspace_tools(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                reply = dict(choices=[dict(message=dict(role="assistant", content="OK"))],
                             usage=dict(prompt_tokens=40, completion_tokens=2))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        dm._init_git_repo(self.root / "repo")
        cfg = replace(self.cfg, evaluator_endpoint=f"http://127.0.0.1:{server.server_port}/v1")
        app = Application(self.directory, cfg)
        self.addCleanup(app.close)
        role = flows.catalog(self.directory)["agents"][0]
        role.update(provider="deepseek", model="chosen-model", tools=[])
        answer = operations.settings(app, "agent-test", dict(agent=role, prompt="check"))
        self.assertEqual(answer["output"], "OK")
        self.assertEqual(answer["prompt_tokens"], 40)
        self.assertEqual(requests[0]["model"], "chosen-model")
        self.assertFalse(requests[0].get("tools"))
        self.assertEqual(len(requests), 1)

    def test_isolated_trial_runs_actual_loop_and_reports_usage(self):
        dm._init_git_repo(self.root / "repo")
        app = Application(self.directory, self.cfg)
        self.addCleanup(app.close)
        role = flows.catalog(self.directory)["agents"][2]
        role.update(skills=[dict(id="testing", mode="auto")], output="must list changed files")
        before = app.store.tasks()
        chat = Chat([dm._reply_tool(("load_skill", {"id": "testing"})),
                     dm._reply_tool(("write_file", {"path": "scratch.txt", "content": "unique content"})),
                     dm._reply_tool(("read_file", {"path": "scratch.txt"})),
                     dm._reply_text("completed")])
        with patch("super_agent.runtime.agent_test.worker_chat", return_value=chat):
            answer = operations.settings(app, "agent-test", dict(agent=role, prompt="build"))
        self.assertEqual(answer["status"], "completed")
        self.assertEqual(answer["tools"], ["load_skill", "write_file", "read_file"])
        self.assertEqual(answer["skills"][0]["name"], "测试用例设计")
        self.assertEqual(answer["model"]["model"], self.cfg.executor_model)
        self.assertIn("unique content", str(chat.requests[-1]["messages"][-1]))
        self.assertIn("must list changed files", str(chat.requests[0]))
        self.assertEqual(answer["prompt_tokens"] + answer["completion_tokens"], 480)
        self.assertEqual(before, app.store.tasks())
        self.assertFalse(list(self.root.rglob("scratch.txt")))
        self.assertFalse((self.directory / "agent-flows.json").exists())
