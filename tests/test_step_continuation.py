"""Real Git, queue, checkpoints, isolated test runner and review path with deterministic models."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.application.projects import ProjectService
from super_agent.application.recheck import SnapshotRecheck
from super_agent.bootstrap.application import Application
from super_agent.domain.errors import UserError
from test_direct_model_executor import (
    FakeChatClient, LocalSandboxClient, _init_git_repo, _judgment, _reply_text, _reply_tool, _verdict,
)
import test_execution_book_scenario as scenario
from test_execution_book import StubPlanner
from tests.test_autonomous_verifier import finish


class StepChat(FakeChatClient):
    def __init__(self, *changes):
        super().__init__([])
        self.changes = changes

    def complete(self, messages, tools=None):
        index, submit = divmod(len(self.requests), 2)
        if index >= len(self.changes):
            self._replies.append(_reply_text("已完成修改和验证"))
        elif not submit:
            name, content = self.changes[index]
            self._replies.append(_reply_tool(("write_file", {"path": name, "content": content})))
        else:
            state = next(json.loads(m["content"].split("\n", 1)[1]) for m in messages
                         if m["role"] == "system" and m["content"].startswith("WORKING STATE"))
            name = self.changes[index][0]
            self._replies.append(_reply_tool(("step_complete", dict(
                step=state["current_step"]["id"], revision=state["revision"],
                artifact_refs=[name], pending_checks=["python_compile"] if name.endswith(".py") else []))))
        return super().complete(messages, tools)


class StepContinuationTests(unittest.TestCase):
    def blocked(self, more):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        repo = root / "repo"
        _init_git_repo(repo)
        cfg = replace(scenario.ExecutionBookScenarioTests()._config(repo), workspace_mode="isolated",
                      managed_workspace_root=str(root / "managed"), context_takeover_enabled=False,
                      max_attempts=1)
        sandbox = LocalSandboxClient()
        self.addCleanup(sandbox.close)
        self.app = app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        project = ProjectService(app.store, cfg, root / "state").register_project(
            project_id="projA", repository="example/demo", owner="local-user", source="manual",
            display_name="A", root_ref=str(repo))
        data = scenario.scenario_proposal()
        changes = [("app.py", "def run():\n    return 'v2'\n")]
        if more:
            data["scope"] = "修改版本记录、app.py 和 README.md"
            data["cases"].insert(0, dict(data["cases"][0], id="T0", actions=["检查版本记录"], expected="版本为 v2"))
            data["steps"][0]["requires"] = ["P0"]
            data["steps"].insert(0, dict(id="P0", requires=[], objective="记录版本",
                                         artifacts=["version.txt"], case_ids=["T0"]))
            changes.insert(0, ("version.txt", "v2\n"))
            data["cases"].append(dict(data["cases"][0], id="T2", actions=["检查 README.md"], expected="说明 v2"))
            data["steps"].append(dict(id="P2", requires=["P1"], objective="更新文档",
                                      artifacts=["README.md"], case_ids=["T2"]))
        self.planner = app.engine.router.planner = StubPlanner([data])
        self.executor = executor = app.workers.executor
        executor.client = sandbox
        executor.chat_client = StepChat(*changes)

        def fail(*args, **kwargs):
            rows = scenario.passing_case_verifier([])(*args, **kwargs)
            if more and kwargs["step"]["id"] == "S01":
                rows[0]["test_code"] = ("import unittest\nfrom pathlib import Path\nclass Version(unittest.TestCase):\n"
                                        "    def test_v(self): self.assertEqual(Path('version.txt').read_text().strip(), 'v2')\n")
                return rows
            rows[0].update(status="failed", repair_stop="protected_check", failure_kind="test_script",
                           actual="脚本执行中断", test_code=(
                               "import unittest\nclass Case(unittest.TestCase):\n"
                               "    def test_run(self):\n        import app\n        self.assertEqual(app.run(), 'v2')\n"))
            return rows

        executor.case_verifier = fail
        event = dict(source="manual", external_id="proposal", repository="example/demo", actor="local-user",
                     kind="issue", thread_key="test:continuation", project_id=project["id"],
                     text="更新 app.py 使 run() 返回 v2 并验证", addressed=True)
        draft = app.engine.receive(event)
        self.assertEqual(draft["decision"], "clarify", draft)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        self.ticket = app.engine.receive(dict(event, external_id="approved", text=confirm))["task_id"]
        self.first = app.engine.claim(worker_id="worker-1")
        app.workers.execute(self.first)
        task = self.task()
        self.assertEqual(task["status"], "blocked", task.get("error"))
        self.original = original = json.loads(task["result"])
        self.report = json.loads(Path(original["artifact"]).read_text("utf8"))
        self.before = self.completed()
        self.job = SnapshotRecheck(app.delivery, self.ticket, original["snapshot_sha256"])
        def recheck(prompt, payload, **kwargs):
            data = json.loads(payload)
            if not data["recent"]:
                return json.dumps(dict(op="run", python="import app; assert app.run() == 'v2'"))
            return json.dumps(finish(data["targets"], ["E1"]))

        reviewer = patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", side_effect=recheck)
        reviewer.start()
        self.addCleanup(reviewer.stop)
        with patch("super_agent.application.recheck.threading.Thread.start"):
            self.job.start("")

    def task(self):
        return self.app.store.task(self.ticket)["task"]

    def completed(self):
        with self.app.store.tx(write=False) as db:
            row = db.execute("SELECT state_json FROM ctx_task_states WHERE task_id=?", (self.ticket,)).fetchone()
            return json.loads(row["state_json"])["completed_steps"]

    def resume(self, more):
        self.blocked(more)
        with patch.object(self.app.engine, "wake_workers") as wake:
            self.job.run()
        self.assertEqual(self.task()["status"], "queued", json.loads(self.task()["result"])["rechecks"])
        wake.assert_called_once()
        with self.assertRaises(UserError):
            SnapshotRecheck(self.app.delivery, self.ticket, self.original["snapshot_sha256"]).start(self.job.run_id)
        if more:
            # Recover from the persisted queue without using in-memory state from the previous worker.
            cfg, client = self.app.engine.config, self.executor.client
            self.app.close()
            self.app = Application(self.root / "state", cfg)
            self.addCleanup(self.app.close)
            self.app.engine.router.planner = self.planner
            self.executor = self.app.workers.executor
            self.executor.client = client
        second = self.app.engine.claim(worker_id="worker-2")
        self.assertEqual(second["id"], self.ticket)
        self.assertEqual(second["attempt"], self.first["attempt"])
        self.assertNotEqual(second["assignment_id"], self.first["assignment_id"])
        self.assertIsNone(self.app.engine.claim(worker_id="worker-3"))
        self.executor.chat_client = StepChat(("README.md", "v2\n")) if more else FakeChatClient([])
        calls = []
        self.executor.case_verifier = scenario.passing_case_verifier(calls)
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=scenario.final_verifier(calls, [_verdict(_judgment(ref="file:app.py"))])) as gateway:
            self.app.workers.execute(second)
        task = self.task()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(gateway.call_count, 1)
        result = json.loads(task["result"])
        report = json.loads(Path(result["artifact"]).read_text("utf8"))
        self.assertEqual(report["acceptance_plan"], self.report["acceptance_plan"])
        self.assertEqual(report["resumed_from"]["step_id"], "S02" if more else "S01")
        self.assertEqual(report["resumed_from"]["next_step"], "S03" if more else None)
        self.assertEqual(report["resumed_from"]["run_id"], self.job.run_id)
        self.assertTrue(report["final_gate"]["ok"])
        state = report["context"]["state"]
        self.assertEqual(state["completed_refs"], ["S01", "S02", "S03"] if more else ["S01"])
        completed = self.completed()
        self.assertEqual(completed[-2 if more else -1]["snapshot_sha256"],
                         self.report["context_step_transitions"][-1]["evidence"]["snapshot_sha256"])
        files = self.app.engine.router.artifacts.load(self.ticket, result["snapshot_id"], result["snapshot_sha256"])
        self.assertEqual(files["app.py"], b"def run():\n    return 'v2'\n")
        self.assertTrue(Path(self.original["artifact"]).is_file())
        self.assertEqual(state["workflow"]["phase"], "ready_for_review")
        requests = self.executor.chat_client.requests
        if more:
            self.assertIn("TC03", str(requests[0]["messages"]))
            self.assertEqual(calls[0]["step_id"], "S03")
            self.assertEqual(calls[-1]["step_id"], "FINAL")
            self.assertEqual(calls[-1]["case_ids"], ["TC01", "TC02", "TC03"])
            proof = Path(self.executor.model_dir) / "rechecks" / (self.job.run_id + ".json")
            self.assertIn("case:TC01", json.loads(proof.read_bytes())["resume"]["scripts"])
            self.assertEqual(completed[:1], self.before)
            self.assertEqual(files["README.md"], b"v2\n")
            self.assertEqual(files["version.txt"], b"v2\n")
        else:
            self.assertEqual(requests, [])

    def test_remaining_steps(self):
        self.resume(True)

    def test_last_step(self):
        self.resume(False)

    def test_last_step_still_requires_final_review_and_revision(self):
        self.blocked(False)
        self.job.run()
        self.assertEqual(self.task()["status"], "queued")
        self.executor.chat_client = FakeChatClient([
            _reply_tool(("write_file", {"path": "app.py", "content": "def run():\n    return \"v2\"\n"})),
            _reply_text("已按复核意见修改"),
        ])
        calls = []
        self.executor.case_verifier = scenario.passing_case_verifier(calls)
        verdicts = [_verdict(_judgment("failed", "核对返回值", "file:app.py")), _verdict(_judgment(ref="file:app.py"))]
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", side_effect=scenario.final_verifier(calls, verdicts)):
            self.app.workers.execute(self.app.engine.claim(worker_id="worker-2"))
        task = self.task()
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual([c["step_id"] for c in calls], ["FINAL", "repair-1", "FINAL"])
        self.assertEqual(len(self.planner.calls), 1)
        self.assertEqual(json.loads(task["result"])["resumed_from"]["step_id"], "S01")

    def test_access_revoked_after_queue(self):
        self.blocked(False)
        self.job.run()
        self.assertEqual(self.task()["status"], "queued")
        with self.app.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (self.first["project_id"],))
        self.assertIsNone(self.app.engine.claim(worker_id="worker-2"))
        self.assertEqual(self.task()["status"], "failed")
        self.assertEqual(len(self.planner.calls), 1)

    def test_checkpoint_changed_before_queue(self):
        self.blocked(False)
        with self.app.store.tx() as db:
            db.execute("UPDATE ctx_checkpoints SET snapshot_sha256='stale' WHERE task_id=?", (self.ticket,))
        self.job.run()
        self.assertEqual(self.task()["status"], "blocked")
        last = json.loads(self.task()["result"])["rechecks"][-1]
        self.assertEqual(last["status"], "step_passed")
        self.assertIn("检查点", last["continuation_error"])
        self.assertIsNone(self.app.engine.claim(worker_id="worker-2"))

    def test_corrupted_proof_cannot_restart_development(self):
        self.blocked(False)
        self.job.run()
        self.assertEqual(self.task()["status"], "queued")
        path = Path(self.executor.model_dir) / "rechecks" / (self.job.run_id + ".json")
        path.write_bytes(path.read_bytes() + b" ")
        self.executor.chat_client = FakeChatClient([])
        self.app.workers.execute(self.app.engine.claim(worker_id="worker-2"))
        self.assertEqual(self.task()["status"], "blocked")
        self.assertEqual(self.executor.chat_client.requests, [])
        self.assertEqual(len(self.planner.calls), 1)
