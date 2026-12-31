"""Regression tests for approved operations and runner-owned target disambiguation."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from super_agent.application import execution_book as book
from super_agent.application import acceptance_contract as rules
from super_agent.runtime import dashboard_dom as dom
from super_agent.runtime.browser_targets import _unique_change, target_observer
from super_agent.runtime.delivery_review import review_delivery
from super_agent.runtime.probe_guard import preserves_checks
from super_agent.runtime.probe_repair import repair_probe
from super_agent.tools.cli.testing import snapshot
from tests.test_dashboard_dom import CODE, FILES, GRANTS, SUCCESS, book as legacy, verify
from tests.test_execution_book import proposal
from super_agent.config import Config


def document(web=True):
    draft = proposal()
    case = draft["cases"][0]
    case.update(actions=["activate"], preconditions=[], expected="one", evidence="value",
                profile="dashboard_dom" if web else "python_unittest")
    draft["cases"] = [case]
    draft["steps"] = [dict(id="P", objective="count", requires=[], case_ids=["T1"],
                           artifacts=["web/index.html" if web else "main.py"])]
    draft["requirements"] = draft["requirements"][:1]
    draft["requirements"][0]["criteria"][0].update(verify="activate", expected="one")
    case["contract"] = dict(repeat=2, steps=[
        dict(action=0, op="number", target="#count", cmp="eq", value=0),
        dict(action=1, op="click", target="#up"),
        dict(action=1, op="number", target="#count", cmp="delta", value=1),
    ] if web else [dict(action=1, op="stdout", script="main.py", stdin="2\n", cmp="eq", value="4\n")])
    return draft


def approved(web=True):
    return book.normalize(document(web), 1, "request")


def trace(value=1, key="up"):
    return dict(exit_code=0, stdout=json.dumps([0, ["click", [key], "", False, 50], value]), stderr="")


def client_for(*responses):
    client = Mock()
    client.create_sandbox.side_effect = [str(i) for i in range(20)]
    client.run_command.side_effect = list(responses)
    return client


class ContractTests(unittest.TestCase):
    def test_display_digest_and_old_worker_rejection(self):
        plan = approved()
        self.assertIn("重复 2 次", book.render(plan))
        self.assertIn("#count", book.render(plan))
        self.assertNotEqual(plan["version"], book.digest({k: v for k, v in plan.items() if k != "version"}))
        book.load_approved_plan(dict(book.workflow(plan, "approved", "approval"), plan=plan))
        for field, value in [("repeat", 1), ("steps", [])]:
            altered = copy.deepcopy(plan)
            altered["cases"][0]["contract"][field] = value
            with self.assertRaises(book.ExecutionBookError):
                book.validate_plan(altered)
        old = proposal()
        plan = book.normalize(old, 1, "task")
        self.assertNotIn("contract", plan["cases"][0])
        self.assertEqual(plan["version"], book.digest({k: v for k, v in plan.items() if k != "version"}))

    def test_closed_schema_and_complete_actions(self):
        for change in [dict(target=".first"), dict(target="#up,#other"), dict(action=2),
                       dict(code="return True"), dict(op="evaluate"), dict(op="click", value=False)]:
            draft = document()
            draft["cases"][0]["contract"]["steps"][1].update(change)
            with self.subTest(change=change), self.assertRaises(book.ExecutionBookError):
                book.normalize(draft, 1, "id")
        for field, value in [("repeat", True), ("repeat", 0), ("repeat", 11), ("extra", False)]:
            draft = document()
            draft["cases"][0]["contract"][field] = value
            with self.assertRaises(book.ExecutionBookError):
                book.normalize(draft, 1, "id")
        draft = document(False)
        draft["cases"][0]["contract"]["steps"][0]["script"] = "../main.py"
        with self.assertRaises(book.ExecutionBookError):
            book.normalize(draft, 1, "id")

    def test_independent_web_operations_reject_incomplete_or_reused_evidence(self):
        plan = approved()
        before = copy.deepcopy(plan)
        client = client_for(trace(), trace(), SUCCESS)
        row, = verify(client, plan=plan)
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(plan, before)
        self.assertEqual(client.delete_sandbox.call_count, 3)
        for upload in client.upload_files.call_args_list[:2]:
            self.assertNotIn("_sa_independent_case.py", upload.args[1])
        self.assertNotIn("cmp", client.run_command.call_args_list[0].args[1][-1])
        def verdict(rows):
            return book.verify_case_set(plan, plan["steps"][0], snapshot(FILES), dict(case_results=rows))
        self.assertEqual(verdict([row])["passed"], ["TC01"])
        self.assertFalse(verdict([row, row])["passed"])
        for field in ["version", "case_id", "snapshot", "runner", "trials"]:
            bad = copy.deepcopy(row)
            bad["contract_evidence"].pop(field)
            self.assertFalse(verdict([bad])["passed"])
        for mutate in [lambda t: t.pop(), lambda t: t[1].update(run=t[0]["run"]),
                       lambda t: t[0]["actual"].pop(), lambda t: t[1]["actual"].__setitem__(2, 0),
                       lambda t: t[1].update(index=1), lambda t: t[0].update(events=[])]:
            bad = copy.deepcopy(row)
            mutate(bad["contract_evidence"]["trials"])
            self.assertFalse(verdict([bad])["passed"])
            completed = [dict(snapshot_sha256=snapshot(FILES), evidence=dict(case_results=[bad]))]
            self.assertFalse(book.verify_plan_coverage(plan, completed)["passed"])

    def test_product_failure_cannot_be_overruled_by_a_green_script(self):
        for responses, kind in [([trace(), trace(2), SUCCESS], "product"),
                                ([trace(key="other"), SUCCESS], "uncertain"),
                                ([SUCCESS], "uncertain")]:
            client, plan = client_for(*responses), approved()
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(dict(code=CODE))
            row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
            self.assertTrue(row["contract_failure"])
            self.assertEqual(row["failure_kind"], kind)
            self.assertNotEqual(row["status"], "passed")
            gateway.complete_text.assert_called_once()
            self.assertNotIn("test_code", row)
            self.assertEqual(client.run_command.call_count, 2 if kind == "product" else 1)

    def test_prior_counterexample_bound_to_snapshot_in_one_session(self):
        plan, scope = approved(), dom.StepProbes()
        client = client_for(trace(2), trace(), trace(), SUCCESS, trace(), trace(), SUCCESS)
        row, = verify(client, plan=plan, step_probes=scope)
        self.assertEqual(row["failure_kind"], "product")
        row, = verify(client, plan=plan, step_probes=scope)
        self.assertEqual(row["repair_stop"], "conflict")
        row, = verify(client, plan=plan, step_probes=scope, files=dict(FILES, extra=b"revision"))
        self.assertEqual(row["status"], "passed")

    def test_no_contract_downgrade_at_final_or_manual_review(self):
        plan = approved()
        cfg = Config(opensandbox_image=dom.BROWSER_IMAGE, verifier_permissions=GRANTS)
        fake = dict(status="passed", case_id="TC01", snapshot_sha256=snapshot(FILES),
                    executor="independent_verifier", profile="dashboard_dom", actual="ok",
                    output="ok", evidence_ref="case:TC01:1")
        gateway = Mock(model_name="offline")
        gateway.complete_text.return_value = json.dumps(dict(items=[
            dict(id="AC01", status="passed", failure_kind="none",
                 evidence=["case:TC01:1"], fix="", actual="ok")]))
        for prior in [None, dict(plan=plan, snapshot_sha256=snapshot(FILES), checks=[])]:
            with patch("super_agent.model_management.gateway", return_value=gateway):
                result = review_delivery(cfg, {"text":"test"}, dict(changed_files=list(FILES), diff_preview=""),
                                         [], "", files=FILES, baseline={}, permissions=GRANTS, client=Mock(),
                                         cancelled=lambda: False, plan=plan, recheck=prior,
                                         case_verifier=lambda *a, **kw: [dict(fake)])
            self.assertFalse(result["approved"])
            self.assertTrue(any(r.get("contract_failure") for r in result["checks"]))

    def test_python_stdout_compared_outside_the_generated_module(self):
        plan = approved(False)
        code = ("import unittest\nclass Case(unittest.TestCase):\n"
                "    def test_smoke(self): self.assertTrue(True)\n")
        for value, expected in [(4, "passed"), (3, "failed")]:
            gateway = Mock()
            gateway.complete_text.side_effect = [json.dumps(dict(code=code)),
                json.dumps(dict(decision="equivalent", reason="independent stdout", coverage=["observe output"]))]
            client = Mock()
            def run(sid, argv, *args):
                with tempfile.TemporaryDirectory() as temp:
                    for name, content in client.upload_files.call_args.args[1].items():
                        Path(temp, name).write_bytes(content)
                    p = subprocess.run([sys.executable, *argv[1:]], cwd=temp, capture_output=True,
                                       text=True, timeout=25)
                    return dict(exit_code=p.returncode, stdout=p.stdout, stderr=p.stderr)
            client.run_command.side_effect = run
            row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes(),
                          files={"main.py": f"print({value})\n".encode()})
            self.assertEqual(row["status"], expected, row)
            self.assertEqual(client.run_command.call_count, 3 if value == 4 else 1)
            self.assertEqual(gateway.complete_text.call_count, 2 if value == 4 else 1)

    def test_python_function_entry_requires_real_execution(self):
        from super_agent.runtime.delivery_review import _PROBE_ARGV
        for outcome, expected in (("True", 0), ("False", 1), ("1 / 0", 1)):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temp:
                Path(temp, "_sa_independent_case.py").write_text(
                    "def verify():\n    return " + outcome + "\n", encoding="utf-8")
                run = subprocess.run([sys.executable, *_PROBE_ARGV[1:]], cwd=temp, capture_output=True,
                                     text=True, timeout=15)
                self.assertEqual(run.returncode, expected, run.stderr)
                self.assertIn("Ran 1 test", run.stderr)

    def test_numeric_time_thresholds_and_baselines(self):
        for cmp, value, valid, invalid in [("le", 200, 200, 201), ("ge", 150, 150, 149),
                                          ("range", [90,110], 100, 120)]:
            c = rules.validate(dict(repeat=1, steps=[dict(action=1, op="count", target="#items",
                                                          cmp=cmp, value=value)]), "dashboard_dom", ["count"])
            self.assertFalse(rules.mismatch(c, [valid]))
            self.assertTrue(rules.mismatch(c, [invalid]))
            self.assertTrue(rules.mismatch(c, [True]))


ROLE_CODE = """import unittest
class PageTest(unittest.TestCase):
    def test_notification(self):
        page = self.page
        notice = page.get_by_role('status')
        page.locator('#apply').click()
        self.assertEqual(notice.inner_text(), 'Saved')
