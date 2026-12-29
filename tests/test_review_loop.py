"""Independent verification recovery on sealed files, using deterministic fake sandbox replies."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from super_agent.config import Config
from super_agent.runtime.delivery_review import _PROBE_ARGV, _run, review_delivery
from super_agent.runtime.review_loop import should_revise
from super_agent.runtime.worker_checks import basic_checks


CODE = ("import unittest\nclass Test(unittest.TestCase):\n"
        "    def test_result(self): self.assertEqual(thing(), 41)\n")
PASS = dict(exit_code=0, stdout="test_result (Test) ... ok\nRan 1 test in 0.3s\nOK", stderr="")
FAIL = dict(exit_code=1, stdout="test_result (Test) ... FAIL\nRan 1 test in 0.3s\nFAILED", stderr="")


def verdict(n, kind="none", *, method="test"):
    key = f"AC{n:02}"
    ref = f"case:{key}:1" if method == "test" else "file:index.html"
    status = {"none": "passed", "uncertain": "unverified"}.get(kind, "failed")
    return dict(id=key, actual="observed", status=status, failure_kind=kind, evidence=[ref],
                fix="check the fixture" if kind != "none" else "")


def edit(before=41, after=42):
    return dict(kind="test_script", reason="wrong constant",
                edits=[dict(before=str(before), after=str(after))])


class ReviewLoopTests(TestCase):
    def setUp(self):
        self.config = Config(verifier_permissions=["workspace.read", "checks.run"],
                             opensandbox_image="super-agent-web-checks:browser-1")
        self.files = {"index.html": b"<button>OK</button>"}
        self.permissions = self.config.verifier_permissions
        self.plan = dict(version="v1", requirements=[dict(id="R1", text="verify")], allow_checks=True,
                         criteria=[dict(id=f"AC{n:02}", method="test", expected="correct", verify="exercise",
                                        requirement="R1") for n in [1, 2]])

    def review(self, replies, commands, *, revision=None, cancelled=lambda: False, cleanup=None):
        self.client = Mock()
        self.client.create_sandbox.side_effect = [f"box-{n}" for n in range(24)]
        self.client.run_command.side_effect = commands
        self.client.delete_sandbox.side_effect = cleanup
        self.gateway = Mock(model_name="tests")
        self.gateway.complete_text.side_effect = [json.dumps(r) for r in replies]
        with patch("super_agent.model_management.gateway", return_value=self.gateway):
            return review_delivery(self.config, {"text": "goal"}, dict(changed_files=list(self.files), diff_preview=""),
                                   [], "", files=self.files, baseline={}, permissions=self.permissions,
                                   client=self.client, cancelled=cancelled, plan=self.plan, revision=revision)

    def test_repair_only_failure_then_full_replay_no_repeated_model_calls(self):
        responses = [dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2, "test_script")]),
                     edit(), dict(items=[verdict(2)])]
        review = self.review(responses, [PASS, FAIL, PASS, PASS, PASS])
        self.assertTrue(review["approved"], review["reason"])
        trace = review["automation"]
        self.assertTrue(trace["final_full"])
        first, retry, final = trace["rounds"]
        self.assertEqual(retry["executed"], ["functional_AC02"])
        self.assertEqual(retry["judged"], ["AC02"])
        self.assertEqual(final["executed"], first["executed"])
        self.assertEqual(final["reused"], ["AC01", "AC02"])
        self.assertEqual(self.gateway.complete_text.call_count, 5)
        data = json.loads(self.gateway.complete_text.call_args.args[1])
        self.assertEqual([c["profile"] for c in data["independent_checks"]], ["functional_AC02"])
        self.assertNotIn("case:AC01:1", data["evidence_ids"])
        for n, call in enumerate(self.client.upload_files.call_args_list):
            sid, bundle = call.args
            self.assertEqual(sid, f"box-{n}")
            self.assertEqual(bundle["index.html"], self.files["index.html"])
            self.assertEqual(bundle["_sa_independent_case.py"], (CODE.replace("41", "42") if n in (2, 4)
                                                               else CODE).encode())
        self.assertEqual(self.client.delete_sandbox.call_count, 5)

    def test_nested_unittest_stderr_cannot_split_or_supply_an_outer_success(self):
        inner = ("import unittest\nclass Inner(unittest.TestCase):\n"
                 "    def test_inner(self): self.assertTrue(True)\nunittest.main(verbosity=2)")
        with TemporaryDirectory() as directory:
            for passed in (True, False):
                outer = ("import subprocess, sys, unittest\nclass Outer(unittest.TestCase):\n"
                         "    def test_outer(self):\n"
                         f"        subprocess.run([sys.executable, '-B', '-c', {inner!r}], check=True)\n"
                         f"        self.assertTrue({passed!r})\n")
                Path(directory, "_sa_independent_case.py").write_text(outer, encoding="utf-8")
                result = subprocess.run([sys.executable, *_PROBE_ARGV[1:]], cwd=directory, text=True,
                                        capture_output=True, timeout=20)
                client = Mock()
                client.run_command.return_value = dict(exit_code=result.returncode, stdout=result.stdout,
                                                       stderr=result.stderr)
                record = _run(client, "sandbox", "python_unittest", _PROBE_ARGV)
                self.assertIn("test_inner", record["output"])
                self.assertEqual(record["test_count"], 1)
                self.assertEqual(list(record["cases"]), ["case:1"])
                self.assertIn("test_outer", record["cases"]["case:1"]["name"])
                self.assertEqual(record["cases"]["case:1"]["outcome"], "ok" if passed else "FAIL")
                self.assertEqual(record["status"], "passed" if passed else "failed")

    def test_repeat_without_progress_stops_after_two_and_never_retries_green_sibling(self):
        failure = dict(items=[verdict(2, "test_script")])
        report = self.review([dict(code=CODE), dict(code=CODE),
                              dict(items=[verdict(1), verdict(2, "test_script")]),
                              edit(), failure, edit(42, 43), failure],
                             [PASS, FAIL, FAIL, FAIL])
        self.assertFalse(report["approved"])
        self.assertEqual(report["automation"]["stop"], "stalled")
        self.assertEqual(self.client.run_command.call_count, 4)
        self.assertEqual(self.gateway.complete_text.call_count, 7)
        self.assertEqual([r["judged"] for r in report["automation"]["rounds"]],
                         [["AC01", "AC02"], ["AC02"], ["AC02"]])

    def test_unverified_inspection_collects_browser_evidence_then_replays(self):
        self.plan["criteria"][1]["method"] = "inspect"
        report = self.review([dict(code=CODE),
                              dict(items=[verdict(1), verdict(2, "uncertain", method="inspect")]),
                              dict(code=CODE), dict(items=[verdict(2, method="inspect")])],
                             [PASS] * 4)
        self.assertTrue(report["approved"], report["reason"])
        self.assertIn("full-page screenshot", self.gateway.complete_text.call_args_list[2].args[0])
        self.assertEqual(self.client.run_command.call_count, 4)
        self.assertTrue(all(c["sandbox"]["network_policy"] == "deny_all" for c in report["checks"]))

    def test_final_regression_invalidates_only_the_changed_verdict(self):
        report = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2, "test_script")]),
                              edit(), dict(items=[verdict(2)]), dict(items=[verdict(1, "product")])],
                             [PASS, FAIL, PASS, FAIL, PASS])
        self.assertFalse(report["approved"])
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["automation"]["rounds"][-1]["judged"], ["AC01"])

    def test_full_output_change_hidden_in_preview_invalidates_only_its_owner(self):
        def reply(marker, time):
            return dict(PASS, stdout="a" * 3000 + marker + "b" * 3000 + "\n" + PASS["stdout"].replace("0.3", time))
        report = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2, "test_script")]),
                              edit(), dict(items=[verdict(2)]), dict(items=[verdict(1)])],
                             [reply("old", "0.1"), FAIL, reply("fixed", "0.2"),
                              reply("new", "0.4"), reply("fixed", "0.5")])
        self.assertTrue(report["approved"], report["reason"])
        self.assertEqual(report["automation"]["rounds"][-1]["judged"], ["AC01"])
        self.assertEqual(report["automation"]["rounds"][-1]["reused"], ["AC02"])

    def test_sandbox_recreated_without_reasking_for_code(self):
        report = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2)])],
                             [TimeoutError(), PASS, PASS])
        self.assertTrue(report["approved"], report["reason"])
        self.assertEqual(self.client.delete_sandbox.call_count, 3)
        self.assertEqual(self.gateway.complete_text.call_count, 3)
        self.assertEqual(report["automation"]["environment_retries"], ["functional_AC01"])
        self.client.reset_mock()
        self.client.run_command.side_effect = [TimeoutError(), PASS]
        rows = basic_checks(self.config, self.client, self.files, {}, self.permissions, lambda: False)
        self.assertTrue(rows[0]["sandbox_retry"])
        self.assertEqual(self.client.delete_sandbox.call_count, 2)

    def test_known_product_failure_returns_to_developer_and_does_not_reuse_verdict(self):
        before = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2, "product")])],
                             [PASS, FAIL])
        self.assertEqual(before["status"], "rejected")
        self.assertTrue(should_revise([], before, 1, 2))
        self.assertEqual(self.gateway.complete_text.call_count, 3)
        self.files["index.html"] = b"<button>changed</button>"
        after = self.review([dict(items=[verdict(1), verdict(2)])], [PASS, PASS], revision=before)
        self.assertTrue(after["approved"])
        self.assertEqual(self.gateway.complete_text.call_count, 1)
        self.assertEqual(after["automation"]["rounds"][0]["reused"], [])
        self.assertNotEqual(after["snapshot_sha256"], before["snapshot_sha256"])
        self.assertFalse(should_revise([before, before], before, 3, 5))
        self.assertEqual(before["automation"]["stop"], "revision_stalled")

    def test_denied_checks_and_refused_repairs_do_not_pass(self):
        self.permissions = ["workspace.read"]
        denied = self.review([dict(items=[verdict(1), verdict(2)])], [])
        self.assertFalse(denied["approved"])
        self.client.create_sandbox.assert_not_called()
        self.permissions = self.config.verifier_permissions
        failed = self.review([dict(code=CODE), dict(code=CODE),
                              dict(items=[verdict(1), verdict(2, "test_script")]), dict(kind="uncertain")],
                             [PASS, PASS])
        self.assertFalse(failed["approved"])
        self.assertEqual(self.client.run_command.call_count, 2)
        self.assertEqual(failed["automation"]["stop"], "no_action")

    def test_v2_shared_profile_replays_by_case_and_validates_case_scope(self):
        self.plan.update(goal="test", scope="module", delivery="module", cases=[
            dict(id="TC01", profile="python_unittest", criterion="AC01"),
            dict(id="TC02", profile="python_unittest", criterion="AC02")])
        report = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2, "test_script")]),
                              edit(), dict(items=[verdict(2)])], [PASS, FAIL, PASS, PASS, PASS])
        self.assertTrue(report["approved"], report["reason"])
        self.assertEqual(report["automation"]["rounds"][1]["executed"], ["case:TC02"])
        self.assertEqual(self.gateway.complete_text.call_count, 5)
        self.assertEqual(self.client.run_command.call_count, 5)

    def test_missing_static_evidence_gets_one_more_excerpt_without_running_a_command(self):
        self.files = {"notes.md": b"x" * 4800 + b"observable behavior"}
        self.plan["criteria"] = [dict(self.plan["criteria"][0], method="inspect")]
        initial = dict(verdict(1, "uncertain", method="inspect"), evidence=["file:notes.md"])
        final = dict(verdict(1, method="inspect"), evidence=["chunk:1"])
        report = self.review([dict(items=[initial]), dict(items=[final])], [])
        self.assertTrue(report["approved"], report["reason"])
        self.assertIn("observable behavior", report["evidence"]["chunks"]["chunk:1"]["text"])
        self.assertEqual(self.gateway.complete_text.call_count, 2)
        self.client.create_sandbox.assert_not_called()

    def test_cancelled_during_incremental_rerun_cannot_publish_a_verdict(self):
        report = self.review([dict(code=CODE), dict(code=CODE),
                              dict(items=[verdict(1), verdict(2, "test_script")]), edit()],
                             [PASS, FAIL, PASS], cancelled=lambda: self.client.run_command.call_count >= 3)
        self.assertFalse(report["approved"])
        self.assertEqual(report["automation"]["stop"], "cancelled")
        self.assertEqual(self.client.delete_sandbox.call_count, 3)

    def test_environment_cleanup_error_is_not_hidden_by_a_second_attempt(self):
        self.plan.update(goal="test", scope="module", delivery="module", cases=[
            dict(id="TC01", profile="python_unittest", criterion="AC01"),
            dict(id="TC02", profile="python_unittest", criterion="AC02")])
        report = self.review([dict(code=CODE), dict(code=CODE), dict(items=[verdict(1), verdict(2)])],
                             [PASS, PASS], cleanup=[TimeoutError(), None])
        self.assertFalse(report["approved"])
        self.assertTrue(report["checks"][0]["cleanup_failed"])
        self.assertEqual(self.client.run_command.call_count, 2)
        self.assertEqual(report["automation"]["stop"], "blocked")
        self.client.reset_mock()
        self.client.run_command.side_effect = [PASS]
        self.client.delete_sandbox.side_effect = TimeoutError()
        rows = basic_checks(self.config, self.client, self.files, {}, self.permissions, lambda: False)
        self.assertTrue(rows[-1]["cleanup_failed"])
        self.assertEqual(self.client.create_sandbox.call_count, 1)

    def test_combined_failure_only_returns_confirmed_product_work_to_developer(self):
        report = self.review([dict(code=CODE), dict(code=CODE),
                              dict(items=[verdict(1, "product"), verdict(2, "test_script")]),
                              dict(kind="uncertain")], [FAIL, FAIL])
        self.assertTrue(should_revise([], report, 1, 2))
        self.assertIn("AC01", report["product_feedback"])
        self.assertNotIn("AC02", report["product_feedback"])
        self.assertFalse(should_revise([], report, 1, 0))
