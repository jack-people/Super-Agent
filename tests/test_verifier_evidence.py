"""Cross-product checks for late-bound evidence and immutable adjudication."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from super_agent.application import acceptance_contract as rules, execution_book as book
from super_agent.runtime import dashboard_dom as dom
from super_agent.runtime.probe_guard import observed_repair
from super_agent.runtime.browser_targets import resource_reads
from super_agent.tools.cli.testing import snapshot
from tests.test_acceptance_contract import document, client_for
from tests.test_dashboard_dom import verify

FORM = {
    "web/index.html": b"""<!DOCTYPE html><link rel="stylesheet" href="layout.css">
    <button id="publish">Submit</button><button id="discard">Cancel</button>
    <output aria-label="Items">1</output><p role="status" aria-label="Delivery">Draft</p>
    <script src="send.js"></script>""",
    "web/layout.css": b"button { padding: 1rem }",
    "web/send.js": b"""document.querySelector('#publish').onclick=()=>{
        document.querySelector('p').textContent='Sent'
    }""",
}
ROLE = dict(bindings={"@send": "role", "@receipt": "role"}, resources="responses")
STALE = dict(bindings={"@send": "#retired", "@receipt": "role"}, resources="timeline")


def draft():
    proposal = document()
    case = proposal["cases"][0]
    case.update(actions=["Click Submit and verify the delivery status"], expected="Sent",
                evidence="click, visible status, local resources, no script errors")
    proposal["requirements"][0]["criteria"][0].update(verify=case["actions"][0], expected="Sent")
    case["contract"] = dict(mode="complete", repeat=1, subjects={
        "@send": {"role": "button", "name": "Submit"},
        "@receipt": {"role": "status", "name": "Delivery"},
    }, steps=[
        dict(action=0, op="text", target="@receipt", cmp="eq", value="Draft"),
        dict(action=1, op="click", target="@send"),
        dict(action=1, op="text", target="@receipt", cmp="eq", value="Sent"),
        dict(action=1, op="loaded", path="/web/send.js", cmp="eq", value=True),
        dict(action=1, op="no_external", cmp="eq", value=True),
        dict(action=1, op="no_errors", cmp="eq", value=True),
    ])
    return proposal


def approved_form():
    return book.normalize(draft(), 1, "form")


def response(values):
    return dict(exit_code=0, stderr="", stdout=json.dumps(values))


def observation(value="Sent"):
    return response(dict(values=["Draft", ["click", ["send"], "", False, 24], value, True, True, True],
                         observations=dict(complete=True, screens={}, errors=0, external=0,
                                           loaded=["/web/send.js"], requests=["/web/send.js"])))


def gap(prefix=None, external=0):
    return response(dict(gap="wrong binding", prefix=prefix or [],
                         observations=dict(screens={}, errors=0, external=external)))


def two_stage():
    data = draft()
    case = copy.deepcopy(data["cases"][0])
    case.update(id="T2", actions=["Inspect submitted document", "Click Recall"],
                preconditions=["Already submitted"], expected="Draft",
                contract=dict(mode="supplement", repeat=2, subjects={
                    "@recall": dict(role="button", name="Recall"),
                    "@receipt": dict(role="status", name="Delivery"),
                }, steps=[dict(action=1, op="screenshot", cmp="eq", value=True),
                          dict(action=2, op="click", target="@recall"),
                          dict(action=2, op="text", target="@receipt", cmp="eq", value="Draft"),
                          dict(action=2, op="no_errors", cmp="eq", value=True)]))
    data["cases"].append(case)
    data["steps"].append(dict(id="Q", requires=["P"], case_ids=["T2"], artifacts=["web/index.html"],
                              objective="Recall the submitted document"))
    return book.normalize(data, 1, "review")


OBSERVE = """import unittest
class Case(unittest.TestCase):
    def test_submit(self):
        page = self.page
        button = page.locator('#publish')
        self.assertTrue(button.is_disabled())
        self.assertTrue(button.is_visible())
        button.click()
        self.assertEqual(page.locator('p').inner_text(), 'Sent')
        self.assertTrue(page.screenshot())
