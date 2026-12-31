"""V2 browser cases. Opt in to real isolated Chromium with SA_TEST_DASHBOARD_DOM=1."""
import hashlib
import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from super_agent.application import requirements
from super_agent.config import Config
from super_agent.runtime import dashboard_dom as dom
from super_agent.runtime.delivery_review import replay_legacy_review as review_delivery
from super_agent.runtime.step_verifier import replay_legacy_cases as verify_step_cases
from super_agent.runtime.worker_checks import basic_checks
from super_agent.tools.cli.testing import snapshot

PAGE = b"""<!DOCTYPE html><meta charset="utf-8"><link rel="stylesheet" href="./ui.css">
<button id="up">Add</button><output id="count">0</output><script type="module" src="app.js"></script>"""
FILES = {"web/index.html": PAGE, "web/ui.css": b"button{width:110px;height:44px}",
         "web/app.js": b"""import { next } from './logic.js';
document.querySelector('#up').onclick = () => document.querySelector('#count').textContent = next();""",
         "web/logic.js": b"export function next(){return 1;}"}
CODE = """import unittest
class UI(unittest.TestCase):
    def test_counter(self):
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        self.assertEqual(page.locator('#count').inner_text(), '0')
        self.assertEqual(page.locator('#up').bounding_box()['width'], 110)
        page.locator('#up').tap()
        self.assertEqual(page.locator('#count').inner_text(), '1')
"""
GRANTS = ["workspace.read", "checks.run"]

TIMER_PAGE = b"""<output>idle</output><script>
document.addEventListener('keydown', () => {
    const field = document.querySelector('output');
    field.textContent = 'pending';
    setTimeout(() => { field.textContent = 'ready'; }, 200);
});
</script>"""
TIMER_CASE = """import unittest
class UI(unittest.TestCase):
    def test_debounce(self):
        clock = self.use_virtual_time()
        page = self.page
        field = page.locator('output')
        page.keyboard.press('Enter')
        clock.run_for(199)
        self.assertEqual(field.inner_text(), 'pending')
        clock.run_for(1)
        self.assertEqual(field.inner_text(), 'ready')
        clock.resume()
        page.keyboard.press('Enter')
        self.assertEqual(field.inner_text(), 'pending')
        page.wait_for_function("document.querySelector('output').textContent === 'ready'")
        self.assertEqual(field.inner_text(), 'ready')
"""


def book():
    return dict(schema_version=2, version="v", goal="use the counter", scope="local", delivery="web",
                requirements=[dict(id="REQ01", text="counter")], allow_checks=True,
                criteria=[dict(id="AC01", requirement="REQ01", method="test",
                               verify="tap", expected="the count increments")],
                cases=[dict(id="TC01", actions=["tap Add"], profile="dashboard_dom", criterion="AC01")],
                steps=[dict(id="S01", case_ids=["TC01"], artifacts=["web/index.html"])])


def verify(client, *, files=FILES, gateway=None, probes=None, cfg=None, plan=None, step=None,
           permissions=GRANTS, cancelled=lambda: False, step_probes=None):
    plan = plan or book()
    def response(prompt, body, **kwargs):
        if "proposed" in json.loads(body):
            raise AssertionError("Unexpected method audit")
        return json.dumps({"code": CODE})
    return verify_step_cases(
        cfg or Config(opensandbox_image=dom.BROWSER_IMAGE, verifier_permissions=GRANTS),
        client, gateway or Mock(complete_text=Mock(side_effect=response)),
        files=files, baseline={}, plan=plan, step=step or plan["steps"][0],
        permissions=permissions, cancelled=cancelled, probes=probes, step_probes=step_probes)


SUCCESS = dict(exit_code=0, stdout="", stderr=(
    "=== Super-Agent outer unittest report ===\n"
    "test_counter (UI.test_counter) ... ok\nRan 1 test in 0.2s\nOK\nDOM_OK 390x844 events=3\n"))
