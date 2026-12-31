"""S4 end-to-end: enabled sandbox replacement inside the real executor loop.

Drive a v2 execution-book task through Application, commit a first step (so a
checkpoint with a restorable snapshot exists), then inject a confirmed-invalid
instance failure mid tool call. Verify the executor swaps to a fresh generation,
restores verified content, retries a safe call and matches a no-fault control.
"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_direct_model_executor as dm
from test_execution_book import StubPlanner, v2_config
from test_execution_book_scenario import passing_case_verifier, final_verifier
from test_sandbox_replacement import RepoClient

from super_agent.bootstrap.application import Application
from super_agent.runtime.sandbox_replacement import SandboxInvalid
from super_agent.tools.cli.testing import snapshot


def s4_proposal():
    """Two-step v2 book: step 1 commits a snapshot, step 2 exercises recovery."""
    return {
        "goal": "更新 app.py 并新增 helper.py",
        "current": "app.py 返回 v1",
        "scope": "仅修改 app.py 与新增 helper.py",
        "delivery": "两处改动及独立验证证据",
        "questions": [],
        "requirements": [{"id": "R1", "text": "run() 返回 v2", "criteria": [
            {"id": "C1", "method": "inspect", "verify": "独立用例核对 run() 返回值",
             "expected": "run() 返回 v2"}]}],
        "cases": [
            {"id": "T1", "criterion": "C1", "preconditions": ["仓库可运行 app.py"],
             "actions": ["导入 app 并调用 run()", "断言返回值等于 v2"],
             "expected": "run() 返回 v2", "evidence": "独立用例输出与产物快照",
             "profile": "python_unittest"},
            {"id": "T2", "criterion": "C1", "preconditions": ["仓库可运行 helper.py"],
             "actions": ["导入 helper", "断言 VALUE 可用"],
             "expected": "helper.VALUE 可用", "evidence": "独立用例输出与产物快照",
             "profile": "python_unittest"},
        ],
        "steps": [
            {"id": "P1", "objective": "更新 app.py", "requires": [], "artifacts": ["app.py"],
             "case_ids": ["T1"]},
            {"id": "P2", "objective": "新增 helper.py", "requires": ["P1"],
             "artifacts": ["helper.py"], "case_ids": ["T2"]},
        ],
    }


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


class FailingClient(RepoClient):
    """RepoClient that can declare specific instances lost (all ops fail closed)."""

    def __init__(self):
        super().__init__()
        self.current_id = ""
        self.lost: set[str] = set()

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        sid = super().create_sandbox(image=image, timeout_seconds=timeout_seconds,
                                     env=env, network_policy=network_policy)
        self.current_id = sid
        return sid

    def run_command(self, sandbox_id, argv, cwd, timeout):
        if sandbox_id in self.lost:
            return {"exit_code": 1, "stdout": "",
                    "stderr": "sandbox instance invalid: instance lost"}
        return super().run_command(sandbox_id, argv, cwd, timeout)

    def download_changes(self, sandbox_id):
        if sandbox_id in self.lost:
            raise SandboxInvalid("sandbox instance invalid: instance lost")
        return super().download_changes(sandbox_id)

    def mark_current_lost(self):
        # Mark every instance created so far as lost: basic_checks / verifier can
        # create short-lived check sandboxes, so the main one is not necessarily
        # the most recently created.
        for created in self.created_sandboxes:
            self.lost.add(created["id"])


class ScriptChat(dm.FakeChatClient):
    """FakeChatClient that resolves callable turns against the live messages."""

    def complete(self, messages, tools=None):
        self.requests.append({"messages": json.loads(json.dumps(messages)),
                              "tools": json.loads(json.dumps(tools or []))})
        if not self._replies:
            raise AssertionError("ScriptChat ran out of scripted replies")
        nxt = self._replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if callable(nxt):
            nxt = nxt(messages, len(self.requests) - 1)
        # A real provider issues a unique tool_call_id per assistant turn. The
        # shared _reply_tool fixture reuses "call_1" every turn, which the P2
        # protocol gate (duplicate-ID detection, A03) correctly rejects. Mint
        # unique ids in this synthetic client so the scripted conversation stays
        # protocol-valid without weakening any production assertion.
        if isinstance(nxt, dict) and nxt.get("tool_calls"):
            turn = len(self.requests) - 1
            for index, call in enumerate(nxt["tool_calls"]):
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    call["id"] = f"s4_{turn}_{index}_{call['id']}"
        return nxt


class SandboxReplacementE2ETests(unittest.TestCase):
    def _config(self, repo: Path, **overrides):
        values = dict(
            repository="example/demo", allowed_actors=["local-user"],
            executor_mode="direct_model", executor_review_enabled=True,
            context_management_enabled=True,
            context_session_log_enabled=True,
            direct_model_sandbox_replace_enabled=True,
            direct_model_sandbox_max_replacements=1,
            evaluator_mode="model_gateway",
            evaluator_endpoint="https://evaluator.example/v1", evaluator_model="deepseek-flash",
            evaluator_api_key_env="SA_TEST_EVAL_KEY",
            executor_endpoint="https://worker.example/v1", executor_api_key_env="SA_TEST_WORKER_KEY",
            executor_model="deepseek-flash", planner_model="deepseek-v4-pro",
            verifier_model="deepseek-flash", workspace_root=str(repo),
            step_delay=0, task_timeout=60,
            mandate_permissions=("workspace.read", "workspace.write", "checks.run"),
            verifier_permissions=["workspace.read", "checks.run"],
        )
        values.update(overrides)
        return v2_config(**values)

    def _execute(self, root: Path, turns, *, enabled=True, max_replacements=1,
                 external_id="s4-e2e"):
        """Run a v2 task with injected turns; caller owns root lifetime."""
        repo = root / "repo"
        dm._init_git_repo(repo)
        cfg = self._config(repo, direct_model_sandbox_replace_enabled=enabled,
                           direct_model_sandbox_max_replacements=max_replacements,
                           artifact_store_dir=str(root / "artifacts"))
        sandbox = FailingClient()
        self.addCleanup(sandbox.close)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        planner = StubPlanner([s4_proposal()])
        app.engine.router.planner = planner
        executor = app.workers.executor
        executor.client = sandbox
        executor.chat_client = ScriptChat(turns)
        verifier_calls = []
        executor.case_verifier = passing_case_verifier(verifier_calls)
        event = {
            "source": "manual", "external_id": external_id, "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": f"test:{external_id}",
            "text": "更新 app.py 并新增 helper.py", "addressed": True,
        }
        draft = app.engine.receive(event)
        self.assertEqual(draft["decision"], "clarify", draft)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        accepted = app.engine.receive(dict(event, external_id=external_id + "-approve", text=confirm))
        self.assertEqual(accepted["decision"], "accepted", accepted)
        claimed = app.engine.claim(worker_id="w-" + external_id)
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=final_verifier([], [dm._verdict(dm._judgment(ref="file:app.py"))])):
            app.workers.execute(claimed)
        details = app.store.task(accepted["task_id"])
        result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
        report = {}
        artifact = result.get("artifact")
        if artifact and Path(artifact).exists():
            report = json.loads(Path(artifact).read_text(encoding="utf-8"))
        return {"sandbox": sandbox, "details": details, "report": report,
                "verifier_calls": verifier_calls}

    @staticmethod
    def _healthy_turns():
        return [
            dm._reply_tool(("write_file", {"path": "app.py",
                                            "content": "def run():\n    return 'v2'\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S01", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": []})),
            dm._reply_tool(("write_file", {"path": "helper.py", "content": "VALUE = 1\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S02", "revision": revision_from(m),
                "artifact_refs": ["helper.py"], "pending_checks": []})),
            dm._reply_text("完成 S4 交付"),
        ]

    @staticmethod
    def _fault_turns(sandbox):
        return [
            dm._reply_tool(("write_file", {"path": "app.py",
                                            "content": "def run():\n    return 'v2'\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S01", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": []})),
            lambda m, i: (sandbox.mark_current_lost(),
                          dm._reply_tool(("read_file", {"path": "app.py"})))[1],
            dm._reply_tool(("write_file", {"path": "helper.py", "content": "VALUE = 1\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S02", "revision": revision_from(m),
                "artifact_refs": ["helper.py"], "pending_checks": []})),
            dm._reply_text("完成 S4 交付"),
        ]

    @staticmethod
    def _final_files(report):
        worktree = Path(report["worktree"])
        return {rel: worktree.joinpath(rel).read_bytes()
                for rel in ("app.py", "helper.py") if worktree.joinpath(rel).exists()}

    # -- acceptance: enabled replacement matches the no-fault control ------
    def test_enabled_replacement_matches_no_fault_control(self):
        expected = {"app.py": b"def run():\n    return 'v2'\n", "helper.py": b"VALUE = 1\n"}
        gl = TemporaryDirectory(prefix="sa-s4-golden-")
        self.addCleanup(gl.cleanup)
        golden = self._execute(Path(gl.name), self._healthy_turns(), external_id="s4-golden")
        gold_report = golden["report"]
        self.assertIsNotNone(gold_report)
        self.assertEqual(golden["details"]["task"]["status"], "ready_for_review",
                         (golden["details"]["task"].get("error"),
                          (gold_report or {}).get("completion_error")))
        self.assertEqual(gold_report["context"]["state"]["workflow"]["steps"],
                         {"S01": "done", "S02": "done"})
        gold_files = self._final_files(gold_report)
        self.assertEqual(snapshot(gold_files), snapshot(expected))

        fl = TemporaryDirectory(prefix="sa-s4-fault-")
        self.addCleanup(fl.cleanup)
        root = Path(fl.name)
        repo = root / "repo"
        dm._init_git_repo(repo)
        cfg = self._config(repo, direct_model_sandbox_replace_enabled=True,
                           direct_model_sandbox_max_replacements=1,
                           artifact_store_dir=str(root / "artifacts"))
        sandbox = FailingClient()
        self.addCleanup(sandbox.close)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        planner = StubPlanner([s4_proposal()])
        app.engine.router.planner = planner
        executor = app.workers.executor
        executor.client = sandbox
        executor.chat_client = ScriptChat(self._fault_turns(sandbox))
        executor.case_verifier = passing_case_verifier([])
        event = {
            "source": "manual", "external_id": "s4-fault", "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": "test:s4fault",
            "text": "更新 app.py 并新增 helper.py", "addressed": True,
        }
        draft = app.engine.receive(event)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        accepted = app.engine.receive(dict(event, external_id="s4-fault-approve", text=confirm))
        claimed = app.engine.claim(worker_id="w-s4fault")
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=final_verifier([], [dm._verdict(dm._judgment(ref="file:app.py"))])):
            app.workers.execute(claimed)
        details = app.store.task(accepted["task_id"])
        result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
        report = {}
        artifact = result.get("artifact")
        if artifact and Path(artifact).exists():
            report = json.loads(Path(artifact).read_text(encoding="utf-8"))

        self.assertIsNotNone(report)
        self.assertEqual(details["task"]["status"], "ready_for_review",
                         (details["task"].get("error"), (report or {}).get("completion_error")))
        self.assertEqual(report["context"]["state"]["workflow"]["steps"],
                         {"S01": "done", "S02": "done"})
        self.assertEqual(self._final_files(report), gold_files)
        replace = report["sandbox_replace"]
        self.assertTrue(replace["enabled"])
        self.assertGreaterEqual(replace["attempts"], 1)
        self.assertGreaterEqual(len(replace["replacements"]), 1)
        self.assertGreaterEqual(int(replace["generation"]), 2)
        allowed = [e for e in replace["events"] if e.get("allowed")]
        self.assertTrue(allowed, replace["events"])
        self.assertEqual(allowed[0]["reason"], "confirmed_invalid_instance")
        self.assertTrue(any(t.get("interrupted_at") == "read_only_request"
                            for t in replace["trace"]), replace["trace"])
        adopted = sandbox.raw_files(replace["replacements"][-1])
        self.assertEqual({rel: adopted[rel] for rel in expected}, expected)

    # -- unknown side effect: zero blind retry ----------------------------
    def test_unknown_side_effect_is_not_blindly_retried(self):
        tl = TemporaryDirectory(prefix="sa-s4-unknown-")
        self.addCleanup(tl.cleanup)
        root = Path(tl.name)
        turns = [
            dm._reply_tool(("write_file", {"path": "app.py",
                                            "content": "def run():\n    return 'v2'\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S01", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": []})),
            None,  # replaced below with a closure capturing the sandbox
            dm._reply_text("完成"),
        ]
        repo = root / "repo"
        dm._init_git_repo(repo)
        cfg = self._config(repo, direct_model_sandbox_replace_enabled=True,
                           artifact_store_dir=str(root / "artifacts"))
        sandbox = FailingClient()
        self.addCleanup(sandbox.close)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        planner = StubPlanner([s4_proposal()])
        app.engine.router.planner = planner
        executor = app.workers.executor
        executor.client = sandbox
        # A write to a path absent from upload_bundle is an unknown side effect:
        # even after a confirmed instance loss it must not be blindly retried.
        turns[2] = lambda m, i: (sandbox.mark_current_lost(),
                                 dm._reply_tool(("write_file", {
                                     "path": "extra.txt", "content": "side effect"})))[1]
        executor.chat_client = ScriptChat(turns)
        executor.case_verifier = passing_case_verifier([])
        event = {
            "source": "manual", "external_id": "s4-unknown", "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": "test:s4unknown",
            "text": "更新 app.py 并新增 helper.py", "addressed": True,
        }
        draft = app.engine.receive(event)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        accepted = app.engine.receive(dict(event, external_id="s4-unknown-approve", text=confirm))
        claimed = app.engine.claim(worker_id="w-s4unknown")
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=final_verifier([], [dm._verdict(dm._judgment(ref="file:app.py"))])):
            app.workers.execute(claimed)
        details = app.store.task(accepted["task_id"])
        result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
        report = {}
        artifact = result.get("artifact")
        if artifact and Path(artifact).exists():
            report = json.loads(Path(artifact).read_text(encoding="utf-8"))
            replace = report.get("sandbox_replace", {})
            self.assertEqual(len(replace.get("replacements") or []), 0, replace)
            self.assertFalse(any(e.get("allowed") for e in replace.get("events", [])),
                             replace.get("events"))

    # -- replacement limit: explicit block reason -------------------------
    def test_replacement_limit_blocks_with_explicit_reason(self):
        tl = TemporaryDirectory(prefix="sa-s4-limit-")
        self.addCleanup(tl.cleanup)
        root = Path(tl.name)
        turns = [
            dm._reply_tool(("write_file", {"path": "app.py",
                                            "content": "def run():\n    return 'v2'\n"})),
            lambda m, i: dm._reply_tool(("step_complete", {
                "step": "S01", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": []})),
            # First confirmed loss: replacement allowed (1/1).
            None,
            # Second confirmed loss on the adopted sandbox: limit reached.
            None,
            dm._reply_text("完成"),
        ]
        repo = root / "repo"
        dm._init_git_repo(repo)
        cfg = self._config(repo, direct_model_sandbox_replace_enabled=True,
                           direct_model_sandbox_max_replacements=1,
                           artifact_store_dir=str(root / "artifacts"))
        sandbox = FailingClient()
        self.addCleanup(sandbox.close)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        planner = StubPlanner([s4_proposal()])
        app.engine.router.planner = planner
        executor = app.workers.executor
        executor.client = sandbox
        turn_lost = lambda m, i: (sandbox.mark_current_lost(),
                                  dm._reply_tool(("read_file", {"path": "app.py"})))[1]
        turns[2], turns[3] = turn_lost, turn_lost
        executor.chat_client = ScriptChat(turns)
        executor.case_verifier = passing_case_verifier([])
        event = {
            "source": "manual", "external_id": "s4-limit", "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": "test:s4limit",
            "text": "更新 app.py 并新增 helper.py", "addressed": True,
        }
        draft = app.engine.receive(event)
        confirm = draft["clarification_prompt"].split("「")[-1].split("」")[0]
        accepted = app.engine.receive(dict(event, external_id="s4-limit-approve", text=confirm))
        claimed = app.engine.claim(worker_id="w-s4limit")
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=final_verifier([], [dm._verdict(dm._judgment(ref="file:app.py"))])):
            app.workers.execute(claimed)
        details = app.store.task(accepted["task_id"])
        result = json.loads(details["task"]["result"]) if details["task"].get("result") else {}
        artifact = result.get("artifact")
        report = json.loads(Path(artifact).read_text(encoding="utf-8")) if artifact and Path(artifact).exists() else {}
        replace = report.get("sandbox_replace", {})
        self.assertEqual(replace.get("attempts"), 1)
        self.assertEqual(len(replace.get("replacements") or []), 1)
        self.assertTrue(any("replacement_limit_reached" in str(e.get("reason", ""))
                            for e in replace.get("events", [])), replace.get("events"))


if __name__ == "__main__":
    unittest.main()
