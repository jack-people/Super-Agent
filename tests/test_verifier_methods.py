"""The verifier owns the method. The host enforces the approved case and the actual outcome."""
import copy
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from super_agent.application import acceptance_contract as rules, execution_book as book, scene
from super_agent.runtime import contract_runner, probe_rewrite, scene_planner, dashboard_dom as dom
from super_agent.runtime.probe_repair import repair_probe
from super_agent.tools.cli.testing import snapshot
from tests.test_dashboard_dom import CODE, SUCCESS, FAILURE, verify
from tests.test_acceptance_contract import client_for, document
from tests.test_verifier_evidence import FORM, two_stage

SETUP = [dict(before=1, op="click", role="button", name="Submit"),
         dict(before=1, op="fill", role="textbox", name="Reference", input="sample"),
         dict(before=1, op="click", role="button", name="Confirm")]
SCRIPT = """import unittest
class Case(unittest.TestCase):
    def test_recall(self):
        page = self.page
        for i in range(2):
            page.get_by_role('button', name='Submit').click()
            page.get_by_role('textbox', name='Reference').fill('sample')
            page.get_by_role('button', name='Confirm').click()
            self.assertEqual(page.locator('p').inner_text(), 'Sent')
            page.get_by_role('button', name='Recall').click()
            self.assertEqual(page.locator('p').inner_text(), 'Draft')
"""


def workflow():
    plan = two_stage()
    case = plan["cases"][1]
    case["preconditions"] = ["Submit a draft, enter its reference and confirm submission"]
    plan["version"] = book.plan_digest(plan)
    return plan


def responses(*choices):
    gateway = Mock()
    gateway.complete_text.side_effect = [
        json.dumps(dict(bindings={"@recall": "role", "@receipt": "role"}, resources="responses")),
        *choices,
        json.dumps(dict(trials=[SETUP, SETUP])), json.dumps(dict(code=SCRIPT))]
    return gateway


def verify_workflow(client, gateway, plan, files, scope):
    with tempfile.TemporaryDirectory() as tmp, patch("super_agent.model_management.current") as current:
        current.return_value.directory = tmp
        current.return_value.groups = {"overrides": {}}
        row, = verify(client, files=files, plan=plan, step=plan["steps"][1], gateway=gateway, step_probes=scope)
    return row