FAILURE = dict(exit_code=1, stdout="", stderr=(
    "=== Super-Agent outer unittest report ===\n"
    "test_counter (UI.test_counter) ... FAIL\nAssertionError: 0 != 1\nRan 1 test in 0.1s\nFAILED\n"))


def missing_id(code, name):
    proof = dict(kind="missing", name=name, visible=["up", "count"],
                 source=hashlib.sha256(code.encode()).hexdigest())
    return dict(exit_code=1, stdout="", stderr=(
        "=== Super-Agent outer unittest report ===\n"
        f'TimeoutError: waiting for locator("#{name}")\nRan 1 test in 5.0s\nFAILED\n'
        "SA_TARGET " + json.dumps(proof) + "\n"))


class BrowserAdapterTests(TestCase):
    def test_keyboard_actions_require_trusted_input(self):
        for action in ("依次按上、下方向键", "快速按上方向键", "依次按 T、R", "长按 Enter", "按住空格", "按 F12"):
            self.assertTrue(dom.interaction({"actions": [action]}), action)
        for action in ("文字按比例缩放", "按 ID 排序", "显示按键提示", "检查列表顺序"):
            self.assertFalse(dom.interaction({"actions": [action]}), action)

    def setUp(self):
        self.client = Mock()
        self.client.create_sandbox.side_effect = [f"sandbox-{i}" for i in range(10)]
        self.client.run_command.return_value = SUCCESS
        self.gateway = Mock(model_name="unit-test")
        self.gateway.complete_text.return_value = json.dumps({"code": CODE})
        self.cfg = Config(opensandbox_image=dom.BROWSER_IMAGE, verifier_permissions=GRANTS)

    def test_planner_only_advertises_dom_on_browser_image(self):
        for image, expected in [(dom.BROWSER_IMAGE, True), ("super-agent-web-checks:1", False)]:
            planner = Mock(complete_text=Mock(return_value="{}"))
            requirements.analyze(Config(opensandbox_image=image), {}, planner=planner, allow_project_context=False)
            payload = json.loads(planner.complete_text.call_args.args[1])
            self.assertEqual("dashboard_dom" in payload["capabilities"], expected)

    def test_product_failure_keeps_assertions_and_stops_identical_resubmission(self):
        self.client.run_command.return_value = FAILURE
        self.gateway.complete_text.side_effect = [json.dumps({"code": CODE}), json.dumps({"kind": "product"})]
        probes = dom.StepProbes()
        attempts = []
        for _ in range(2):
            row, = verify(self.client, gateway=self.gateway, step_probes=probes)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["test_code"], CODE)
            attempts.append(dict(finalized=dict(ok=False), evidence=dict(
                step_id="S01", case_results=[row], snapshot_sha256=row["snapshot_sha256"])))
        self.assertEqual(self.gateway.complete_text.call_count, 2)
        self.assertEqual(self.client.create_sandbox.call_count, 2)
        self.assertEqual(dom.blocked_reason(attempts[:1]), "")
        self.assertIn("TC01", dom.blocked_reason(attempts))
        attempts[-1]["evidence"]["snapshot_sha256"] = "changed"
        self.assertEqual(dom.blocked_reason(attempts), "")
        attempts[-1]["evidence"]["case_results"][0]["cleanup_failed"] = True
        self.assertTrue(dom.blocked_reason(attempts))

    def test_offline_case_scoped_to_entry_artifacts_and_filtered_files(self):
        files = {**FILES, "index.html": b"<p>unrelated</p>", "config.local.json": b"{}",
                 ".env": b"example", "secrets/server.py": b"", "../other.html": b"", ".git/fake.js": b""}
        result, = verify(self.client, files=files, gateway=self.gateway)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["evidence_ref"], "case:TC01:1")
        self.assertEqual(result["entry"], "web/index.html")
        self.assertEqual(result["snapshot_sha256"], snapshot(files))
        self.assertEqual(result["browser"], dict(engine="chromium", width=390, height=844, events=3))
        self.client.create_sandbox.assert_called_once_with(image=dom.BROWSER_IMAGE,
                    timeout_seconds=self.cfg.opensandbox_timeout_seconds, network_policy="deny_all", env={})
        self.client.delete_sandbox.assert_called_once_with("sandbox-0")
        _, payload = self.gateway.complete_text.call_args.args
        self.assertEqual(json.loads(payload)["entry"], "web/index.html")
        self.assertIn("Playwright", self.gateway.complete_text.call_args.args[0])
        self.assertEqual(set(json.loads(payload)["files"]), set(FILES))
        bundle = self.client.upload_files.call_args.args[1]
        self.assertEqual(set(bundle), {*FILES, "index.html", "_sa_independent_case.py"})
        self.assertNotIn("_sa_independent_case.py", files)
        self.assertEqual(self.client.run_command.call_args.args[1][-2:], ["web/index.html", "interaction"])

    def test_denial_unsupported_missing_entry_collision_and_cancellation_do_not_spend_tokens(self):
        for args, status in [
                (dict(permissions=["checks.run"]), "denied"), (dict(permissions=["workspace.read"]), "denied"),
                (dict(plan=dict(book(), allow_checks=False)), "denied"),
                (dict(cfg=Config(opensandbox_image="super-agent-web-checks:1", verifier_permissions=GRANTS)),
                 "unsupported"),
                (dict(files={"index.html": PAGE}), "failed"),
                (dict(files={**FILES, "_sa_independent_case.py": b""}), "error"),
                (dict(cancelled=lambda: True), "not_verified")]:
            with self.subTest(status=status):
                row, = verify(self.client, gateway=self.gateway, **args)
                self.assertEqual(row["status"], status)
        self.gateway.complete_text.assert_not_called()
        self.client.create_sandbox.assert_not_called()

    def test_cancel_after_upload_always_cleans_up_and_never_runs(self):
        row, = verify(self.client, cancelled=lambda: bool(self.client.upload_files.call_count))
        self.assertEqual(row["status"], "not_verified")
        self.client.run_command.assert_not_called()
        self.client.delete_sandbox.assert_called_once_with("sandbox-0")

    def test_scene_clicks_survive_log_chunk_boundaries_only_for_one_adjacent_receipt(self):
        def clicks(prefix, suffix=""):
            report = SUCCESS["stderr"].replace("DOM_OK", prefix + "DOM_OK") + suffix
            self.client.run_command.return_value = dict(SUCCESS, stderr=report)
            row, = verify(self.client)
            return row["browser"].get("scene_clicks")

        marker = "SCENE_OK clicks=2"
        for gap in ("\n", "\r\n", "\n\n", "\r\n\r\n", "\n\n\n"):
            self.assertEqual(clicks(marker + gap), 2)
        self.assertEqual(clicks("SCENE_OK clicks=1\n\n"), 1)
        for extra in ("unexpected output", "SCENE_OK clicks=3"):
            self.assertIsNone(clicks(marker + "\n" + extra + "\n"))
        self.assertIsNone(clicks(marker + "\n", "DOM_OK 320x640 events=1\n"))
        self.client.run_command.return_value = dict(SUCCESS, stderr=marker + "\n" + SUCCESS["stderr"])
        row, = verify(self.client)
        self.assertNotIn("scene_clicks", row["browser"])

    def test_no_browser_evidence_or_no_executed_case_cannot_pass(self):
        for response, expected in [
            (dict(SUCCESS, stderr="Ran 1 test in 0.2s\nOK"), "not_verified"),
            (dict(SUCCESS, stderr=SUCCESS["stderr"].replace("events=3", "events=0")), "not_verified"),
            (dict(SUCCESS, stderr=SUCCESS["stderr"].replace("1 test", "0 tests")), "zero_tests"),
            (dict(SUCCESS, stderr=SUCCESS["stderr"].replace("OK", "OK (skipped=1)")), "all_skipped"),
            (dict(SUCCESS, exit_code=124), "timeout"),
            (dict(SUCCESS, exit_code=127), "dependency_missing"),
            (FAILURE, "failed"),
        ]:
            with self.subTest(expected=expected):
                self.client.run_command.return_value = response
                row, = verify(self.client)
                self.assertEqual(row["status"], expected)
        self.assertEqual(self.client.delete_sandbox.call_count, 7)

    def test_empty_probe_is_rejected_and_static_script_needs_real_execution(self):
        self.gateway.complete_text.return_value = json.dumps({"code": ""})
        row, = verify(self.client, gateway=self.gateway)
        self.assertEqual(row["status"], "unsupported")
        self.assertEqual(self.gateway.complete_text.call_count, 2)
        self.client.create_sandbox.assert_not_called()
        self.client.run_command.return_value = dict(SUCCESS, stderr=SUCCESS["stderr"].replace("events=3", "events=0"))
        row, = verify(self.client, probes={"case:TC01": "assert True"})
        self.assertEqual(row["status"], "not_verified")

    def test_browser_cases_with_shared_profile_keep_distinct_scripts_on_final_snapshot(self):
        plan = book()
        plan["cases"].append(dict(plan["cases"][0], id="TC02"))
        plan["steps"][0]["case_ids"].append("TC02")
        scripts = {"case:TC01": CODE, "case:TC02": CODE.replace("test_counter", "test_again")}
        rows = verify(self.client, plan=plan, gateway=self.gateway, probes=scripts,
                      step=dict(id="FINAL", case_ids=["TC01", "TC02"], artifacts=list(FILES)))
        self.assertEqual([r["entry"] for r in rows], ["web/index.html"] * 2)
        self.assertEqual([r["test_code"] for r in rows], list(scripts.values()))
        self.assertEqual([r["status"] for r in rows], ["passed", "passed"])
        self.gateway.complete_text.assert_not_called()
        self.assertEqual(self.client.delete_sandbox.call_count, 2)

    def test_bounded_selector_repair_then_fresh_final_replay(self):
        probes = dom.StepProbes()
        self.gateway.complete_text.side_effect = [
            json.dumps({"code": CODE.replace("#up", "#old", 1)}),
            json.dumps(dict(kind="test_script", reason="selector", edits=[dict(before="#old", after="#up")])),
            json.dumps(dict(items=[dict(id="AC01", status="passed", failure_kind="none",
                                        evidence=["case:TC01:1"], fix="", actual="1")]))]
        self.client.run_command.side_effect = [missing_id(CODE.replace("#up", "#old", 1), "old"),
                                               SUCCESS, SUCCESS]
        row, = verify(self.client, gateway=self.gateway, step_probes=probes)
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["correction"], "selector")
        self.assertEqual(row["test_code"], CODE)
        with patch("super_agent.model_management.gateway", return_value=self.gateway):
            report = review_delivery(self.cfg, {"text": "counter"}, dict(changed_files=list(FILES), diff_preview=""),
                                     [], "", files=FILES, baseline={}, permissions=GRANTS, client=self.client,
                                     cancelled=lambda: False, plan=book(), step_probes=probes)
        self.assertTrue(report["approved"], report["reason"])
        self.assertEqual(self.gateway.complete_text.call_count, 3)
        self.assertEqual(self.client.run_command.call_count, 3)
        self.assertEqual(self.client.delete_sandbox.call_count, 3)

    def test_step_transient_error_retries_once_but_cleanup_failure_blocks(self):
        probes = dom.StepProbes()
        self.client.run_command.side_effect = [TimeoutError(), SUCCESS, SUCCESS]
        self.client.delete_sandbox.side_effect = [None, None, RuntimeError()]
        first, = verify(self.client, gateway=self.gateway, step_probes=probes)
        self.assertEqual(first["status"], "passed")
        self.assertTrue(first["sandbox_retry"])
        second, = verify(self.client, gateway=self.gateway, step_probes=probes)
        self.assertEqual(second["status"], "error")
        self.assertTrue(second["cleanup_failed"])
        self.assertEqual(self.gateway.complete_text.call_count, 1)
        self.assertEqual(self.client.create_sandbox.call_count, 3)


