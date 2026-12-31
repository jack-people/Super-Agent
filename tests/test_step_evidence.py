"""B4: per-case independent evidence, step completion gate and final coverage (V09-V13)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from super_agent.application import execution_book as book
from super_agent.config import Config
from super_agent.runtime.context import workflow
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.step_verifier import _importable_case, evaluate_step_cases, verify_step_cases
from super_agent.tools.cli.testing import snapshot

from test_execution_book_context import (
    book_proposal, brief_of, case_results, complete_step, make_v2_context,
)


UNITTEST_OK = {
    "exit_code": 0,
    "stdout": "test_case (case.T) ... ok\n\n----------------------------------------------------------------------\n"
              "Ran 1 test in 0.001s\n\nOK\n",
    "stderr": "",
}
UNITTEST_FAIL = {
    "exit_code": 1,
    "stdout": "test_case (case.T) ... FAIL\n\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n",
    "stderr": "",
}
UNITTEST_ZERO = {"exit_code": 0, "stdout": "Ran 0 tests in 0.000s\n\nOK\n", "stderr": ""}
UNITTEST_SKIPPED = {
    "exit_code": 0,
    "stdout": "test_case (case.T) ... skipped '缺少浏览器'\n\nRan 1 test in 0.000s\n\nOK (skipped=1)\n",
    "stderr": "",
}
UNITTEST_TIMEOUT = {"exit_code": 124, "stdout": "", "stderr": "command timed out"}
UNITTEST_DEP_MISSING = {
    "exit_code": 1,
    "stdout": "ERROR: setUpModule (case)\nModuleNotFoundError: No module named 'playwright'\n"
              "Ran 1 test in 0.000s\n\nFAILED (errors=1)\n",
    "stderr": "",
}
COMPILE_OK = {"exit_code": 0, "stdout": "", "stderr": ""}
COMPILE_FAIL = {"exit_code": 1, "stdout": "app.py SyntaxError: invalid syntax\n", "stderr": ""}


class ScriptedSandboxClient:
    """Disposable-sandbox double: each case gets its own sandbox and scripted result."""

    def __init__(self, results):
        self.results = list(results)
        self.created: list[str] = []
        self.uploaded: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.commands: list[dict] = []

    def create_sandbox(self, *, image, timeout_seconds, env, network_policy):
        sid = f"sb-{len(self.created) + 1}"
        self.created.append(sid)
        return sid

    def upload_files(self, sandbox_id, files):
        self.uploaded.append((sandbox_id, dict(files)))

    def run_command(self, sandbox_id, argv, cwd, timeout):
        self.commands.append({"sandbox_id": sandbox_id, "argv": list(argv)})
        if not self.results:
            raise AssertionError("ScriptedSandboxClient ran out of scripted results")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def delete_sandbox(self, sandbox_id):
        self.deleted.append(sandbox_id)


class StubCaseGateway:
    """Returns one generated unittest module per python_unittest case."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def complete_text(self, system_prompt, user_prompt, *, max_tokens=384):
        payload = json.loads(user_prompt)
        if "proposed" in payload:
            case = next(c for c in payload["book"]["cases"] if c["id"] == payload["case_id"])
            return json.dumps(dict(decision="equivalent", reason="fixture coverage",
                                   coverage=case["actions"]))
        self.calls.append({"system": system_prompt, "payload": payload, "max_tokens": max_tokens})
        if self.responses:
            nxt = self.responses.pop(0)
        else:
            nxt = {"code": "import unittest\nclass Case(unittest.TestCase):\n"
                           "    def test_expected(self):\n        self.assertTrue(True)\n"}
        if isinstance(nxt, Exception):
            raise nxt
        return json.dumps(nxt, ensure_ascii=False)


def verifier_config(**overrides):
    values = dict(
        opensandbox_image="python:3.12-slim", opensandbox_timeout_seconds=30,
        verifier_permissions=("workspace.read", "checks.run"),
    )
    values.update(overrides)
    return Config(**values)