class MethodTests(unittest.TestCase):
    def test_repair_cannot_submit_a_new_expectation(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        original = copy.deepcopy(plan)
        gateway = Mock()
        gateway.complete_text.side_effect = [
            json.dumps(dict(code=CODE)),
            json.dumps(dict(kind="test_script", reason="change plan", code=CODE, expected="0")),
            json.dumps(dict(kind="test_script", reason="measure outcome", code=CODE.replace("#count", "output")))]
        client = client_for(FAILURE, SUCCESS)
        row, = verify(client, plan=plan, gateway=gateway, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(client.run_command.call_count, 2)
        self.assertEqual(row["diagnostics"][0]["stop"], "invalid_patch")
        self.assertEqual(plan, original)
        self.assertNotIn("method_review", row)
        self.assertEqual(gateway.complete_text.call_count, 3)

    def test_full_replacement_and_literal_edits_require_only_one_model_call(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        case = plan["cases"][0]
        source = "def verify(page):\n    raise ValueError('missing')\n"
        revised = ("# " + "a" * 13000 + "\ndef verify(page):\n"
                   "    def assert_result(value):\n        if value != '1': raise ValueError(value)\n"
                   "    page.click('#up')\n    assert_result(page.inner_text('output'))\n")
        row = dict(status="failed", executor="independent_verifier", profile=case["profile"],
                   test_code=source, output="missing", case_id=case["id"], snapshot_sha256="sealed")
        for change in [dict(code=revised), dict(edits=[dict(before=source, after=revised)])]:
            gateway = Mock()
            gateway.complete_text.return_value = json.dumps(dict(kind="test_script", reason="new observation", **change))
            fixed = repair_probe(gateway, plan, dict(plan["criteria"][0], case=case), {}, row, "")
            self.assertEqual(fixed[0], revised)
            gateway.complete_text.assert_called_once()
            payload = json.loads(gateway.complete_text.call_args.args[1])
            self.assertEqual(payload["criterion"]["case"], case)
            self.assertEqual(payload["report"]["version"], plan["version"])

    def test_explicit_failure_reaches_actual_runner_and_requires_real_evidence(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        before = copy.deepcopy(plan)
        replacement = """import unittest
class Revised(unittest.TestCase):
    def test_increment(self):
        def observe():
            count = self.page.locator('#count')
            if not count.is_visible():
                self.fail('No visible result')
            return count.inner_text()
        self.page.locator('#up').tap()
        self.assertEqual(observe(), '1')
"""
        for rerun, expected in [(SUCCESS, "passed"), (FAILURE, "failed")]:
            with self.subTest(expected=expected):
                gateway = Mock()
                gateway.complete_text.side_effect = [
                    json.dumps(dict(code=CODE)),
                    json.dumps(dict(kind="test_script", reason="improve observation", code=replacement)),
                    json.dumps(dict(kind="uncertain", reason="missing evidence"))]
                client = client_for(FAILURE, rerun)
                row, = verify(client, plan=plan, gateway=gateway, step_probes=dom.StepProbes())
                self.assertEqual(row["status"], expected, row)
                self.assertEqual(client.run_command.call_count, 2)
                self.assertEqual(gateway.complete_text.call_count, 2 if expected == "passed" else 3)
                self.assertEqual(plan, before)

    def test_bad_proposal_can_be_corrected_without_reusing_a_verdict(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        before = copy.deepcopy(plan)
        gateway = Mock()
        def replace(selector):
            return json.dumps(dict(kind="test_script", reason="selector", code=CODE.replace("#count", selector)))
        gateway.complete_text.side_effect = [
            json.dumps(dict(code=CODE)), '{"kind":"test_script","code":"bad "quotes""}',
            json.dumps(dict(kind="test_script", reason="anchor", edits=[dict(before="#count", after="output")])),
            replace("output")]
        client = client_for(FAILURE, SUCCESS)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(client.run_command.call_count, 2)
        for index, message in [(2, "第 1 行"), (3, "匹配 2 处")]:
            payload = json.loads(gateway.complete_text.call_args_list[index].args[1])
            self.assertIn(message, payload["previous_diagnostic"])
            self.assertEqual(payload["code"], CODE)
        self.assertEqual(plan, before)

    def test_repeated_bad_json_stops_without_approving_or_running_a_replacement(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(code=CODE)), "{", "{"]
        client = client_for(FAILURE)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual((row["status"], row["repair_stop"]), ("failed", "invalid_patch"))
        self.assertEqual(len(row["diagnostics"]), 2)
        self.assertEqual(client.run_command.call_count, 1)

    def test_redesign_uses_original_case_instead_of_previous_implementation(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        before = copy.deepcopy(plan)
        original = CODE.replace("110)", "500)")
        replacement = """import unittest
class Revised(unittest.TestCase):
    def test_increment(self):
        page = self.page
        page.get_by_role('button', name='Add').click()
        self.assertEqual(page.locator('output').inner_text(), '1')
"""
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(code=original)),
            json.dumps(dict(kind="test_script", reason="wrong assumption", code=replacement))]
        client = client_for(FAILURE, SUCCESS)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(client.run_command.call_count, 2)
        self.assertEqual(gateway.complete_text.call_count, 2)
        payload = json.loads(gateway.complete_text.call_args.args[1])
        self.assertEqual(payload["criterion"]["case"], before["cases"][0])
        self.assertEqual(plan, before)

    def test_repair_can_take_more_than_three_distinct_revisions(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        gateway = Mock()
        responses = [json.dumps(dict(code=CODE))]
        for selector in ("#a", "#b", "#c", "output"):
            responses.extend([json.dumps(dict(kind="test_script", reason="wrong selector",
                                               code=CODE.replace("#count", selector)))])
        gateway.complete_text.side_effect = responses
        client = client_for(FAILURE, FAILURE, FAILURE, FAILURE, SUCCESS)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(len(row["diagnostics"]), 4)
        self.assertEqual(client.create_sandbox.call_count, 5)

    def test_script_success_cannot_override_missing_host_evidence(self):
        plan = workflow()
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(code=SCRIPT, program="function* () {}"))]
        client = client_for(SUCCESS, FAILURE)
        row = verify_workflow(client, gateway, plan, FORM, dom.StepProbes())
        self.assertEqual(client.run_command.call_count, 2)
        self.assertEqual(row["status"], "not_verified", row)
        self.assertEqual(row["test_code"], SCRIPT)
        self.assertTrue(row["contract_failure"])

    def test_no_fixed_action_count_size_or_wait_ceiling(self):
        plan = workflow()
        case = plan["cases"][1]
        for count in (85, 96, 1200):
            actions = [dict(before=1, op="visible", role="button", name="Submit") for _ in range(count)]
            actions.append(dict(before=1, op="wait", ms=16001))
            scene.validate(plan, case, 1, actions)
            receipt = dict(index=1, source="verifier", actions=actions, executed=len(actions))
            self.assertTrue(scene.verified(plan, case, receipt))
            self.assertFalse(scene.verified(plan, case, dict(receipt, executed=count)))

    def test_distinct_proposals_after_invalid_trial_counts_still_run(self):
        plan = workflow()
        before = copy.deepcopy(plan)
        case = plan["cases"][1]
        gateway = Mock()
        program = "function* (trial) { yield {op:'wait', ms:trial}; }"
        gateway.complete_text.side_effect = [json.dumps({"trials": [[a]]}) for a in SETUP] + [
            json.dumps({"program": program})]
        with patch.object(contract_runner, "_run", return_value=(dict(trials=[]), "", "")) as runner:
            result, kind, reason = contract_runner.run_contract(
                Mock(), Mock(), plan, case, snapshot(FORM), FORM, "web/index.html", lambda: False, gateway=gateway)
        self.assertEqual((kind, reason), ("", ""))
        self.assertEqual(len(result["attempts"]), len(SETUP) + 1)
        self.assertEqual(gateway.complete_text.call_count, len(SETUP) + 1)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(plan, before)

    def test_cycle_preserves_exact_reason_and_never_runs(self):
        plan = workflow()
        case = plan["cases"][1]
        gateway = Mock()
        gateway.complete_text.return_value = json.dumps({"trials": [SETUP]})
        with patch.object(contract_runner, "_run") as runner:
            _, kind, reason = contract_runner.run_contract(
                Mock(), Mock(), plan, case, snapshot(FORM), FORM, "web/index.html", lambda: False, gateway=gateway)
        runner.assert_not_called()
        self.assertEqual(kind, "uncertain")
        self.assertIn("one setup per required trial", reason)
        self.assertEqual(gateway.complete_text.call_count, 2)

    def test_manual_review_rechecks_with_fresh_script_and_locked_policy(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        gateway = Mock()
        client = client_for(FAILURE, SUCCESS)
        revised = CODE.replace("#count", "output")
        probes = {"case:TC01": CODE}
        gateway.complete_text.side_effect = [
            json.dumps(dict(kind="test_script", reason="new selector", code=revised))]
        row, = verify(client, gateway=gateway, plan=plan, probes=probes)
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(probes["case:TC01"], revised)
        self.assertEqual(client.create_sandbox.call_count, 2)
        self.assertEqual(row["diagnostics"][0]["plan_digest"], book.digest(plan))

    def test_later_repeat_can_recover_only_an_unreached_stage(self):
        case = workflow()["cases"][1]
        audit = dict(identity_gap=dict(index=1, matches=1), errors=0, external=0)
        proof = dict(trials=[dict(actual=[1, 2]), dict(actual=[1], observations=audit)])
        self.assertEqual(contract_runner._missing_stage(case, proof), 1)
        for change in [dict(errors=1), dict(external=1), dict(identity_gap=dict(index=1, matches=2))]:
            proof["trials"][-1]["observations"] = dict(audit, **change)
            self.assertIsNone(contract_runner._missing_stage(case, proof))

    def test_python_helpers_may_change_but_predicates_and_inputs_may_not(self):
        data = document(web=False)
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        case = plan["cases"][0]
        source = """import unittest
class Case(unittest.TestCase):
    def test_sample(self):
        minimum = 3
        for i in range(2):
            self.assertIn('ready', read())
            self.assertTrue(measure() >= minimum)
"""
        revised = "def collect():\n    return read().split()\n" + source.replace("read()", "collect()")
        row = dict(status="failed", executor="independent_verifier", profile=case["profile"],
                   test_code=source, output="unexpected collection", case_id=case["id"], snapshot_sha256="sealed")
        gateway = Mock()
        gateway.complete_text.side_effect = [
            json.dumps(dict(kind="test_script", reason="collection", code=revised))]
        fixed = repair_probe(gateway, plan, dict(plan["criteria"][0], case=case), {}, row, "")
        self.assertEqual(fixed[0], revised)
        for field in ("expected", "actions", "preconditions"):
            tampered = dict(case, **{field: "substituted"})
            self.assertFalse(probe_rewrite.eligible(plan, dict(case=tampered), row))
        for change in [dict(frozen=True), dict(counterexample=True), dict(failure_kind="product"),
                       dict(contract_failure=True), dict(executor="worker")]:
            self.assertFalse(probe_rewrite.eligible(plan, dict(case=case), dict(row, **change)))
        plan["criteria"][0]["expected"] = "changed"
        self.assertFalse(probe_rewrite.eligible(plan, dict(case=case), row))
        gateway.complete_text.assert_called_once()

    def test_rejected_rewrite_can_be_corrected_and_rerun(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        gateway = Mock()
        def change(selector):
            return json.dumps(dict(kind="test_script", reason="locator", code=CODE.replace("#count", selector)))
        gateway.complete_text.side_effect = [json.dumps(dict(code=CODE)), change("#other"), change("output")]
        client = client_for(FAILURE, FAILURE, SUCCESS)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(client.run_command.call_count, 3)
        self.assertIn("output", row["test_code"])
        self.assertEqual([d["result"] for d in row["diagnostics"]], ["failed", "passed"])

    def test_verifier_can_replace_test_setup_and_collection(self):
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        original = copy.deepcopy(plan)
        candidate = CODE.replace("page.set_viewport_size", "page.wait_for_selector('#count')\n        page.set_viewport_size")
        candidate = candidate.replace("page.locator('#count').inner_text()", "page.get_by_role('status').inner_text()")
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(code=CODE)),
            json.dumps(dict(kind="test_script", reason="fixture and observation", code=candidate))]
        client = client_for(FAILURE, SUCCESS)
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row)
        self.assertEqual(client.run_command.call_count, 2)
        self.assertEqual(gateway.complete_text.call_count, 2)
        self.assertEqual(row["test_code"], candidate)
        self.assertEqual(plan, original)

    def test_setup_is_data_and_must_precede_the_original_target(self):
        plan = workflow()
        case = plan["cases"][1]
        plan["steps"][1]["artifacts"].append("tests/setup.js")
        call = dict(before=1, op="fixture", file="tests/setup.js", object="forms", method="seed", args=[{"n": 3}])
        scene.validate(plan, case, 1, [*SETUP, call])
        for action in (dict(call, method="constructor"), dict(call, file="../setup.js"),
                       dict(call, object="document"), dict(call, args=[{"__proto__": {}}]),
                       dict(call, op="evaluate"), dict(call, before=3), dict(call, value=1),
                       dict(SETUP[0], name="Recall"), dict(before=1, op="wait", ms=-1)):
            with self.assertRaises(ValueError):
                scene.validate(plan, case, 1, [action])
        case["contract"]["mode"] = "complete"
        with self.assertRaises(ValueError):
            scene.validate(plan, case, 1, SETUP)

    def test_builder_gets_no_files_and_never_supplies_a_verdict(self):
        client = client_for(dict(exit_code=0, stdout='{"trials":[[]]}'))
        cfg = Mock()
        scene_planner._build(cfg, client, "print('test')", lambda: False)
        self.assertEqual(client.create_sandbox.call_args.kwargs["network_policy"], "deny_all")
        client.upload_files.assert_not_called()
        client.delete_sandbox.assert_called_once()
        client = client_for(dict(exit_code=0, stdout="{}"))
        client.delete_sandbox.side_effect = RuntimeError()
        with self.assertRaises(scene_planner.CleanupFailure):
            scene_planner._build(cfg, client, "print('{}')", lambda: False)

    def test_incomplete_or_reordered_actions_are_rejected(self):
        plan = workflow()
        case = plan["cases"][1]
        for proposed in [dict(trials=[SETUP]), dict(trials=[SETUP]*2, expected="Draft"),
                         dict(trials=[[dict(SETUP[0], before=2), SETUP[1]]]*2)]:
            gateway = Mock()
            gateway.complete_text.side_effect = [json.dumps(proposed)]
            with self.assertRaises(ValueError):
                scene_planner.propose(Mock(), Mock(), gateway, plan, case, FORM, "web/index.html",
                                      1, [], set(), lambda: False)


@unittest.skipUnless(os.environ.get("SA_TEST_DASHBOARD_DOM") == "1", "needs isolated browser")
class BrowserTests(unittest.TestCase):
    def test_multiple_methods_plain_assert_and_helper(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                      api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(client.close)
        data = document()
        data["cases"][0].pop("contract")
        plan = book.normalize(data, 1, "request")
        code = """import unittest
class Actions(unittest.TestCase):
    def test_1(self):
        assert self.page.inner_text('#count') == '0'
    def test_2(self):
        self.page.click('#up')
        self.assert_result(self.page.inner_text('#count'))
    def assert_result(self, number):
        if number != '1':
            raise ValueError(number)
"""
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(code=code))]
        row, = verify(client, gateway=gateway, plan=plan, step_probes=dom.StepProbes())
        self.assertEqual(row["status"], "passed", row.get("actual"))
        self.assertEqual(row["test_count"], 2)

    def test_free_driver_and_function_entry_use_trusted_inputs_without_locator_hooks(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                      api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(client.close)
        files = {**FORM, "web/send.js": b"""
          const button=document.querySelector('#publish'), status=document.querySelector('p');
          button.onclick=()=>{
            const submit = button.textContent==='Submit';
            button.textContent=submit?'Recall':'Submit';
            status.textContent=submit?'Sent':'Draft'
          };
        """}
        driver = """function* (trial) {
          const state=(yield {op:'snapshot'}).value;
          const box=state.elements.find(e=>e.id==='publish').box;
          for(const type of ['mousePressed','mouseReleased'])
            yield {op:'input',method:'dispatchMouseEvent',
                   params:{type,button:'left',x:box.x+8,y:box.y+8,clickCount:1}};
        }"""
        code = """def verify(page):
    for _ in range(2):
        page.click('#publish')
        if page.inner_text('p') != 'Sent':
            raise ValueError('submission missing')
        box = page.locator('#publish').bounding_box()
        page.mouse.click(box['x'] + 8, box['y'] + 8)
        if page.inner_text('p') != 'Draft':
            raise ValueError('recall missing')
"""
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(driver=driver, code=code))]
        plan, scope = two_stage(), dom.StepProbes()
        before = copy.deepcopy(plan)
        row = verify_workflow(client, gateway, plan, files, scope)
        self.assertEqual(row["status"], "passed", row.get("actual"))
        self.assertEqual(row["browser"]["scene_clicks"], 2)
        self.assertEqual(row["test_code"], code)
        self.assertNotIn("method_review", row)
        gateway.complete_text.assert_called_once()
        self.assertEqual(plan, before)
        for trial in row["contract_evidence"]["trials"]:
            prep = trial["observations"]["preparation"]
            self.assertEqual(prep["driver"], driver)
            self.assertEqual(prep["executed"], 3)

    def test_live_program_isolated_from_target_and_replayed_for_each_repeat(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                      api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(client.close)
        files = {**FORM, "web/send.js": b"""
          const button=document.querySelector('#publish'), status=document.querySelector('p');
          button.onclick=()=>{
            if(button.textContent==='Submit') {
                setTimeout(()=>{button.textContent='Recall';status.textContent='Sent'},50)
            } else {button.textContent='Submit';status.textContent='Draft'}
          };
        """}
        plan = two_stage()
        original = copy.deepcopy(plan)
        program = """function* (trial) {
          if(document.querySelector('#publish')) throw Error('not isolated');
          for(let i=0;i<95+trial;i++) yield {op:'wait',ms:1};
          const start=yield {op:'click',role:'button',name:'Submit'};
          for(;;) {
            const reading=yield {op:'read',role:'status',name:'Delivery',field:'text'};
            if (reading.value==='Sent' && reading.time>=start.time) break;
            yield {op:'wait',ms:10};
          }
          yield 'next';
          yield {op:'visible',role:'button',name:'Recall'};
        }"""
        script = "\n".join(line for line in SCRIPT.splitlines() if "Confirm" not in line and "Reference" not in line)
        script = script.replace("            self.assertEqual(page.locator('p').inner_text(), 'Sent')",
                                "            page.get_by_role('button', name='Recall').wait_for()\n"
                                "            self.assertEqual(page.locator('p').inner_text(), 'Sent')")
        gateway = Mock()
        gateway.complete_text.side_effect = [json.dumps(dict(program=program, code=script))]
        scope = dom.StepProbes()
        row = verify_workflow(client, gateway, plan, files, scope)
        self.assertEqual(row["status"], "passed", row.get("actual"))
        gateway.complete_text.assert_called_once()
        self.assertEqual(row["test_code"], script)
        proof = row["contract_evidence"]
        self.assertEqual(len(proof["attempts"]), 1)
        for trial in proof["trials"]:
            prep = trial["observations"]["preparation"]
            self.assertEqual(prep["program"], program)
            self.assertGreater(prep["executed"], 96)
            self.assertEqual(len(trial["events"]), 1)
        self.assertEqual(row["browser"]["scene_clicks"], 2)
        self.assertEqual(plan, original)
        again = verify_workflow(client, gateway, plan, files, scope)
        self.assertEqual(again["status"], "passed", again.get("actual"))
        self.assertNotEqual(again["contract_evidence"]["trials"][0]["run"], proof["trials"][0]["run"])
        for altered in ["function*(){yield {op:'click',role:'button',name:'Recall'}}",
                        "function*(){yield {op:'replace',value:'Draft'}}"]:
            gateway.complete_text.side_effect = [json.dumps(dict(program=altered)),
                                                 json.dumps(dict(unsupported=True))]
            bad = verify_workflow(client, gateway, plan, files, dom.StepProbes())
            self.assertEqual(bad["status"], "not_verified")
            self.assertIn("program at step", bad["actual"])
        gateway.complete_text.side_effect = [json.dumps(dict(program=program, code=script))]
        broken = {**files, "web/send.js": files["web/send.js"].replace(b"'Draft'", b"'Wrong'")}
        # Ask for both channels from scratch. An existing session already has its own test.
        bad = verify_workflow(client, gateway, plan, broken, dom.StepProbes())
        self.assertEqual((bad["status"], bad["failure_kind"]), ("failed", "product"))

    def test_multistage_form_retries_and_rejects_wrong_result(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                      api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(client.close)
        files = {**FORM, "web/send.js": b"""
          const button=document.querySelector('#publish'), status=document.querySelector('p');
          const ref=document.createElement('input');ref.setAttribute('aria-label','Reference');
          button.onclick=()=>{
            if(button.textContent==='Submit'){button.textContent='Confirm';button.after(ref)}
            else if(button.textContent==='Confirm' && ref.value==='sample'){
                ref.remove();ref.value='';button.textContent='Recall'; status.textContent='Sent'}
            else if(button.textContent==='Recall'){button.textContent='Submit';status.textContent='Draft'}
          };
        """}
        plan = workflow()
        original = copy.deepcopy(plan)
        scope = dom.StepProbes()
        gateway = responses(json.dumps(dict(trials=[], predicate=True)), json.dumps(dict(trials=[SETUP[:1]]*2)))
        row = verify_workflow(client, gateway, plan, files, scope)
        self.assertEqual(row["status"], "passed", row.get("actual"))
        attempts = [json.loads(call.args[1]) for call in gateway.complete_text.call_args_list
                    if "target_index" in call.args[0]]
        self.assertTrue(attempts[-1]["diagnostics"][-1]["reason"])
        self.assertFalse(any("preparation" in a for a in attempts))
        self.assertEqual(row["browser"]["scene_clicks"], 2)
        case = plan["cases"][1]
        self.assertTrue(book.verified_contract(plan, case, row, snapshot(files)))
        proof = copy.deepcopy(row["contract_evidence"])
        self.assertIn("invalid_setup", [a["outcome"] for a in proof["attempts"]])
        for trial in proof["trials"]:
            self.assertEqual(trial["observations"]["preparation"]["executed"], 3)
            self.assertEqual(len(trial["events"]), 1)
        trial["observations"]["preparation"]["executed"] = 0
        trial["binding"] = rules.binding(proof, trial)
        self.assertFalse(rules.valid_evidence(plan["version"], case, snapshot(files), proof, plan=plan))
        again = verify_workflow(client, Mock(complete_text=Mock(side_effect=AssertionError())), plan, files, scope)
        self.assertEqual(again["status"], "passed")
        self.assertNotEqual(again["contract_evidence"]["trials"][0]["run"], proof["trials"][0]["run"])
        broken = {**files, "web/send.js": files["web/send.js"].replace(b"'Draft'", b"'Wrong'")}
        failed = verify_workflow(client, responses(), plan, broken, scope)
        self.assertEqual((failed["status"], failed["failure_kind"]), ("failed", "product"))
        self.assertEqual(plan, original)