@skipUnless(os.environ.get("SA_TEST_DASHBOARD_DOM") == "1", "needs offline browser image and OpenSandbox")
class ChromiumIntegrationTests(TestCase):
    def setUp(self):
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        self.client = OpenSandboxSdkClient(domain=os.environ["SA_TEST_DOM_DOMAIN"],
                                           api_key=os.environ.get("SA_TEST_DOM_KEY", ""))
        self.addCleanup(self.client.close)

    def test_console_preview_loads_snapshot_modules_and_blocks_external_or_missing_assets(self):
        from super_agent.runtime.preview_check import run_preview
        from super_agent.runtime.verifier_tools import Tools

        cfg = Config(opensandbox_image=dom.BROWSER_IMAGE)
        game = {"web/index.html": b'<script defer src="../play.js"></script><canvas></canvas><p>Press Space</p>',
                "play.js": b"""const ctx = document.querySelector('canvas').getContext('2d');
                document.onkeydown = e => { if (e.code === 'Space') ctx.fillRect(1,1,50,50); };"""}
        for files, expected in (
            (game, "passed"), (FILES, "passed"),
            ({"web/index.html": game["web/index.html"]}, "unverified"),
            (dict(game, **{"play.js": b"void 0"}), "unverified"),
            ({"web/index.html": b'<p>x</p><script src="https://outside.invalid/x.js"></script>'}, "unverified"),
            ({"web/index.html": b'<p>x</p><script>fetch("/api/status")</script>'}, "unverified"),
        ):
            tools = Tools(cfg, self.client, files, {}, True, lambda: False, snapshot(files), "probe")
            result = run_preview(tools, "web/index.html")
            self.assertEqual(result["status"], expected, result)

    def test_builtin_listeners_receive_real_events_and_can_be_removed(self):
        code = CODE.replace("        page.set_viewport_size", """        requests, responses = [], []
        page.on("request", requests.append)
        page.context.once("response", responses.append)
        page.reload()
        self.assertIn("script", [r.resource_type for r in requests])
        self.assertEqual(len(responses), 1)
        page.remove_listener("request", requests.append)
        old = len(requests)
        page.reload()
        self.assertEqual(len(requests), old)
        self.assertEqual(len(responses), 1)
        page.set_viewport_size""")
        row, = verify(self.client, probes={"case:TC01": code})
        self.assertEqual(row["status"], "passed", row)

    def test_clock_controls_setup_and_real_time_still_runs(self):
        plan = book()
        plan["cases"][0]["actions"] = ["press Enter"]
        plan["criteria"][0].update(verify="press Enter", expected="ready after 200 ms")
        row, = verify(self.client, plan=plan, files={"web/index.html": TIMER_PAGE},
                      probes={"case:TC01":TIMER_CASE})
        self.assertEqual(row["status"], "passed", row["output"])
        self.assertGreaterEqual(row["browser"]["events"], 2)

    def test_virtual_clock_keeps_live_resource_entries_per_document(self):
        probe = """import unittest
class Resources(unittest.TestCase):
    def test_timeline(self):
        page = self.page
        clock = self.use_virtual_time()
        origin = 'https://project.invalid/web/'
        for turn in range(2):
            if turn:
                page.reload()
            page.locator('#up').tap()
            self.assertEqual(page.locator('#count').inner_text(), '1')
            start = page.evaluate('performance.now()')
            clock.run_for(150)
            self.assertEqual(page.evaluate('performance.now()') - start, 150)
            urls = page.evaluate("performance.getEntriesByType('resource').map(e => e.name)")
            for path in ('ui.css', 'app.js', 'logic.js'):
                url = origin + path
                self.assertIn(url, urls)
                self.assertTrue(page.evaluate('url => performance.getEntriesByName(url, "resource")'
                                              '.some(e => e instanceof PerformanceResourceTiming)', url))
                self.assertTrue(page.evaluate('url => performance.getEntriesByName(url).length > 0', url))
            self.assertNotIn(origin + 'unused.js', urls)
            self.assertNotIn(origin + 'late.json', urls)
            self.assertEqual(page.evaluate("performance.getEntries().filter(e => e.entryType === 'resource')"
                                           ".map(e => e.name)"), urls)
            page.evaluate("performance.clearResourceTimings()")
            self.assertEqual(page.evaluate("performance.getEntriesByType('resource')"), [])
            # Headers alone can arrive before the browser publishes the entry.
            self.assertEqual(page.evaluate("fetch('late.json').then(r => r.json())"), {})
            page.wait_for_function("url => performance.getEntriesByName(url, 'resource').length > 0",
                                   arg=origin + 'late.json')
            self.assertEqual(page.evaluate("performance.getEntriesByType('resource').map(e => e.name)"),
                             [origin + 'late.json'])
"""
        files = {**FILES, "web/unused.js": b"", "web/late.json": b"{}"}
        row, = verify(self.client, files=files, probes={"case:TC01": probe})
        self.assertEqual(row["status"], "passed", row["output"])

    def test_recover_a_read_only_role_without_selecting_by_result(self):
        from tests.test_acceptance_contract import ROLE_CODE
        html = """<button id="apply">Apply</button><output id="amount">1</output>
<div role="status" id="notice">Ready</div>
<script>document.querySelector('#apply').onclick=()=>{
document.querySelector('#notice').textContent='Saved'}</script>"""
        for page, expected in [(html, True), (html.replace("Saved", "Wrong"), False),
                               (html + '<div role="status" id="other">Saved</div>', False)]:
            with self.subTest(expected=expected):
                plan, scope = book(), dom.StepProbes()
                scope.scripts_for(plan)["case:TC01"] = ROLE_CODE
                row, = verify(self.client, files={"web/index.html": page.encode()}, plan=plan,
                              gateway=Mock(complete_text=Mock(side_effect=AssertionError)),
                              step_probes=scope)
                self.assertEqual(row["status"], "passed" if expected else "failed", row)
                if expected:
                    self.assertEqual(row["previous_status"], "failed")
                    self.assertIn("observed_role", row["test_code"])
                elif "Wrong" in page:
                    self.assertIn("AssertionError", row["output"])
                else:
                    self.assertEqual(row["repair_stop"], "ambiguous_target")

    def test_role_read_before_input_needs_same_page_confirmation(self):
        html = b"""<output id="amount">1</output><p role="status" id="notice">Idle</p>
<script>const notice=document.getElementById('notice');
window.prepare=()=>notice.textContent='Editing';
document.onkeydown=()=>notice.textContent='Saved';</script>"""
        source = """import unittest
class Form(unittest.TestCase):
    def test_submit(self):
        page = self.page
        notice = page.get_by_role('status')
        page.evaluate('prepare()')
        self.assertEqual(notice.inner_text(), 'Editing')
        page.keyboard.press('Enter')
        self.assertEqual(notice.inner_text(), 'Saved')
"""
        action = "page.keyboard.press('Enter')"
        for variant, code in [
                ("real", source),
                ("synthetic", source.replace(action, "page.dispatch_event('body', 'keydown')")),
                ("no reread", source.split("        self.assertEqual(notice.inner_text(), 'Saved')")[0]),
                ("reload", source.replace(action, "page.reload()\n        " + action))]:
            with self.subTest(variant=variant):
                plan, scope = book(), dom.StepProbes()
                # Even without an interaction keyword, a provisional read
                # cannot be confirmed by a synthetic event or another document.
                plan["cases"][0]["actions"] = ["submit the form"]
                scope.scripts_for(plan)["case:TC01"] = code
                gateway = Mock()
                row, = verify(self.client, files={"web/index.html": html}, plan=plan,
                              gateway=gateway, step_probes=scope)
                gateway.complete_text.assert_not_called()
                self.assertIn("strict mode violation", row["diagnostics"][0]["actual"])
                self.assertEqual(row["previous_status"], "failed")
                if variant == "real":
                    self.assertEqual(row["status"], "passed", row)
                    self.assertEqual(row["test_code"], code.replace(
                        "page.get_by_role('status')", "self.observed_role('status', 'notice')"))
                    self.assertGreater(row["browser"]["events"], 0)
                else:
                    self.assertEqual(row["status"], "failed", row)
                    self.assertIn("Unverified observation identity", row["output"])
                    if variant != "reload":
                        self.assertIn("missing same-document read", row["output"])
                    self.assertEqual(row["repair_stop"], "ambiguous_target")
                    self.assertEqual(scope.scripts["case:TC01"], code)

    def test_approved_delta_overrides_a_misleading_probe(self):
        from tests.test_acceptance_contract import approved
        for value in [1, 2]:
            plan = approved()
            files = {**FILES, "web/logic.js": f"export function next(){{return {value};}}".encode()}
            row, = verify(self.client, files=files, plan=plan,
                          probes={"case:TC01": CODE.replace("'1'", repr(str(value)))})
            self.assertEqual(row["status"], "passed" if value == 1 else "failed", row)
            if value == 2:
                self.assertTrue(row["contract_failure"])

    def test_module_startup_and_mobile_tap(self):
        cfg = Config(opensandbox_image=dom.BROWSER_IMAGE, verifier_permissions=GRANTS)
        rows = basic_checks(cfg, self.client, FILES, {}, GRANTS, lambda: False)
        self.assertIn("browser_start", [r["profile"] for r in rows])
        self.assertTrue(all(r["status"] == "passed" for r in rows), rows)
        row, = verify(self.client)
        self.assertEqual(row["status"], "passed", row.get("output"))
        self.assertEqual(row["test_count"], 1)
        self.assertEqual(row["browser"]["width"], 390)
        self.assertGreater(row["browser"]["events"], 0)
        self.assertEqual(row["snapshot_sha256"], snapshot(FILES))

    def test_broken_handler_and_runtime_error_cannot_pass(self):
        for script, message in [(b"// no click handler", "AssertionError"),
                                (FILES["web/app.js"] + b"\nthrow Error('page crashed');", "pageerror")]:
            with self.subTest(message=message):
                row, = verify(self.client, files={**FILES, "web/app.js": script})
                self.assertEqual(row["status"], "failed", row)
                self.assertIn(message, row["output"])

    def test_synthetic_click_and_unreachable_assertions_cannot_pass(self):
        fake = CODE.replace("page.locator('#up').tap()", "page.locator('#up').dispatch_event('click')")
        untested = CODE.replace("page = self.page", "page = self.page\n        page.click('#up')\n        return")
        row, = verify(self.client, probes={"case:TC01": fake})
        self.assertEqual(row["status"], "failed", row)
        self.assertIn("No real user input", row["output"])
        from tests.test_acceptance_contract import approved
        plan = approved()
        gateway = Mock()
        broken = {**FILES, "web/app.js": b"// does not increment"}
        row, = verify(self.client, plan=plan, gateway=gateway, files=broken, probes={"case:TC01": untested})
        self.assertEqual(row["status"], "failed", row)
        self.assertTrue(row["contract_failure"])
        self.assertEqual(row["failure_kind"], "product")
        gateway.complete_text.assert_not_called()

    def test_same_origin_fixture_and_external_requests_blocked(self):
        probe = """import unittest
class Offline(unittest.TestCase):
    def test_access(self):
        page = self.page
        page.route('**/api/count', lambda r: r.fulfill(json={'count': 5}))
        page.click('#up')
        self.assertEqual(page.evaluate("fetch('/api/count').then(r=>r.json())"), {'count': 5})
        self.assertFalse(page.evaluate("fetch('https://external.invalid').then(()=>true,()=>false)"))
        self.assertEqual(page.evaluate("fetch('/config.local.json').then(r=>r.status)"), 404)
"""
        row, = verify(self.client, files={**FILES, "config.local.json": b"{}"}, probes={"case:TC01": probe})
        self.assertEqual(row["status"], "passed", row)