"""


class SetupTests(unittest.TestCase):
    def test_only_unambiguous_approved_same_page_entry(self):
        plan = two_stage()
        case = plan["cases"][1]
        self.assertEqual(rules.entry_action(plan, case)["source"], "TC01")
        plan["steps"][0]["artifacts"] = ["other.html"]
        self.assertIsNone(rules.entry_action(plan, case))
        plan["steps"][0]["artifacts"] = ["web/index.html"]
        alternative = copy.deepcopy(plan["cases"][0])
        alternative["id"] = "TC03"
        alternative["contract"]["subjects"]["@send"]["name"] = "Archive"
        plan["cases"].insert(1, alternative)
        plan["steps"][0]["case_ids"].append("TC03")
        self.assertIsNone(rules.entry_action(plan, case))
        for op in ("text", "visible", "click", "fill", "down"):
            trial = copy.deepcopy(case["contract"])
            trial["steps"][0]["op"] = op
            self.assertIsNone(rules.phase_target(trial))

    def test_observation_needs_real_failure_and_separate_blind_approval(self):
        from tests.test_dashboard_dom import SUCCESS, FAILURE
        source_error = 'File "_sa_independent_case.py", line 6, in test_submit\nAssertionError: False is not true'
        failure = dict(FAILURE, stderr=FAILURE["stderr"].replace("AssertionError: 0 != 1", source_error))
        for requirement, vote, expected in [
            ("Sent", "equivalent", "passed"), ("Sent", "reject", "failed"),
            ("Sent", "unknown", "failed"), ("Sent and disabled", "equivalent", "failed"),
            ("发送按钮必须禁用", "equivalent", "failed"),
        ]:
            with self.subTest(requirement=requirement, vote=vote):
                data = draft()
                data["cases"][0]["contract"]["mode"] = "supplement"
                data["cases"][0]["expected"] = requirement
                plan = book.normalize(data, 1, "form")
                original = copy.deepcopy(plan)
                gateway = Mock()
                gateway.complete_text.side_effect = [
                    json.dumps(ROLE), json.dumps(dict(code=OBSERVE)),
                    json.dumps(dict(kind="test_script", reason="incidental",
                                    edits=[dict(before="self.assertTrue(button.is_disabled())",
                                                after="print(button.is_disabled())")])),
                    json.dumps(dict(decision=vote if requirement == "Sent" else "reject",
                                    reason="independent review", coverage=["submit and observe"])),
                    json.dumps(dict(kind="uncertain"))]
                row, = verify(client_for(observation(), failure, observation(), SUCCESS),
                              plan=plan, files=FORM, gateway=gateway, step_probes=dom.StepProbes())
                self.assertEqual(row["status"], expected, row)
                self.assertEqual(plan, original)
                if expected == "passed":
                    audit = json.loads(gateway.complete_text.call_args.args[1])
                    self.assertEqual(set(audit), {"book", "case_id", "proposed"})
                    self.assertIn("button.is_disabled()", row["test_code"])
                    self.assertIn("self.assertEqual", row["test_code"])
                    self.assertEqual(row["diagnostics"][0]["rewrite_review"]["coverage"], ["submit and observe"])
                else:
                    self.assertEqual(row["test_code"], OBSERVE)

    def test_setup_changes_cannot_edit_verdict_or_input(self):
        from super_agent.runtime.probe_setup import control_observation, setup_only
        self.assertIsNone(control_observation(OBSERVE, "AssertionError: False", {}))
        self.assertIsNone(control_observation(OBSERVE, 'File "_sa_independent_case.py", line 9, in test\nAssertionError:', {}))
        code = ("data = [(x, True) for x in range(1, 6)]\n"
                "data.extend((x, True) for x in range(7, 9))\n"
                "state = page.evaluate('() => fixtures.prepare()')\n"
                "for item in data:\n    page.keyboard.press('Enter')\n    self.assertEqual(state, 42)")
        for old, new in [("7, 9", "7, 12"), ("prepare()", "prepare({seed: 7})")]:
            self.assertTrue(setup_only(code, code.replace(old, new)))
        pair = code + "\nrestored = page.evaluate('() => fixtures.prepare()')\nself.assertEqual(restored, state)"
        self.assertTrue(setup_only(pair, pair.replace("prepare()", "prepare({point:{x:0,y:2}})")))
        self.assertFalse(setup_only(pair, pair.replace("prepare()", "prepare({point:3})")
                                   .replace("point:3", "point:2", 1)))
        for old, new in [("42", "41"), ("Enter", "Escape"), ("in data:", "in []:"),
                         ("7, 9", "7, 8"), ("1, 6", "1, 1"), ("1, 6", "0, 10000000"),
                         ("7, 9", "7, read()"), ("prepare()", "prepare({seed: run()})"),
                         ("prepare()", "prepare(); return true"), ("assertEqual", "assertNotEqual")]:
            self.assertFalse(setup_only(code, code.replace(old, new)), new)

    def test_cannot_exchange_distinct_visual_properties(self):
        from super_agent.runtime.probe_setup import setup_only
        code = "v = page.evaluate('el => getComputedStyle(el).borderLeftWidth')"
        self.assertFalse(setup_only(code, code.replace("borderLeftWidth", "outlineWidth")))

    def test_real_product_defect_can_be_fixed_in_mixed_batch(self):
        stopped = dict(case_id="A", status="failed", profile="dashboard_dom",
                       failure_kind="test_script", repair_stop="protected_check")
        defect = dict(stopped, case_id="B", failure_kind="product", repair_stop="product")
        def check(*rows):
            return dom.blocked_reason([dict(evidence=dict(case_results=rows))])
        self.assertFalse(check(stopped, defect))
        self.assertTrue(check(stopped))
        self.assertTrue(check(stopped, dict(defect, cleanup_failed=True)))
        self.assertTrue(check(defect, dict(stopped, repair_stop="conflict")))


class EvidenceTests(unittest.TestCase):
    def test_approved_operations_reach_worker_and_repair_briefs(self):
        from tests.test_execution_book_context import make_v2_context, brief_of
        plan = approved_form()
        manager, _, _ = make_v2_context(self, plan=plan)
        brief = brief_of(manager.before_request(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "submit"}], [], 1))
        repair = book.render_repair_brief(plan, {}, {"id": "repair", "case_ids": ["TC01"]})
        for message in (brief, repair):
            contract = next(line.strip() for line in message.splitlines() if line.strip().startswith("{"))
            self.assertEqual(json.loads(contract), plan["cases"][0]["contract"])
            self.assertIn("可访问角色和名称必须精确匹配", message)

    def test_supplement_reports_missing_identity_then_runs_script_only_on_revised_page(self):
        from tests.test_dashboard_dom import CODE, SUCCESS
        from tests.test_execution_book_context import make_v2_context
        from tests.test_jit_context import ReplayClient
        from super_agent.runtime.model_worker import run_tool_loop
        proposal = draft()
        proposal["cases"][0]["contract"]["mode"] = "supplement"
        plan = book.normalize(proposal, 1, "form")
        original = copy.deepcopy(plan)
        manager, _, _ = make_v2_context(self, plan=plan)
        failed = json.loads(gap()["stdout"])
        failed["observations"]["identity_gap"] = {"index": 0, "matches": 0}
        client = client_for(response(failed), observation(), SUCCESS)
        gateway, scope = Mock(), dom.StepProbes()
        gateway.complete_text.side_effect = [json.dumps(ROLE), json.dumps(ROLE), json.dumps(dict(code=CODE)),
            json.dumps(dict(decision="equivalent", reason="independent review", coverage=["submit and observe"]))]
        bad = dict(FORM)
        bad["web/index.html"] = bad["web/index.html"].replace(b' aria-label="Delivery"', b"")
        rows = []

        def submit(name, args):
            return json.dumps(manager.step_complete(step_id="S01", revision=manager.state.revision,
                                                     artifact_refs=["web/index.html"], pending_checks=[]))

        def check(request):
            files = FORM if rows else bad
            row, = verify(client, plan=plan, files=files, gateway=gateway, step_probes=scope)
            rows.append(row)
            return dict(case_results=[row], step_id="S01", snapshot_sha256=snapshot(files))

        chat = ReplayClient([[("step_complete", {})], [("step_complete", {})]])
        outcome = run_tool_loop(client=chat, system_prompt="test", user_prompt="submit", tools=[],
                                execute_tool=submit, verify_step=check, context_manager=manager,
                                max_steps=5, deadline=1e12)
        self.assertEqual([r["status"] for r in rows], ["failed", "passed"], outcome.get("error"))
        self.assertEqual(rows[0]["failure_kind"], "product")
        self.assertIn("Delivery", rows[0]["actual"])
        self.assertEqual(len(rows[0]["contract_evidence"]["attempts"]), 1)
        self.assertNotIn("test_code", rows[0])
        self.assertIn("test_code", rows[1])
        self.assertTrue(manager.state.finished)
        self.assertEqual(plan, original)
        self.assertEqual(client.run_command.call_count, 3)

    def test_invalid_identity_or_untrusted_hint_cannot_establish_product_failure(self):
        data = json.loads(gap()["stdout"])
        data["observations"]["identity_gap"] = {"index": 1, "matches": 0}
        gateway = Mock()
        gateway.complete_text.return_value = json.dumps(ROLE)
        row, = verify(client_for(response(data)), files=FORM, plan=approved_form(), gateway=gateway)
        self.assertEqual(row["failure_kind"], "uncertain")
        self.assertEqual(row["status"], "not_verified")

    def test_proposal_locks_coverage_and_identity(self):
        plan = approved_form()
        self.assertIn("可访问名称为 Submit", book.render(plan))
        self.assertEqual(plan["cases"][0]["verification"], "complete")
        for key, value in (("repeat", 2), ("subjects", {}), ("mode", "supplement")):
            changed = copy.deepcopy(plan)
            changed["cases"][0]["contract"][key] = value
            with self.assertRaises(book.ExecutionBookError):
                book.validate_plan(changed)
        for problem in ["missing_input", "unbound", "foreign", "no_result", "audits_only", "no_error_check",
                        "button_visible", "unsupported_input"]:
            proposal = draft()
            steps = proposal["cases"][0]["contract"]["steps"]
            if problem == "missing_input":
                steps[1] = dict(op="visible", action=1, target="@send", cmp="eq", value=True)
            elif problem == "unbound":
                steps[2]["target"] = "@arbitrary"
            elif problem == "foreign":
                steps[3]["path"] = "https://other.invalid/data"
            elif problem == "no_error_check":
                steps.pop()
            elif problem == "audits_only":
                del steps[2]
            elif problem == "button_visible":
                steps[2] = dict(op="visible", action=1, target="@send", cmp="eq", value=True)
            elif problem == "unsupported_input":
                proposal["cases"][0]["actions"][0] = "Drag the entry"
            else:
                del steps[2:]
            with self.subTest(problem=problem), self.assertRaises(book.ExecutionBookError):
                book.normalize(proposal, 1, "form")

    def test_bad_rewrite_can_be_rejected_before_new_proposal(self):
        plan, scope = approved_form(), dom.StepProbes()
        before = copy.deepcopy(plan)
        client = client_for(gap(), observation(), observation())
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(x) for x in (dict(ROLE, value="Draft"), STALE, ROLE)]
        for _ in range(2):
            row, = verify(client, files=FORM, plan=plan, step_probes=scope, gateway=gateway)
            self.assertEqual(row["status"], "passed", row)
            self.assertTrue(book.verified_contract(plan, plan["cases"][0], row, snapshot(FORM)))
        self.assertEqual(plan, before)
        self.assertEqual(gateway.complete_text.call_count, 3)
        self.assertIn("wrong binding", gateway.complete_text.call_args.args[1])
        self.assertEqual(client.delete_sandbox.call_count, 3)
        for call in client.upload_files.call_args_list:
            self.assertEqual(call.args[1], FORM)
        self.assertNotIn("Sent", client.run_command.call_args.args[1][-1])
        proof = row["contract_evidence"]
        proof["trials"][0]["recipe"]["bindings"]["@send"] = "#discard"
        self.assertFalse(book.verified_contract(plan, plan["cases"][0], row, snapshot(FORM)))

    def test_cannot_rewrite_verdict_or_override_product_failure(self):
        plan, scope = approved_form(), dom.StepProbes()
        gateway = Mock()
        gateway.complete_text.return_value = json.dumps(ROLE)
        client = client_for(observation("Wrong"), observation())
        for status in ("failed", "not_verified"):
            row, = verify(client, files=FORM, plan=plan, step_probes=scope, gateway=gateway)
            self.assertEqual(row["status"], status, row)
        for prop in ("cmp", "value", "repeat", "steps", "script", "approved", "skip", "target"):
            with self.assertRaises(ValueError):
                rules.validate_recipe(plan["cases"][0]["contract"], dict(ROLE, **{prop: True}))
        self.assertEqual(client.run_command.call_count, 2)

    def test_product_failure_before_a_gap_survives_rechecks(self):
        plan = approved_form()
        for partial in (gap(["Changed"]), gap(external=1)):
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(ROLE)
            client = client_for(partial, observation(), observation())
            row, = verify(client, files=FORM, plan=plan, gateway=gateway)
            self.assertEqual(row["failure_kind"], "product")
            self.assertEqual(gateway.complete_text.call_count, 1)
            for _ in range(2):
                scope = dom.StepProbes()
                scope.restore(plan, row, snapshot(FORM))
                row, = verify(client, files=FORM, plan=plan, gateway=gateway, step_probes=scope)
                self.assertEqual(row["repair_stop"], "conflict")

    def test_pass_flag_cannot_replace_response_or_audit_evidence(self):
        plan = approved_form()
        gateway = Mock()
        gateway.complete_text.return_value = json.dumps(ROLE)
        for key, value in (("loaded", []), ("external", 1), ("errors", 1), ("complete", False)):
            record = json.loads(observation()["stdout"])
            record["observations"][key] = value
            row, = verify(client_for(response(record)), files=FORM, plan=plan, gateway=gateway)
            self.assertEqual(row["status"], "not_verified", row)

    def test_resource_rewrite_is_closed_and_bound_to_source(self):
        import hashlib
        from super_agent.runtime.probe_repair import repair_probe
        code = """data=page.evaluate("performance.getEntriesByType('resource').map(x=>x.name)")"""
        proof = dict(kind="resource_names", source=hashlib.sha256(code.encode()).hexdigest())
        self.assertEqual(observed_repair(dict(test_code=code, target_evidence=proof)), "data=self.resource_names()")
        self.assertIsNone(observed_repair(dict(test_code=code + " ", target_evidence=proof)))
        row = dict(test_code=code, target_evidence=proof, profile="dashboard_dom", status="failed")
        diagnostic = {}
        self.assertIsNone(repair_probe(None, {}, {"verify": "use Resource Timing"}, {}, row,
                                       "", diagnostic=diagnostic))
        self.assertEqual(diagnostic["stop"], "environment")
        for altered in ["x.name.toLowerCase()", "'expected'", "x.responseStatus"]:
            self.assertFalse(list(resource_reads(code.replace("x.name", altered))))

    def test_final_and_manual_reviews_replay_and_keep_negative_evidence(self):
        from super_agent.application.recheck import _approved
        from super_agent.config import Config
        from super_agent.runtime.delivery_review import review_delivery
        from tests.test_dashboard_dom import GRANTS
        cfg = Config(opensandbox_image=dom.BROWSER_IMAGE, verifier_permissions=GRANTS)
        plan = approved_form()
        gateway = Mock(model_name="offline")
        verdict = dict(items=[dict(id="AC01", status="passed", failure_kind="none",
                                   evidence=["case:TC01:1"], fix="", actual="ok")])
        gateway.complete_text.side_effect = lambda prompt, *a, **kw: json.dumps(
            ROLE if "observation recipe" in prompt else verdict)
        for initial, expected in [("Sent", True), ("Wrong", False)]:
            client = client_for(observation(initial), observation(), observation())
            scope = dom.StepProbes()
            verify(client, files=FORM, plan=plan, gateway=gateway, step_probes=scope)
            prior = None
            for _ in range(2):
                with patch("super_agent.model_management.gateway", return_value=gateway):
                    prior = review_delivery(cfg, {"text":"test"}, dict(changed_files=list(FORM), diff_preview=""),
                                            [], "", files=FORM, baseline={}, permissions=GRANTS, client=client,
                                            cancelled=lambda: False, plan=plan, recheck=prior,
                                            step_probes=None if prior else scope)
                self.assertEqual(prior["approved"], expected, prior["reason"])
                self.assertEqual(_approved(prior, plan, snapshot(FORM)), expected)
                checks = prior["checks"]
                row = next(r for r in checks if r.get("case_id"))
                self.assertFalse(_approved(dict(prior, checks=checks+[row]), plan, snapshot(FORM)))
            self.assertEqual(client.run_command.call_count, 3)

    def test_python_independent_check_needs_no_generated_oracle(self):
        proposal = document(False)
        proposal["cases"][0]["contract"].update(mode="complete", subjects={})
        plan = book.normalize(proposal, 1, "python")
        gateway = Mock()
        for value, expected in [("4\n", "passed"), ("3\n", "failed")]:
            row, = verify(client_for(response(value), response(value)), files={"main.py": b"print(4)"},
                          plan=plan, gateway=gateway)
            self.assertEqual(row["status"], expected, row)
        gateway.complete_text.assert_not_called()


@unittest.skipUnless(os.environ.get("SA_TEST_DASHBOARD_DOM") == "1", "needs isolated Chromium")
class EvidenceBrowserTests(unittest.TestCase):
    def setUp(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        self.client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                           api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(self.client.close)

    def test_repair_does_not_send_expectations_to_page(self):
        plan = approved_form()
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(STALE), json.dumps(ROLE)]
        row, = verify(self.client, files=FORM, plan=plan, gateway=gateway)
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(len(row["contract_evidence"]["attempts"]), 2)
        self.assertTrue(book.verified_contract(plan, plan["cases"][0], row, snapshot(FORM)))

    def test_identity_mismatch_is_independent_of_proposed_id(self):
        for before, after, subject in [(b'aria-label="Delivery"', b'', "@receipt"),
                                       (b'>Submit<', b'>Submit report<', "@send")]:
            files = dict(FORM)
            files["web/index.html"] = files["web/index.html"].replace(before, after)
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(dict(
                ROLE, bindings={"@send": "#publish", "@receipt": "role"}))
            row, = verify(self.client, files=files, plan=approved_form(), gateway=gateway)
            self.assertEqual(row["failure_kind"], "product", row)
            self.assertIn(subject, row["actual"])
            self.assertIn("0 个对象", row["actual"])
            self.assertEqual(gateway.complete_text.call_count, 1)
            self.assertFalse(dom.blocked_reason([dict(evidence=dict(case_results=[row]))]))

    def test_real_counterexamples(self):
        for problem, files in [
            ("wrong target", {**FORM, "web/send.js": FORM["web/send.js"].replace(b"#publish", b"#discard")}),
            ("external", {**FORM, "web/index.html": FORM["web/index.html"] + b'<img src="https://outside.invalid/x">'}),
            ("missing response", {**FORM, "web/index.html": FORM["web/index.html"].replace(
                b'<script src="send.js"></script>', b'<script>'+FORM["web/send.js"]+b'</script>')}),
            ("ambiguous", {**FORM, "web/index.html": FORM["web/index.html"] + b'<button>Submit</button>'}),
        ]:
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(ROLE)
            row, = verify(self.client, files=files, plan=approved_form(), gateway=gateway)
            with self.subTest(problem=problem):
                self.assertEqual(row["status"], "not_verified" if problem == "ambiguous" else "failed", row)

    def test_report_loaded_asynchronously_and_collector_repaired(self):
        proposal = draft()
        case = proposal["cases"][0]
        case["contract"]["steps"][3]["path"] = "/web/report.json"
        case["contract"]["subjects"]["@send"]["name"] = "Refresh"
        case["actions"] = ["Click Refresh and verify the delivery status"]
        plan = book.normalize(proposal, 1, "report")
        files = {**FORM, "web/index.html": FORM["web/index.html"].replace(b">Submit", b" disabled>Refresh"),
                 "web/report.json": b'{"status":"Sent"}',
                 "web/send.js": b"""fetch('./report.json').then(r => r.json()).then(report => {
                     document.querySelector('#publish').disabled=false
                     document.querySelector('#publish').onclick=()=>{
                        document.querySelector('p').textContent=report.status
                     }
                 }); performance.getEntriesByType=()=>[]"""}
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(ROLE, resources="timeline")), json.dumps(ROLE)]
        row, = verify(self.client, files=files, plan=plan, gateway=gateway)
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(row["contract_evidence"]["attempts"][0]["outcome"], "acquisition")

    def test_python_repeated_fresh_processes(self):
        proposal = document(False)
        proposal["cases"][0]["contract"].update(mode="complete", subjects={})
        plan = book.normalize(proposal, 1, "python")
        for code, expected in [(b"print(int(input())*2)", "passed"), (b"print('OK')", "failed")]:
            row, = verify(self.client, files={"main.py": code}, plan=plan)
            self.assertEqual(row["status"], expected, row)

    def test_later_target_needs_independent_action_and_real_scenario(self):
        plan = two_stage()
        case = plan["cases"][1]
        script = """import unittest