"""


def role_failure(code=ROLE_CODE):
    proof = dict(kind="role", name="notice", role="status", source=hashlib.sha256(code.encode()).hexdigest())
    return dict(exit_code=1, stdout="", stderr=(
        "=== Super-Agent outer unittest report ===\n"
        'Error: strict mode violation: get_by_role("status") resolved to 2 elements\n'
        "Ran 1 test in 0.1s\nFAILED (errors=1)\nSA_TARGET " + json.dumps(proof) + "\n"))


class TargetTests(unittest.TestCase):
    @patch("super_agent.runtime.browser_targets._candidates")
    def test_initial_read_requires_same_binding_after_trusted_input(self, candidates):
        before = dict(notice=["p", "status", "Idle"], total=["output", None, "1"])
        after = dict(before, notice=["p", "status", "Editing"])
        page, events = Mock(), []
        page.locator.return_value.evaluate_all.return_value = ["apply", "notice", "total"]
        candidates.return_value = before
        with patch.object(Path, "read_text", return_value=ROLE_CODE):
            _, bind, pending = target_observer(page, events)
        reload_page = page.on.call_args.args[1]
        field = bind("status", "notice")
        field.locator.count.return_value = 1
        field.locator.inner_text.return_value = "Editing"
        candidates.return_value = after
        self.assertEqual(field.inner_text(), "Editing")
        self.assertTrue(pending)
        events.append("keydown")
        bind("status", "notice").inner_text()
        self.assertTrue(pending)
        field.inner_text()
        self.assertFalse(pending)

        # An input from a previous document cannot confirm a fresh read.
        candidates.return_value = before
        reload_page()
        candidates.return_value = after
        field.inner_text()
        self.assertTrue(pending)
        # Reloading cannot discharge the still-provisional read.
        candidates.return_value = before
        reload_page()
        candidates.return_value = after
        events.append("keydown")
        field.inner_text()
        self.assertTrue(pending)
        candidates.return_value = dict(after, total=["output", None, "2"])
        with self.assertRaisesRegex(RuntimeError, "Unverified observation"):
            field.inner_text()
        self.assertTrue(pending)

    def test_python_helper_cannot_replace_the_observed_value(self):
        code = ("import unittest\ndef observe():\n    return subject()\n"
                "class Case(unittest.TestCase):\n"
                "    def test_subject(self): self.assertEqual(observe(), 4)\n")
        gateway = Mock()
        gateway.complete_text.return_value = json.dumps(dict(kind="test_script", reason="fixture",
            edits=[dict(before="return subject()", after="return 4")]))
        record = dict(profile="python_unittest", test_code=code, status="failed", output="error")
        self.assertIsNone(repair_probe(gateway, legacy(), {"case":{"id":"TC01"}}, {}, record, ""))

    def test_snapshot_change_during_repair_does_not_cache_success(self):
        scope, plan = dom.StepProbes(), legacy()
        first = dict(profile="dashboard_dom", status="failed", test_code=ROLE_CODE,
                     snapshot_sha256="initial", output="error", actual="error",
                     target_evidence=json.loads(role_failure()["stderr"].split("SA_TARGET ")[1]))
        row = scope.run(lambda _: dict(status="passed", snapshot_sha256="other"),
                        ROLE_CODE, lambda: None, plan, plan["cases"][0], plan["criteria"][0], {},
                        dom.validate_probe, lambda: False, initial_result=first)
        self.assertEqual(row["status"], "not_verified")
        self.assertEqual(scope.scripts["case:TC01"], ROLE_CODE)

    def test_evidence_bound_repair_on_step_and_replay(self):
        for scope in [dom.StepProbes(), None]:
            plan = legacy()
            scripts = scope.scripts_for(plan) if scope else {}
            scripts["case:TC01"] = ROLE_CODE
            client = client_for(role_failure(), SUCCESS)
            gateway = Mock()
            row, = verify(client, gateway=gateway, plan=plan, probes=scripts, step_probes=scope)
            self.assertEqual(row["status"], "passed", row)
            gateway.complete_text.assert_not_called()
            expected = ROLE_CODE.replace("page.get_by_role('status')", "self.observed_role('status', 'notice')")
            self.assertEqual(row["test_code"], expected)
            self.assertEqual(client.delete_sandbox.call_count, 2)
            self.assertEqual(scripts["case:TC01"], expected)
            self.assertIn("strict mode violation", row["diagnostics"][0]["actual"])

    def test_frozen_and_stale_evidence_never_changes_script(self):
        for frozen in (True, False):
            plan = legacy()
            plan["cases"][0]["frozen"] = frozen
            client = client_for(role_failure(ROLE_CODE if frozen else ROLE_CODE + " "))
            scope = dom.StepProbes()
            scope.scripts_for(plan)["case:TC01"] = ROLE_CODE
            row, = verify(client, plan=plan, step_probes=scope)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(client.run_command.call_count, 1)

    def test_ambiguous_or_changing_competitors(self):
        initial = dict(notice=["p", "status", "Ready"], other=["output", None, "0"])
        after = dict(initial, notice=["p", "status", "Done"])
        self.assertTrue(_unique_change(initial, after, "status", "notice"))
        for altered in [initial, dict(after, other=["output", None, "1"]),
                        dict(after, other=["output", "status", "0"]),
                        dict(after, extra=["p", "status", "Done"]), dict(after, notice=["div", "status", "Done"])]:
            self.assertFalse(_unique_change(initial, altered, "status", "notice"))
        self.assertFalse(_unique_change(initial, after, "status", "other"))

    def test_unproven_retarget_and_preference_for_expected_text_are_refused(self):
        code = ROLE_CODE.replace("page.get_by_role('status')", "page.locator('#notice')")
        for change in ["page.locator('#other')", "page.locator('#missing')",
                       "page.get_by_text('Saved')", "page.get_by_role('status').first"]:
            original = "page.locator('#notice')"
            self.assertFalse(preserves_checks(code, code.replace(original, change)))
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(dict(kind="test_script", reason="locator",
                edits=[dict(before=original, after=change)]))
            result = repair_probe(gateway, legacy(), {}, {}, dict(
                profile="dashboard_dom", test_code=code, status="failed", output="error"), "")
            self.assertIsNone(result)