def same_profile_proposal():
    data = copy.deepcopy(book_proposal())
    data["cases"][1]["profile"] = "python_unittest"  # TC02 and TC03 share one profile in S02
    return data


def modes_proposal():
    return {
        "goal": "验证多种用例结果", "current": "未验证", "scope": "离线", "delivery": "证据",
        "questions": [],
        "requirements": [{"id": "R1", "text": "覆盖多种检查结果", "criteria": [
            {"id": "C1", "method": "test", "verify": "运行检查", "expected": "按预期报告"}]}],
        "cases": [
            {"id": "T1", "criterion": "C1", "preconditions": [], "actions": ["零用例"],
             "expected": "e", "evidence": "ev", "profile": "python_unittest"},
            {"id": "T2", "criterion": "C1", "preconditions": [], "actions": ["缺适配器"],
             "expected": "e", "evidence": "ev", "profile": "dashboard_dom"},
            {"id": "T3", "criterion": "C1", "preconditions": [], "actions": ["超时"],
             "expected": "e", "evidence": "ev", "profile": "python_unittest"},
            {"id": "T4", "criterion": "C1", "preconditions": [], "actions": ["缺依赖"],
             "expected": "e", "evidence": "ev", "profile": "python_unittest"},
            {"id": "T5", "criterion": "C1", "preconditions": [], "actions": ["通过"],
             "expected": "e", "evidence": "ev", "profile": "python_unittest"},
        ],
        "steps": [{"id": "P1", "objective": "运行全部用例", "requires": [],
                   "artifacts": ["app.py"], "case_ids": ["T1", "T2", "T3", "T4", "T5"]}],
    }