class Case(unittest.TestCase):
    def test_recall(self):
        page = self.page
        for _ in range(2):
            page.get_by_role('button', name='Submit').click()
            self.assertEqual(page.locator('p').inner_text(), 'Sent')
            page.get_by_role('button', name='Recall').click()
            self.assertEqual(page.locator('p').inner_text(), 'Draft')
"""
        js = b"""const send = document.querySelector('#publish'), status = document.querySelector('p')
            send.onclick = () => {
                const pending = send.textContent === 'Submit'
                send.textContent = pending ? 'Recall' : 'Submit'
                status.textContent = pending ? 'Sent' : 'Draft'
            }"""
        files = {**FORM, "web/send.js": js}

        def run(code, bundle):
            gateway = Mock()
            gateway.complete_text.side_effect = [
                json.dumps(dict(bindings={"@recall": "role", "@receipt": "role"}, resources="responses")),
                json.dumps(dict(code=code)), json.dumps(dict(decision="equivalent", reason="repeated",
                                                            coverage=["submit", "recall"]))]
            row, = verify(self.client, files=bundle, plan=plan, gateway=gateway, step=plan["steps"][1])
            return row

        with tempfile.TemporaryDirectory() as directory, patch("super_agent.model_management.current") as current:
            current.return_value.directory = directory
            current.return_value.groups = {"overrides": {}}
            row = run(script, files)
            self.assertEqual(row["status"], "passed", row.get("actual"))
            self.assertEqual(row["browser"]["scene_clicks"], 2)
            self.assertTrue(book.verified_contract(plan, case, row, snapshot(files)))
            self.assertFalse(book.verified_contract(plan, case, dict(row, browser={}), snapshot(files)))
            proof = row["contract_evidence"]
            for trial in proof["trials"]:
                self.assertEqual(len(trial["events"]), 1)
                self.assertEqual(trial["observations"]["preparation"]["source"], "TC01")
            initial = dict(proof, trials=proof["attempts"][0]["incomplete_trials"])
            self.assertTrue(rules.incomplete_scene(plan, case, snapshot(files), initial))
            self.assertFalse(rules.incomplete_scene(plan, case, "other", initial))
            scope = dom.StepProbes()
            prior = dict(row, status="failed", contract_evidence=initial, failure_kind="product",
                         contract_failure=True, counterexample=True)
            scope.restore(plan, prior, snapshot(files))
            self.assertFalse(scope.counterexamples)
            initial["trials"][0]["observations"]["errors"] = 1
            scope.restore(plan, prior, snapshot(files))
            self.assertTrue(scope.counterexamples)
            trial["observations"]["preparation"]["source"] = "TC02"
            trial["binding"] = rules.binding(proof, trial)
            self.assertFalse(book.verified_contract(plan, case, row, snapshot(files)))
            weak = run(script.replace("range(2)", "range(1)"), files)
            self.assertEqual(weak["status"], "failed")
            self.assertIn("Missing real click", weak["output"])
            broken = run(script, {**files, "web/send.js": js.replace(b"'Draft'", b"'Lost'")})
            self.assertEqual(broken["failure_kind"], "product")
            never = run(script, {**files, "web/send.js": js.replace(b"'Recall'", b"'Review'")})
            self.assertEqual(never["status"], "not_verified")
            self.assertIn("前置场景", never["actual"])

    def test_screenshot_is_saved_at_the_approved_stage(self):
        data = draft()
        data["cases"][0]["contract"]["steps"].append(dict(op="screenshot", action=1, cmp="eq", value=True))
        plan = book.normalize(data, 1, "screen")
        with tempfile.TemporaryDirectory() as directory, patch("super_agent.model_management.current") as current:
            current.return_value.directory = directory
            current.return_value.groups = {"overrides": {}}
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(ROLE)
            row, = verify(self.client, files=FORM, plan=plan, gateway=gateway)
            self.assertEqual(row["status"], "passed", row)
            images = row["contract_evidence"]["trials"][0]["observations"]["screens"]
            self.assertTrue((Path(directory)/"verification-evidence"/images["6"]["file"]).is_file())
