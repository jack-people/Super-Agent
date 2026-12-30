"""Contract tests for independent recovery of verifier-owned scripts."""
import copy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from super_agent.application.execution_book import verify_case_set
from super_agent.runtime import dashboard_dom as dom
from super_agent.runtime.probe_repair import repair_probe
from tests.test_dashboard_dom import CODE, FAILURE, SUCCESS, book, missing_id, verify


def change(before, after, **extra):
    return json.dumps(dict(kind="test_script", reason="fixture", edits=[
        dict(before=before, after=after)], **extra))


class ProbeRecoveryTests(TestCase):
    def setUp(self):
        self.probes = dom.StepProbes()
        self.client = Mock()
        self.client.create_sandbox.side_effect = [f"box-{n}" for n in range(12)]
        self.gateway = Mock()
        self.plan = book()

    def check(self, **kwargs):
        row, = verify(self.client, gateway=self.gateway, plan=self.plan, step_probes=self.probes, **kwargs)
        return row

    def test_two_independent_repairs_with_fresh_evidence_and_unchanged_plan(self):
        original = copy.deepcopy(self.plan)
        source = CODE.replace("#up", "#old", 1).replace("#count", "#stale", 1)
        self.gateway.complete_text.side_effect = [
            json.dumps(dict(code=source)), change("#old", "#up"), change("#stale", "#count")]
        self.client.run_command.side_effect = [
            missing_id(source, "old"),
            dict(missing_id(source.replace("#old", "#up"), "stale"), stdout="second error"), SUCCESS]
        row = self.check()
        self.assertEqual(row["status"], "passed")
        self.assertEqual(self.plan, original)
        self.assertEqual(row["test_code"], CODE)
        self.assertEqual(self.client.delete_sandbox.call_count, 3)
        bodies = [json.loads(call.args[1]) for call in self.gateway.complete_text.call_args_list[1:]]
        self.assertEqual([b["report"] for b in bodies], [original, original])
        self.assertIn("second error", bodies[1]["output"])
        self.assertIn("fixture", bodies[1]["previous_diagnostic"])
        evidence = verify_case_set(self.plan, self.plan["steps"][0], row["snapshot_sha256"], {"case_results":[row]})
        history = evidence["records"][0]["diagnostics"]
        self.assertEqual([d["result"] for d in history], ["failed", "passed"])
        self.assertEqual(history[0]["replacement_sha256"], history[1]["script_sha256"])
        self.assertNotIn("test_code", str(history))

    def test_rejected_verdict_edit_can_be_followed_by_a_proven_binding(self):
        source = CODE.replace("#up", "#old", 1)
        self.gateway.complete_text.side_effect = [
            json.dumps(dict(code=source)), change("110", "1"), change("#old", "#up")]
        self.client.run_command.side_effect = [missing_id(source, "old"), SUCCESS]
        row = self.check()
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(row["test_code"], CODE)
        self.assertEqual(len(row["diagnostics"]), 2)
        self.assertEqual(self.client.run_command.call_count, 2)

    def test_python_step_repair_and_product_attribution(self):
        self.plan["cases"][0]["profile"] = "python_unittest"
        source = ("import unittest\nclass Test(unittest.TestCase):\n"
                  "    def test_result(self):\n"
                  "        configure('old')\n        self.assertEqual(result(), 5)\n")
        self.gateway.complete_text.side_effect = [json.dumps(dict(code=source)), change("old", "setup"),
            change("setup", "ready"), json.dumps(dict(kind="product", reason="wrong value"))]
        self.client.run_command.return_value = FAILURE
        row = self.check(files={"mod.py":b"value = 4"})
        self.assertEqual(row["failure_kind"], "product")
        self.assertEqual(row["test_code"], source.replace("old", "ready"))
        self.assertEqual(row["status"], "failed")
        self.assertEqual(self.client.delete_sandbox.call_count, 3)
        self.assertEqual([r["kind"] for r in row["diagnostics"]], ["test_script", "test_script", "product"])

    def test_run_real_python_fixtures_without_changing_subject_or_expectation(self):
        self.plan["cases"][0].update(profile="python_unittest", actions=["load a data file"])
        self.plan["criteria"][0].update(verify="read", expected="return the record count")
        source = """import unittest
from counter import count, select
class Case(unittest.TestCase):
    def test_result(self):
        select('missing.csv', 'bad-encoding')
        self.assertEqual(count(), 2)
"""
        module = b"""from pathlib import Path
def select(path, encoding):
    global data
    data = Path(path).read_text(encoding=encoding)
def count():
    return len(data.splitlines())
"""
        self.gateway.complete_text.side_effect = [json.dumps(dict(code=source)),
            change("missing.csv", "input.csv"), change("bad-encoding", "utf-8")]
        seen = []

        def execute(sid, argv, *args):
            bundle = self.client.upload_files.call_args.args[1]
            self.assertEqual(bundle["counter.py"], module)
            self.assertIn(b"self.assertEqual(count(), 2)", bundle["_sa_independent_case.py"])
            with TemporaryDirectory() as directory:
                for path, data in bundle.items():
                    Path(directory, path).write_bytes(data)
                run = subprocess.run([sys.executable, *argv[1:]], cwd=directory, capture_output=True,
                                     text=True, timeout=15)
                seen.append(run.returncode)
                return dict(exit_code=run.returncode, stdout=run.stdout, stderr=run.stderr)

        self.client.run_command.side_effect = execute
        row = self.check(files={"counter.py":module, "input.csv":b"a\nb\n"})
        self.assertEqual(seen, [1, 1, 0])
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["test_count"], 1)

    def test_cycle_and_budget_stop_without_replaying_old_patches(self):
        # A live browser target may no longer be exchanged for an arbitrary ID.
        # Exercise the shared retry policy with editable Python fixture setup.
        self.plan["cases"][0]["profile"] = "python_unittest"
        source = ("import unittest\nclass Test(unittest.TestCase):\n"
                  "    def test_value(self):\n        configure('#up')\n        self.assertEqual(read(), 1)\n")
        self.client.run_command.return_value = FAILURE
        for edits, runs in [([("#up", "#x"), ("#x", "#up")], 2),
                            ([("#up", "#x"), ("#x", "#y"), ("#y", "#z")], 4)]:
            with self.subTest(edits=edits):
                self.probes = dom.StepProbes()
                self.client.run_command.reset_mock()
                self.gateway.complete_text.reset_mock()
                self.gateway.complete_text.side_effect = [json.dumps(dict(code=source))] + [
                    change(a, b) for a,b in edits]
                row = self.check()
                self.assertEqual(row["status"], "failed")
                self.assertEqual(self.client.run_command.call_count, runs)
                self.assertEqual(row["repair_stop"], "cycle" if runs == 2 else "limit")
                self.assertIn("TC01", dom.blocked_reason([dict(evidence=dict(case_results=[row]))]))
                self.check()
                self.assertEqual(self.gateway.complete_text.call_count, 1 + len(edits))

    def test_scope_change_invalidates_script_cache(self):
        self.client.run_command.return_value = SUCCESS
        self.gateway.complete_text.side_effect = [json.dumps(dict(code=src)) for src in (CODE, CODE.replace("up", "next"))]
        self.check()
        self.plan["criteria"][0]["expected"] = "new approved value"
        self.assertIn("#next", self.check()["test_code"])

    def test_cancellation_after_diagnosis_never_runs_or_remembers_replacement(self):
        source = CODE.replace("#up", "#old", 1)
        self.gateway.complete_text.side_effect = [json.dumps(dict(code=source)), change("#old", "#up")]
        self.client.run_command.return_value = missing_id(source, "old")
        row = self.check(cancelled=lambda: self.gateway.complete_text.call_count == 2)
        self.assertEqual(row["status"], "not_verified")
        self.assertEqual(self.client.run_command.call_count, 1)
        self.assertEqual(self.probes.scripts["case:TC01"], source)

    def test_page_error_and_frozen_book_do_not_start_diagnosis(self):
        self.gateway.complete_text.return_value = json.dumps(dict(code=CODE))
        self.client.run_command.return_value = dict(FAILURE, stdout="pageerror: uncaught exception")
        self.assertEqual(self.check()["status"], "failed")
        self.plan["frozen"] = True
        self.client.run_command.return_value = FAILURE
        self.assertEqual(self.check()["status"], "failed")
        self.assertEqual(self.gateway.complete_text.call_count, 2)

    def test_later_patch_cannot_change_target_after_legitimate_fix(self):
        source = CODE.replace("#up", "#old", 1)
        self.gateway.complete_text.side_effect = [json.dumps(dict(code=source)), change("#old", "#up"),
                                                  change("'1')", "'0')")]
        self.client.run_command.side_effect = [missing_id(source, "old"), FAILURE]
        row = self.check()
        self.assertEqual(row["repair_stop"], "protected_check")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["test_code"], CODE)
        self.assertEqual(self.client.run_command.call_count, 2)

    def test_refuse_weakened_or_retargeted_probes(self):
        loop = CODE.replace("page.locator('#up').tap()", "for i in range(3): page.locator('#button').tap()")
        assertion = "self.assertEqual(page.locator('#count').inner_text(), '1')"
        for patch in [
            change("'1')", "'0')"), change("110)", "10)"), change("range(3)", "range(1)"),
            change(assertion, "self.assertTrue(True)"), change(assertion, "if False: " + assertion),
            change(assertion, "return\n        " + assertion),
            change(assertion, "False and " + assertion),
            change(assertion, "self.assertEqual = print\n        " + assertion),
            change(".tap()", ".is_visible()"), change("#up", "#alt", criteria=[]),
            change("#up", "#alt", status="passed"), change("#up", "#alt", case={"expected":"changed"}),
        ]:
            with self.subTest(patch=patch):
                self.gateway.complete_text.return_value = patch
                self.assertIsNone(repair_probe(self.gateway, self.plan, self.plan["criteria"][0], {},
                    dict(test_code=loop, output="failed", status="failed"), ""))

    def test_lock_indirect_expectations_and_repeat_count(self):
        source = """import unittest
class Repeat(unittest.TestCase):
    def test_loop(self):
        repeats = 3
        expected = 123
        target = expected
        for _ in range(repeats):
            self.assertEqual(read_value(), target)
"""
        for before, after in [("repeats = 3", "repeats = 1"), ("123", "0"), ("target = expected", "target = 0")]:
            self.gateway.complete_text.return_value = change(before, after)
            self.assertIsNone(repair_probe(self.gateway, self.plan, self.plan["criteria"][0], {},
                                           dict(test_code=source, output="failed", status="failed"), ""))

    def test_diagnosis_stop_conditions(self):
        for kind in ("product", "environment", "uncertain"):
            self.probes = dom.StepProbes()
            self.client.run_command.return_value = FAILURE
            self.gateway.complete_text.side_effect = [json.dumps(dict(code=CODE)), json.dumps(
                dict(kind=kind, reason="fixture", edits=[dict(before="110", after="100")]))]
            row = self.check()
            self.assertEqual(row["failure_kind"], kind)
            self.assertEqual(row["test_code"], CODE)
        self.assertEqual(self.client.run_command.call_count, 3)