class StepVerifierAdapterTests(unittest.TestCase):
    def test_entrypoint_cleanup_preserves_nested_guarded_and_custom_calls(self):
        for source in ("if __name__ == '__main__':\n    unittest.main()",
                       "def nested():\n    unittest.main()",
                       "unittest.main(exit=False)", "another.main()",
                       "example = '''\nunittest.main()\n'''",
                       "unittest.main()\nassert False"):
            with self.subTest(source=source):
                self.assertEqual(_importable_case(source), source)

    def test_generated_module_does_not_start_unittest_while_being_imported(self):
        class LocalRunner(ScriptedSandboxClient):
            def run_command(self, sandbox_id, argv, cwd, timeout):
                with TemporaryDirectory() as root:
                    for path, data in self.uploaded[-1][1].items():
                        Path(root, path).write_bytes(data)
                    proc = subprocess.run([sys.executable, *argv[1:]], cwd=root, capture_output=True,
                                          text=True, timeout=20)
                return dict(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

        plan = book.normalize(modes_proposal(), 1, "v2-entry")
        step = dict(book.step_by_id(plan, "S01"), case_ids=["TC01"])
        template = ("import unittest\nfrom app import run\nclass TestCase(unittest.TestCase):\n"
                    "    def {name}(self): self.assertEqual(run(), {expected})\n")
        for name, expected, status, count in (("test_run", 6, "passed", 1),
                                               ("test_run", 7, "failed", 1),
                                               ("helper", 6, "zero_tests", 0)):
            with self.subTest(status=status):
                module = template.format(name=name, expected=expected)
                gateway = StubCaseGateway([{"code": module + "\nunittest.main()\n"}])
                result, = verify_step_cases(
                    verifier_config(), LocalRunner([]), gateway, files={"app.py": b"def run(): return 6\n"},
                    baseline={}, plan=plan, step=step, permissions={"workspace.read", "checks.run"},
                    cancelled=lambda: False)
                self.assertEqual((result["status"], result["test_count"]), (status, count))
                self.assertEqual(result["test_code"].strip(), module.strip())
                self.assertEqual(len(gateway.calls), 1)

    def test_same_profile_cases_run_in_separate_sandboxes_with_separate_results(self):
        plan = book.normalize(same_profile_proposal(), 1, "ev-1")
        step = book.step_by_id(plan, "S02")
        files = {"app.py": b"def run():\n    return 'v2'\n",
                 "tests/test_app.py": b"import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"}
        baseline = {"app.py": b"def run():\n    return 'v1'\n"}
        gateway = StubCaseGateway()
        client = ScriptedSandboxClient([UNITTEST_OK, UNITTEST_FAIL])
        records = verify_step_cases(
            verifier_config(), client, gateway, files=files, baseline=baseline,
            plan=plan, step=step, permissions={"workspace.read", "checks.run"},
            cancelled=lambda: False,
        )
        self.assertEqual([row["case_id"] for row in records], ["TC02", "TC03"])
        self.assertEqual([row["status"] for row in records], ["passed", "failed"])
        self.assertEqual(len(client.created), 2, "one disposable sandbox per case")
        self.assertEqual(client.created, client.deleted)
        self.assertEqual(len(gateway.calls), 2)
        self.assertEqual([call["payload"]["case"]["id"] for call in gateway.calls],
                         ["TC02", "TC03"])
        self.assertEqual([call["payload"]["criterion"]["id"] for call in gateway.calls],
                         ["AC01", "AC02"])
        current = snapshot(files)
        self.assertEqual(records[0]["snapshot_sha256"], current)
        self.assertEqual(records[1]["snapshot_sha256"], current)
        evaluation = evaluate_step_cases(plan, step, records, current)
        self.assertEqual(evaluation["passed"], ["TC02"])
        self.assertEqual(evaluation["failed"], {"TC03": "CASE_FAILED"})
        self.assertEqual(evaluation["missing"], [])

    def test_failure_modes_map_to_blocking_codes_never_passed(self):
        plan = book.normalize(modes_proposal(), 1, "ev-modes")
        step = book.step_by_id(plan, "S01")
        files = {"app.py": b"def run():\n    return 'v2'\n"}
        baseline = {"app.py": b"def run():\n    return 'v1'\n"}
        gateway = StubCaseGateway()
        client = ScriptedSandboxClient([
            UNITTEST_ZERO, UNITTEST_TIMEOUT, UNITTEST_DEP_MISSING, UNITTEST_OK,
        ])
        records = verify_step_cases(
            verifier_config(), client, gateway, files=files, baseline=baseline,
            plan=plan, step=step, permissions={"workspace.read", "checks.run"},
            cancelled=lambda: False,
        )
        self.assertEqual([row["case_id"] for row in records],
                         ["TC01", "TC02", "TC03", "TC04", "TC05"])
        self.assertEqual([row["status"] for row in records],
                         ["zero_tests", "unsupported", "timeout", "dependency_missing", "passed"])
        # The configured test image lacks Chromium. No model or sandbox call is spent on it.
        self.assertEqual(len(client.created), 4)
        self.assertEqual(len(gateway.calls), 4)
        evaluation = evaluate_step_cases(plan, step, records, snapshot(files))
        self.assertEqual(evaluation["passed"], ["TC05"])
        self.assertEqual(evaluation["failed"], {
            "TC01": "ZERO_TESTS", "TC02": "CASE_UNSUPPORTED",
            "TC03": "CASE_TIMEOUT", "TC04": "DEPENDENCY_MISSING",
        })
        # All-skipped is reported separately from a real failure.
        skipped = ScriptedSandboxClient([UNITTEST_SKIPPED])
        plan2 = book.normalize(modes_proposal(), 2, "ev-modes")
        step1 = book.step_by_id(plan2, "S01")
        rows = verify_step_cases(
            verifier_config(), skipped, StubCaseGateway(),
            files=files, baseline=baseline, plan=plan2,
            step={"id": "S01", "artifacts": ["app.py"], "case_ids": ["TC01"]},
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual(rows[0]["status"], "all_skipped")
        self.assertEqual(evaluate_step_cases(plan2, step1, rows, snapshot(files))["failed"],
                         {"TC01": "ALL_SKIPPED"})

    def test_permission_denied_cancel_and_unsupported_generation(self):
        plan = book.normalize(modes_proposal(), 1, "ev-modes")
        step = book.step_by_id(plan, "S01")
        files = {"app.py": b"x = 1\n"}
        baseline = {"app.py": b"x = 0\n"}
        # Verifier grants or task permissions missing checks.run -> denied, nothing runs.
        client = ScriptedSandboxClient([])
        gateway = StubCaseGateway()
        denied = verify_step_cases(
            verifier_config(verifier_permissions=("workspace.read",)), client, gateway,
            files=files, baseline=baseline, plan=plan, step=step,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual({row["status"] for row in denied}, {"denied"})
        self.assertEqual(client.created, [])
        self.assertEqual(gateway.calls, [])
        denied_eval = evaluate_step_cases(plan, step, denied, snapshot(files))
        self.assertEqual(set(denied_eval["failed"].values()), {"CASE_DENIED"})
        self.assertEqual(denied_eval["passed"], [])
        # Cancellation during verification never records a pass.
        cancelled = verify_step_cases(
            verifier_config(), ScriptedSandboxClient([]), StubCaseGateway(),
            files=files, baseline=baseline, plan=plan,
            step={"id": "S01", "artifacts": ["app.py"], "case_ids": ["TC01"]},
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: True,
        )
        self.assertEqual(cancelled[0]["status"], "not_verified")
        # A verifier that cannot produce executable code reports unsupported.
        bad_gateway = StubCaseGateway([{"unsupported": "无法在本环境验证"}, {"unsupported": "x"},
                                       {"unsupported": "x"}, {"unsupported": "x"}])
        unsupported = verify_step_cases(
            verifier_config(), ScriptedSandboxClient([]), bad_gateway,
            files=files, baseline=baseline, plan=plan, step=step,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual([row["status"] for row in unsupported],
                         ["unsupported", "unsupported", "unsupported", "unsupported", "unsupported"])

    def test_inspect_and_compile_profiles_check_real_artifacts(self):
        plan = book.normalize(book_proposal(), 1, "ev-1")
        s01 = book.step_by_id(plan, "S01")
        # inspect: declared artifacts present -> passed, missing -> failed.
        present = {"web/index.html": b"<html></html>", "tests/test_dashboard.cjs": b"// test\n"}
        ok = verify_step_cases(
            verifier_config(), ScriptedSandboxClient([]), StubCaseGateway(),
            files=present, baseline={}, plan=plan, step=s01,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual([row["status"] for row in ok], ["passed"])
        missing = verify_step_cases(
            verifier_config(), ScriptedSandboxClient([]), StubCaseGateway(),
            files={"web/index.html": b"<html></html>"}, baseline={}, plan=plan, step=s01,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual(missing[0]["status"], "failed")
        self.assertIn("缺少产物", missing[0]["actual"])
        # python_compile: requires changed .py files and reports sandbox failure.
        data = copy.deepcopy(book_proposal())
        data["cases"][0]["profile"] = "python_compile"
        compile_plan = book.normalize(data, 2, "ev-1")
        compile_step = book.step_by_id(compile_plan, "S01")
        compile_step = dict(compile_step, artifacts=["app.py"])
        files = {"app.py": b"def run(:\n"}
        baseline = {"app.py": b"def run():\n    return 'v1'\n"}
        client = ScriptedSandboxClient([COMPILE_FAIL])
        rows = verify_step_cases(
            verifier_config(), client, StubCaseGateway(), files=files, baseline=baseline,
            plan=compile_plan, step=compile_step,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["profile"], "python_compile")
        # No changed Python file -> failed before any sandbox is created.
        unchanged = verify_step_cases(
            verifier_config(), ScriptedSandboxClient([]), StubCaseGateway(),
            files=files, baseline=files, plan=compile_plan, step=compile_step,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual(unchanged[0]["status"], "failed")
        self.assertIn("没有可检查的 Python 变更", unchanged[0]["actual"])
        passing = ScriptedSandboxClient([COMPILE_OK])
        good = verify_step_cases(
            verifier_config(), passing, StubCaseGateway(), files=files, baseline=baseline,
            plan=compile_plan, step=compile_step,
            permissions={"workspace.read", "checks.run"}, cancelled=lambda: False,
        )
        self.assertEqual(good[0]["status"], "passed")


class StepEvidenceGateTests(unittest.TestCase):
    # V09 ---------------------------------------------------------------
    def test_v09_model_claims_never_replace_case_evidence(self):
        manager, _store, _approval = make_v2_context(self)
        plan = manager.state.workflow["plan"]
        manager.step_complete(step_id="S01", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        claimed = manager.finalize_step(verification={
            "status": "passed", "source": "trusted_check_runner",
            "checks": [{"profile": "inspect", "status": "passed", "snapshot_sha256": "sha-s1"}],
        }, snapshot_sha256="sha-s1")
        self.assertFalse(claimed["ok"])
        self.assertEqual(claimed["reason_code"], "CASE_EVIDENCE_MISSING")
        self.assertEqual(claimed["missing"], ["TC01"])
        state = manager.state
        self.assertEqual(state.current_step["id"], "S01")
        self.assertEqual(state.completed_refs, [])
        self.assertEqual(state.workflow["steps"]["S01"], "in_progress")
        self.assertEqual(state.workflow["cases"]["TC01"], "pending")
        self.assertEqual(state.pending_completion, {})
        # Model-supplied evidence is untrusted even when shaped like case records.
        manager.step_complete(step_id="S01", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        untrusted = manager.finalize_step(verification={
            "source": "model", "status": "passed",
            "case_results": case_results(plan, ["TC01"], "sha-s1"),
        }, snapshot_sha256="sha-s1")
        self.assertEqual(untrusted["reason_code"], "UNTRUSTED_EVIDENCE")
        self.assertEqual(manager.state.current_step["id"], "S01")
        # Failed basic program checks block even when the case rows claim passed.
        manager.step_complete(step_id="S01", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        basic_failed = manager.finalize_step(verification={
            "status": "failed", "case_results": case_results(plan, ["TC01"], "sha-s1"),
            "checks": [{"profile": "python_compile", "status": "failed", "snapshot_sha256": "sha-s1"}],
        }, snapshot_sha256="sha-s1")
        self.assertEqual(basic_failed["reason_code"], "BASIC_CHECK_FAILED")
        self.assertEqual(basic_failed["status"], "failed")
        self.assertEqual(manager.state.current_step["id"], "S01")
        # Complete valid evidence advances exactly once; replays cannot advance again.
        manager.step_complete(step_id="S01", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        done = manager.finalize_step(verification={
            "status": "passed", "case_results": case_results(plan, ["TC01"], "sha-s1"),
        }, snapshot_sha256="sha-s1")
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual(manager.state.current_step["id"], "S02")
        again = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC01"], "sha-s1")}, snapshot_sha256="sha-s1")
        self.assertEqual(again["status"], "no_pending_request")
        self.assertEqual(manager.state.completed_refs, ["S01"])

    # V10 ---------------------------------------------------------------
    def test_v10_same_profile_two_cases_partial_or_skipped_evidence_blocks(self):
        plan = book.normalize(same_profile_proposal(), 1, "ev-same")
        manager, _store, _approval = make_v2_context(self, plan=plan)
        self.assertEqual(complete_step(manager, "S01", "sha-s1", ["TC01"])["status"], "completed")
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        partial = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC02"], "sha-s2")}, snapshot_sha256="sha-s2")
        self.assertEqual(partial["reason_code"], "CASE_EVIDENCE_MISSING")
        self.assertEqual(partial["missing"], ["TC03"])
        self.assertEqual(manager.state.current_step["id"], "S02")
        self.assertEqual(manager.state.workflow["cases"]["TC02"], "pending")
        for status, code, expected_status in (("all_skipped", "ALL_SKIPPED", "not_verified"),
                                              ("zero_tests", "ZERO_TESTS", "not_verified"),
                                              ("unsupported", "CASE_UNSUPPORTED", "not_verified"),
                                              ("failed", "CASE_FAILED", "failed")):
            with self.subTest(status=status):
                manager.step_complete(step_id="S02", revision=manager.state.revision,
                                      artifact_refs=["web/index.html"], pending_checks=[])
                rows = case_results(plan, ["TC02", "TC03"], "sha-s2",
                                    overrides={"TC03": {"status": status}})
                blocked = manager.finalize_step(verification={"case_results": rows},
                                                snapshot_sha256="sha-s2")
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["reason_code"], code)
                self.assertEqual(blocked["status"], expected_status)
                self.assertEqual(blocked["failed"], {"TC03": code})
                self.assertEqual(manager.state.current_step["id"], "S02")
                self.assertEqual(manager.state.workflow["cases"]["TC02"], "pending")
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        done = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC02", "TC03"], "sha-s2"),
        }, snapshot_sha256="sha-s2")
        self.assertEqual(done["status"], "completed", done)
        records = done["evidence"]["case_results"]
        self.assertEqual([row["case_id"] for row in records], ["TC02", "TC03"])
        self.assertEqual([row["status"] for row in records], ["passed", "passed"])
        self.assertEqual(manager.state.workflow["cases"]["TC02"], "passed")
        self.assertEqual(manager.state.workflow["cases"]["TC03"], "passed")
        self.assertEqual(manager.state.current_step["id"], "S03")
        self.assertEqual(len(manager.state.completed_steps), 2)

    # V11 ---------------------------------------------------------------
    def test_v11_non_passing_case_statuses_block_with_specific_codes(self):
        manager, _store, _approval = make_v2_context(self)
        plan = manager.state.workflow["plan"]
        mapping = {
            "zero_tests": ("ZERO_TESTS", "not_verified"),
            "all_skipped": ("ALL_SKIPPED", "not_verified"),
            "unsupported": ("CASE_UNSUPPORTED", "not_verified"),
            "denied": ("CASE_DENIED", "not_verified"),
            "timeout": ("CASE_TIMEOUT", "not_verified"),
            "dependency_missing": ("DEPENDENCY_MISSING", "not_verified"),
            "not_verified": ("CASE_UNVERIFIED", "not_verified"),
            "failed": ("CASE_FAILED", "failed"),
        }
        for status, (code, expected_status) in mapping.items():
            with self.subTest(status=status):
                manager.step_complete(step_id="S01", revision=manager.state.revision,
                                      artifact_refs=["web/index.html"], pending_checks=[])
                rows = case_results(plan, ["TC01"], "sha-s1",
                                    overrides={"TC01": {"status": status}})
                blocked = manager.finalize_step(verification={"case_results": rows},
                                                snapshot_sha256="sha-s1")
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["reason_code"], code)
                self.assertEqual(blocked["status"], expected_status)
                self.assertEqual(manager.state.current_step["id"], "S01")
                self.assertEqual(manager.state.completed_refs, [])
        # Priority: unsupported/denied/timeout dominate a plain case failure.
        self.assertEqual(complete_step(manager, "S01", "sha-s1", ["TC01"])["status"], "completed")
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        rows = case_results(plan, ["TC02", "TC03"], "sha-s2", overrides={
            "TC02": {"status": "failed"}, "TC03": {"status": "unsupported"}})
        blocked = manager.finalize_step(verification={"case_results": rows},
                                        snapshot_sha256="sha-s2")
        self.assertEqual(blocked["reason_code"], "CASE_UNSUPPORTED")
        self.assertEqual(blocked["status"], "not_verified")
        self.assertEqual(blocked["failed"], {"TC02": "CASE_FAILED", "TC03": "CASE_UNSUPPORTED"})

    # V12 ---------------------------------------------------------------
    def test_v12_stale_snapshot_new_instruction_and_lease_loss_block_commit(self):
        manager, store, _approval = make_v2_context(self)
        plan = manager.state.workflow["plan"]
        self.assertEqual(complete_step(manager, "S01", "sha-s1", ["TC01"])["status"], "completed")
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        stale = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC02", "TC03"], "sha-old")},
            snapshot_sha256="sha-s2")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason_code"], "CASE_EVIDENCE_STALE")
        self.assertEqual(sorted(stale["stale"]), ["TC02", "TC03"])
        self.assertEqual(manager.state.current_step["id"], "S02")
        # Instruction arrives while verification is pending: old revision cannot commit.
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        manager.append_instruction(event_id="ev-mid", text="补充：切换会话后结果不能串入")
        changed = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC02", "TC03"], "sha-s2")},
            snapshot_sha256="sha-s2")
        self.assertEqual(changed["status"], "stale")
        self.assertEqual(changed["reason_code"], "EVIDENCE_STALE")
        self.assertEqual(manager.state.current_step["id"], "S02")
        # Re-verification on the new instruction version commits once.
        manager.step_complete(step_id="S02", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        ok = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC02", "TC03"], "sha-s2")},
            snapshot_sha256="sha-s2")
        self.assertEqual(ok["status"], "completed", ok)
        self.assertEqual(manager.state.current_step["id"], "S03")
        # Lease takeover: the old executor cannot commit or write state any more.
        manager.step_complete(step_id="S03", revision=manager.state.revision,
                              artifact_refs=["tests/test_dashboard.cjs"], pending_checks=[])
        with store.tx() as db:
            db.execute("UPDATE ctx_task_states SET lease_owner=? WHERE task_id=?", ("w2", "T1"))
        revision_before = manager.state.revision
        lost = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC04"], "sha-s3")}, snapshot_sha256="sha-s3")
        self.assertEqual(lost["status"], "blocked")
        self.assertEqual(lost["reason_code"], "LEASE_LOST")
        self.assertEqual(manager.state.current_step["id"], "S03")
        self.assertEqual(manager.state.completed_refs, ["S01", "S02"])
        self.assertEqual(manager.state.revision, revision_before)
        blocked_write = manager.update_state({"next_action": "继续"})
        self.assertFalse(blocked_write["ok"])
        self.assertEqual(blocked_write["error"], "LEASE_LOST")

    def test_v12_tampered_book_blocks_step_and_final_gate(self):
        manager, store, _approval = make_v2_context(self)
        plan = manager.state.workflow["plan"]
        for step_id, sha, case_ids in (("S01", "sha-1", ["TC01"]),
                                       ("S02", "sha-2", ["TC02", "TC03"]),
                                       ("S03", "sha-3", ["TC04"])):
            self.assertEqual(complete_step(manager, step_id, sha, case_ids)["status"], "completed")
        state = manager.state
        tampered = copy.deepcopy(state)
        tampered.workflow["plan"]["cases"][0]["expected"] = "被模型改写后的预期"
        tampered.revision = state.revision + 1
        self.assertTrue(store.update_state(tampered, state.revision))
        gate = manager.final_gate(snapshot_sha256="sha-3")
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["reason_code"], "EXECUTION_BOOK_INVALID")
        # Restore the canonical book; missing coverage is still rejected.
        restored = copy.deepcopy(tampered)
        restored.workflow["plan"] = plan
        restored.completed_steps[-1]["evidence"]["case_results"] = []
        restored.completed_steps[-1]["case_results"] = []
        restored.revision = tampered.revision + 1
        self.assertTrue(store.update_state(restored, tampered.revision))
        missing = manager.final_gate(snapshot_sha256="sha-3")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["reason_code"], "CASE_EVIDENCE_INCOMPLETE")
        self.assertEqual(missing["missing"], ["TC04"])

    # V13 ---------------------------------------------------------------
    def test_v13_review_failure_creates_repair_step_and_reevaluates_coverage(self):
        manager, _store, _approval = make_v2_context(self)
        plan = manager.state.workflow["plan"]
        for step_id, sha, case_ids in (("S01", "sha-1", ["TC01"]),
                                       ("S02", "sha-2", ["TC02", "TC03"]),
                                       ("S03", "sha-3", ["TC04"])):
            self.assertEqual(complete_step(manager, step_id, sha, case_ids)["status"], "completed")
        workflow.verifying(manager, "sha-3")
        self.assertEqual(manager.state.workflow["phase"], "verifying")
        review = {
            "plan": plan, "snapshot_sha256": "sha-3", "approved": False, "retry": True,
            "reason": "两个验收项未通过", "stage": "verifier",
            "items": [
                {"id": "AC01", "status": "passed", "actual": "ok", "fix": ""},
                {"id": "AC02", "status": "failed", "actual": "结果串入新会话", "fix": "按会话过滤结果"},
                {"id": "AC03", "status": "unverified", "actual": "断线未验证", "fix": "补断线恢复"},
            ],
        }
        workflow.record_review(manager, review, "review-1.json", True)
        state = manager.state
        self.assertEqual(state.workflow["phase"], "revising")
        self.assertEqual(state.workflow["round"], 1)
        repair = state.current_step
        self.assertEqual(repair["id"], "repair-1")
        self.assertTrue(repair["repair"])
        self.assertEqual(repair["case_ids"], ["TC03", "TC04"])
        self.assertEqual(state.workflow["steps"]["repair-1"], "in_progress")
        self.assertFalse(state.finished)
        assembly = manager.before_request(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "实现发送后继续输入"}], [], 4)
        brief = brief_of(assembly)
        self.assertIn("repair-1", brief)
        self.assertIn("ACTION_TC03", brief)
        self.assertIn("ACTION_TC04", brief)
        self.assertNotIn("ACTION_TC01", brief)
        # The repair step inherits failed cases and cannot skip any of them.
        manager.step_complete(step_id="repair-1", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        partial = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC03"], "sha-4")}, snapshot_sha256="sha-4")
        self.assertEqual(partial["reason_code"], "CASE_EVIDENCE_MISSING")
        self.assertEqual(partial["missing"], ["TC04"])
        manager.step_complete(step_id="repair-1", revision=manager.state.revision,
                              artifact_refs=["web/index.html"], pending_checks=[])
        done = manager.finalize_step(verification={
            "case_results": case_results(plan, ["TC03", "TC04"], "sha-4")},
            snapshot_sha256="sha-4")
        self.assertEqual(done["status"], "completed", done)
        self.assertTrue(manager.state.finished)
        self.assertEqual(manager.state.workflow["cases"]["TC03"], "passed")
        self.assertEqual(manager.state.workflow["cases"]["TC04"], "passed")
        gate = manager.final_gate(snapshot_sha256="sha-4")
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["completed_steps"], ["S01", "S02", "S03", "repair-1"])
        report = manager.verification_report()
        self.assertEqual(report["cases"],
                         {"TC01": "passed", "TC02": "passed", "TC03": "passed", "TC04": "passed"})
        # Retry budget exhausted: review becomes a block and the delivery gate stays shut.
        workflow.verifying(manager, "sha-4")
        workflow.record_review(manager, dict(review, snapshot_sha256="sha-4", reason="仍失败"),
                               "review-2.json", False)
        self.assertEqual(manager.state.workflow["phase"], "blocked")
        self.assertTrue(manager.state.workflow["issues"])
        blocked = manager.final_gate(snapshot_sha256="sha-4")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason_code"], "REVIEW_BLOCKED")

    def test_final_gate_requires_current_snapshot_and_full_plan_coverage(self):
        manager, _store, _approval = make_v2_context(self)
        for step_id, sha, case_ids in (("S01", "sha-1", ["TC01"]),
                                       ("S02", "sha-2", ["TC02", "TC03"]),
                                       ("S03", "sha-3", ["TC04"])):
            self.assertEqual(complete_step(manager, step_id, sha, case_ids)["status"], "completed")
        gate = manager.final_gate(snapshot_sha256="sha-3")
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(gate["status"], "ready_for_review")
        self.assertEqual(gate["completed_steps"], ["S01", "S02", "S03"])
        reused = manager.final_gate(snapshot_sha256="sha-3")
        self.assertTrue(reused["ok"])
        self.assertTrue(reused.get("reused"))
        moved = manager.final_gate(snapshot_sha256="sha-4")
        self.assertFalse(moved["ok"])
        self.assertEqual(moved["reason_code"], "EVIDENCE_STALE")


if __name__ == "__main__":
    unittest.main()
