"""End-to-end v2 execution book scenario through the real Application event entry (V01/V10/V13)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.application import execution_book as book
from super_agent.bootstrap.application import Application
from super_agent.tools.cli.testing import snapshot

from test_direct_model_executor import (
    FakeChatClient, LocalSandboxClient, _init_git_repo, _judgment, _reply_text,
    _reply_tool, _verdict,
)
from test_execution_book import StubPlanner, v2_config


def scenario_proposal():
    return {
        "goal": "更新 app.py 使 run() 返回 v2",
        "current": "app.py 目前返回 v1",
        "scope": "仅修改 app.py，保留现有接口",
        "delivery": "app.py 改动及独立验证证据",
        "questions": [],
        "requirements": [{"id": "R1", "text": "run() 返回 v2", "criteria": [
            {"id": "C1", "method": "inspect", "verify": "运行独立用例核对 run() 返回值",
             "expected": "run() 返回 v2"}]}],
        "cases": [{"id": "T1", "criterion": "C1", "preconditions": ["仓库可运行 app.py"],
                   "actions": ["导入 app 并调用 run()", "断言返回值等于 v2"],
                   "expected": "run() 返回 v2", "evidence": "独立用例输出与产物快照",
                   "profile": "python_unittest"}],
        "steps": [{"id": "P1", "objective": "修改 app.py 并运行回归验证",
                   "requires": [], "artifacts": ["app.py"], "case_ids": ["T1"]}],
    }


def final_verifier(calls, replies):
    """Model double returning one explicit Verifier decision for all requested targets."""
    pending = iter(replies)

    def respond(prompt, payload, **kwargs):
        data = json.loads(payload)
        targets = [key for key in data["targets"] if key.startswith("TC")]
        calls.append(dict(step_id=data["scope"], case_ids=targets))
        answer = json.loads(next(pending))
        answer["items"].extend(dict(answer["items"][0], id=key) for key in targets)
        return json.dumps(answer)

    return respond


def passing_case_verifier(calls):
    """Stub independent verifier: one passed record per required case on the current snapshot."""
    def verify(config, client, gateway, *, files, baseline, plan, step, permissions, cancelled):
        calls.append({"step_id": step.get("id"), "case_ids": list(step.get("case_ids") or [])})
        current = snapshot(files)
        rows = []
        for case_id in step.get("case_ids") or []:
            rows.append({
                "case_id": case_id, "status": "passed", "snapshot_sha256": current,
                "actual": "独立用例通过", "profile": "python_unittest",
                "evidence_ref": f"case:{case_id}:1", "executor": "independent_verifier",
                "at": "2026-12-17T00:00:00Z",
            })
        return rows
    return verify


class SubmissionWorker(FakeChatClient):
    """Use the revision and step actually projected to the Worker."""

    def complete(self, messages, tools=None):
        answer = super().complete(messages, tools)
        state = json.loads(messages[1]["content"].split("\n", 1)[1])
        for i, call in enumerate(answer.get("tool_calls", [])):
            call["id"] = f"call_{len(self.requests)}_{i}"
            if call["name"] == "step_complete":
                call["arguments"] = json.dumps(dict(step=state["current_step"]["id"], revision=state["revision"],
                                                     artifact_refs=["START.md"], pending_checks=[]))
        return answer


class ExecutionBookScenarioTests(unittest.TestCase):
    def _config(self, repo: Path):
        return v2_config(
            workspace_root=str(repo), workers=1,
            evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_provider="openai_compatible",
            executor_endpoint="https://worker.example/v1",
            opensandbox_domain="http://127.0.0.1:8080",
            opensandbox_image="python:3.12-slim",
            opensandbox_network_policy="deny_all",
            opensandbox_timeout_seconds=120,
            executor_max_steps=8, executor_max_tokens=2048,
            verifier_permissions=["workspace.read", "checks.run"],
            mandate_permissions=("workspace.read", "workspace.write", "checks.run", "commands.run"),
            verifier_max_revisions=2,
        )

    def _run(self, root: Path, chat_replies, gateway_replies, *, autonomous=False, **limits):
        repo = root / "repo"
        _init_git_repo(repo)
        cfg = replace(self._config(repo), **limits)
        sandbox = LocalSandboxClient()
        self.addCleanup(sandbox.close)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        proposal = scenario_proposal()
        if autonomous:
            proposal["cases"][0]["profile"] = "verifier"
        planner = StubPlanner([proposal])
        app.engine.router.planner = planner
        executor = app.workers.executor
        executor.client = sandbox
        executor.chat_client = (chat_replies if isinstance(chat_replies, FakeChatClient)
                                else FakeChatClient(chat_replies))
        verifier_calls = []
        if not autonomous:
            executor.case_verifier = passing_case_verifier(verifier_calls)
        event = {
            "source": "manual", "external_id": "v2-1", "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": "test:v2",
            "text": "更新 app.py 使 run() 返回 v2 并验证", "addressed": True,
        }
        draft = app.engine.receive(event)
        self.assertEqual(draft["decision"], "clarify", draft)
        self.assertIsNone(draft["task_id"])
        self.assertEqual(len(planner.calls), 1)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        self.assertTrue(confirm.startswith("确认需求 V1-"))
        accepted = app.engine.receive(dict(event, external_id="v2-confirm", text=confirm))
        self.assertEqual(accepted["decision"], "accepted", accepted)
        claimed = app.engine.claim(worker_id="w-v2")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], accepted["task_id"])
        self.assertEqual(len(planner.calls), 1, "approval must not call the planner again")
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=gateway_replies if autonomous else final_verifier(verifier_calls, gateway_replies)) as gateway:
            app.workers.execute(claimed)
        details = app.store.task(accepted["task_id"])
        report = None
        result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
        if result.get("artifact") and Path(result["artifact"]).exists():
            report = json.loads(Path(result["artifact"]).read_text(encoding="utf-8"))
        return {
            "app": app, "planner": planner, "executor": executor, "gateway": gateway,
            "details": details, "report": report, "verifier_calls": verifier_calls,
            "claimed": claimed,
        }

    def test_missing_artifact_at_limit_gets_repaired_and_rechecked_before_delivery(self):
        from tests.test_autonomous_verifier import finish
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        def submit():
            return _reply_tool(("step_complete", {}))

        worker = SubmissionWorker([
            _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'v2'"})),
            submit(),
            _reply_tool(("write_file", {"path": "START.md", "content": "Open the app"})),
            submit(),
        ])
        run = self._run(Path(tmp.name), worker, [
            json.dumps(finish(["TC01"], ["file:START.md"])),
            json.dumps(finish(["TC01", "AC01"], ["file:START.md"])),
        ], autonomous=True, executor_max_steps=2, executor_step_repair_calls=2, verifier_max_revisions=0)
        task, report = run["details"]["task"], run["report"]
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual((report["steps"], report["step_repair_calls"]), (4, 2))
        self.assertEqual(run["gateway"].call_count, 2)
        rejected, accepted = report["context_step_transitions"]
        self.assertEqual(rejected["finalized"]["reason_code"], "ARTIFACT_REFS_MISSING")
        self.assertEqual(rejected["finalized"]["missing"], ["START.md"])
        self.assertFalse(rejected["evidence"]["case_results"])
        self.assertTrue(accepted["finalized"]["ok"])
        self.assertEqual(accepted["evidence"]["snapshot_sha256"], report["evaluator_review"]["snapshot_sha256"])
        states = [json.loads(req["messages"][1]["content"].split("\n", 1)[1]) for req in worker.requests]
        self.assertEqual([s["max_calls_left_including_this"] for s in states], [2, 1, 2, 1])
        self.assertEqual([s["step_repair"]["active"] for s in states], [False, False, True, True])
        self.assertTrue(worker.requests[2]["tools"])
        self.assertIn("missing artifact refs", str(worker.requests[2]["messages"]))
        self.assertNotIn("missing required case evidence", str(worker.requests[2]["messages"]))

    def test_repeated_invalid_submissions_never_refill_repair_calls(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        worker = SubmissionWorker([_reply_tool(("step_complete", {})) for _ in range(3)])
        run = self._run(Path(tmp.name), worker, [], autonomous=True,
                        executor_max_steps=1, executor_step_repair_calls=2)
        task, report = run["details"]["task"], run["report"]
        self.assertEqual(task["status"], "blocked", task.get("error"))
        self.assertEqual(report["stop_reason"], "step_repair_exhausted")
        self.assertIn("START.md", task["error"])
        self.assertEqual(report["step_recovery"]["used"], 2)
        self.assertEqual(len(worker.requests), 3)
        run["gateway"].assert_not_called()

    def test_late_missing_file_then_text_revision_share_one_repair_allowance(self):
        from tests.test_autonomous_verifier import finish
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        worker = SubmissionWorker([
            _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'v2'"})),
            *[_reply_tool(("read_file", {"path": "app.py" if i % 2 else "README.md"})) for i in range(21)],
            _reply_tool(("step_complete", {})),
            _reply_text("请验收"),
            _reply_tool(("write_file", {"path": "START.md", "content": "Run the app"})),
            _reply_tool(("step_complete", {})),
            _reply_text("已补充启动说明"),
        ])
        run = self._run(Path(tmp.name), worker, [
            json.dumps(finish(["TC01"], ["file:app.py"], "revise", "failed", actual="launch notes missing")),
            json.dumps(finish(["TC01"], ["file:START.md"])),
            json.dumps(finish(["TC01", "AC01"], ["file:START.md"])),
        ], autonomous=True, executor_max_steps=24, verifier_max_revisions=0)
        task, report = run["details"]["task"], run["report"]
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual((report["steps"], report["step_repair_calls"]), (27, 3))
        requests = worker.requests[22:]
        states = [json.loads(r["messages"][1]["content"].split("\n", 1)[1]) for r in requests]
        self.assertEqual([s["max_calls_left_including_this"] for s in states], [2, 6, 5, 4, 1])
        self.assertEqual([s["step_repair"]["reason_code"] for s in states],
                         ["", "ARTIFACT_REFS_MISSING", "VERIFIER_REVISION", "VERIFIER_REVISION", ""])
        self.assertIn("START.md", str(requests[1]["messages"]))
        self.assertIn("launch notes missing", str(requests[2]["messages"]))
        self.assertNotIn("launch notes missing", str(requests[-1]["messages"]))
        self.assertFalse(requests[-1]["tools"])

    def test_one_verifier_can_request_step_revision_and_use_new_evidence_at_delivery(self):
        from tests.test_autonomous_verifier import finish
        action = json.dumps(dict(op="run", python="import app; print(app.run()); assert app.run()=='v2'"))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repaired = _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'v2'"}))
        repaired["tool_calls"][0]["id"] = "call_repair"
        result = self._run(Path(tmp.name), [
            _reply_tool(("write_file", {"path": "app.py", "content": "def run(): return 'draft'"})),
            _reply_text("提交"),
            repaired,
            _reply_text("修复后提交"),
        ], [
            action, json.dumps(finish(["TC01"], ["E1"], "revise", "failed")),
            action, json.dumps(finish(["TC01"], ["E1"])),
            json.dumps(finish(["TC01", "AC01"], ["E1"])),
        ], autonomous=True, executor_max_steps=2, executor_step_repair_calls=2)
        task, report = result["details"]["task"], result["report"]
        self.assertEqual(task["status"], "ready_for_review", task.get("error"))
        self.assertEqual(result["gateway"].call_count, 5)
        self.assertEqual(report["step_repair_calls"], 2)
        self.assertTrue(report["context_metrics"][2]["step_repair"])
        attempts = report["context_step_transitions"]
        self.assertEqual([r["request"]["step_id"] for r in attempts], ["S01", "S01"])
        self.assertTrue(all("instruction_version" in r["request"] for r in attempts))
        self.assertEqual([r["evidence"]["verifier"]["decision"] for r in attempts], ["revise", "pass"])
        before, after = [r["evidence"]["verifier"]["records"]["E1"] for r in attempts]
        self.assertNotEqual(before["snapshot_sha256"], after["snapshot_sha256"])
        self.assertEqual([before["result"]["exit_code"], after["result"]["exit_code"]], [1, 0])
        self.assertEqual(report["evaluator_review"]["verifier"]["records"]["E1"], after)

    def test_v01_v10_approved_v2_task_runs_through_worker_and_independent_review(self):
        tmp = TemporaryDirectory(prefix="sa-v2-scenario-")
        self.addCleanup(tmp.cleanup)
        if True:
            run = self._run(
                Path(tmp.name),
                chat_replies=[
                    _reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"})),
                    _reply_text("已将 app.py 的 run() 更新为返回 v2"),
                ],
                gateway_replies=[_verdict(_judgment(ref="file:app.py"))],
            )
            details, report = run["details"], run["report"]
            self.assertIsNotNone(report)
            self.assertEqual(details["task"]["status"], "ready_for_review",
                             (details["task"].get("error"), (report or {}).get("completion_error")))
            # Planner (Pro) called exactly once at initial planning; zero after approval.
            self.assertEqual(len(run["planner"].calls), 1)
            self.assertEqual(run["gateway"].call_count, 1)
            # Worker requests carry the current step's full approved case text.
            requests = run["executor"].chat_client.requests
            self.assertTrue(requests)
            first_messages = requests[0]["messages"]
            briefs = [m["content"] for m in first_messages
                      if m["role"] == "system" and m["content"].startswith("APPROVED STEP REQUIREMENTS ")]
            self.assertEqual(len(briefs), 1)
            self.assertIn("TC01", briefs[0])
            self.assertIn("导入 app 并调用 run()", briefs[0])
            self.assertIn("run() 返回 v2", briefs[0])
            # The approved plan is persisted and projected; per-case evidence is recorded.
            self.assertEqual(report["acceptance_plan"]["schema_version"], 2)
            workflow = report["context"]["state"]["workflow"]
            self.assertEqual(workflow["phase"], "ready_for_review")
            self.assertEqual(workflow["steps"], {"S01": "done"})
            with run["app"].store.tx(write=False) as db:
                recorded = db.execute(
                    "SELECT b.body FROM interaction_events e JOIN interaction_contents c "
                    "ON c.interaction_id=e.interaction_id JOIN interaction_bodies b "
                    "ON b.content_ref=c.content_ref AND b.version=c.version "
                    "WHERE e.task_id=? AND e.kind='step.passed'", (details["task"]["id"],)).fetchall()
            self.assertEqual([json.loads(row["body"])["step_id"] for row in recorded], ["S01"])
            self.assertEqual(workflow["cases"], {"TC01": "passed"})
            verification = report["verification"]
            self.assertEqual(verification["cases"], {"TC01": "passed"})
            self.assertTrue(verification["final_gate"]["ok"])
            completed = report["verification"]["steps"]
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["step_id"], "S01")
            rows = completed[0]["case_results"]
            self.assertEqual([row["case_id"] for row in rows], ["TC01"])
            self.assertEqual(rows[0]["status"], "passed")
            self.assertEqual(rows[0]["executor"], "independent_verifier")
            self.assertEqual(report["context"]["state"]["completed_refs"], ["S01"])
            self.assertEqual([call["step_id"] for call in run["verifier_calls"]], ["S01", "FINAL"])
            self.assertEqual([call["case_ids"] for call in run["verifier_calls"]], [["TC01"], ["TC01"]])
            final_cases = [row for row in report["evaluator_review"]["checks"] if row.get("case_id")]
            self.assertEqual([row["case_id"] for row in final_cases], ["TC01"])
            self.assertEqual(final_cases[0]["snapshot_sha256"], report["evaluator_review"]["snapshot_sha256"])
            # The delivered worktree really changed app.py.
            self.assertIn("return 'v2'", (Path(report["worktree"]) / "app.py").read_text(encoding="utf-8"))

    def test_v13_review_rejection_creates_repair_round_then_approves(self):
        tmp = TemporaryDirectory(prefix="sa-v2-repair-")
        self.addCleanup(tmp.cleanup)
        if True:
            run = self._run(
                Path(tmp.name),
                chat_replies=[
                    _reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2-draft'\n"})),
                    _reply_text("初版修改完成"),
                    _reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"})),
                    _reply_text("按复核意见完成整改"),
                ],
                gateway_replies=[
                    _verdict(_judgment("failed", "返回值仍需与预期一致", "file:app.py")),
                    _verdict(_judgment(ref="file:app.py")),
                ],
            )
            details, report = run["details"], run["report"]
            self.assertIsNotNone(report)
            self.assertEqual(details["task"]["status"], "ready_for_review",
                             (details["task"].get("error"), (report or {}).get("completion_error")))
            self.assertEqual(len(run["planner"].calls), 1)
            self.assertEqual(run["gateway"].call_count, 2)
            history = report["review_history"]
            self.assertEqual(len(history), 2)
            self.assertFalse(history[0]["approved"])
            self.assertTrue(history[1]["approved"])
            # Repair step inherited the failed case and was re-verified independently.
            self.assertEqual([call["step_id"] for call in run["verifier_calls"]], ["S01", "FINAL", "repair-1", "FINAL"])
            self.assertEqual([call["case_ids"] for call in run["verifier_calls"]],
                             [["TC01"], ["TC01"], ["TC01"], ["TC01"]])
            workflow = report["context"]["state"]["workflow"]
            self.assertEqual(workflow["phase"], "ready_for_review")
            self.assertEqual(workflow["round"], 2)
            self.assertEqual(workflow["steps"]["S01"], "done")
            self.assertEqual(workflow["steps"]["repair-1"], "done")
            self.assertEqual(workflow["cases"], {"TC01": "passed"})
            completed = report["verification"]["steps"]
            self.assertEqual([item["step_id"] for item in completed], ["S01", "repair-1"])
            self.assertEqual(completed[1]["case_results"][0]["case_id"], "TC01")
            self.assertEqual(completed[1]["case_results"][0]["status"], "passed")
            self.assertEqual(report["context"]["state"]["completed_refs"], ["S01", "repair-1"])
            self.assertEqual(report["verification"]["final_gate"]["ok"], True)
            self.assertIn("return 'v2'", (Path(report["worktree"]) / "app.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
