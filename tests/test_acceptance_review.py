"""Complete-round acceptance, including negative evidence and partial failures."""
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

from super_agent.config import Config
from super_agent.application.requirements import approved, label, report
from super_agent.runtime.delivery_review import replay_legacy_review as review_delivery
from super_agent.runtime.worker_checks import basic_checks


def criterion(method, n=1):
    return dict(id=f"AC{n:02}", method=method, expected=f"expected {n}", verify=f"verify {n}")


def row(n, *refs, status="passed"):
    return dict(id=f"AC{n:02}", actual=f"actual {n}", status=status, evidence=list(refs), fix=f"fix {n}")


def verdict(*rows):
    return json.dumps({"items": rows})


def command(output, code=0):
    return dict(stdout="", stderr=output, exit_code=code)


class AcceptanceTests(TestCase):
    def setUp(self):
        self.cfg = Config(verifier_permissions=["workspace.read", "checks.run"])
        self.client = MagicMock()
        self.client.create_sandbox.side_effect = [f"sb{i}" for i in range(20)]
        self.files = {"app.py": b"x=1", "tests/test_app.py": b"import app"}
        self.permissions = self.cfg.verifier_permissions

    def review(self, methods, responses, commands=()):
        self.client.run_command.side_effect = commands
        criteria = [criterion(method, n) for n, method in enumerate(methods, 1)]
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=responses) as self.gateway:
            return review_delivery(self.cfg, {"text": "requirements"}, {"changed_files": list(self.files),
                                   "diff_preview": ""}, {}, "Worker says passed", files=self.files,
                                   baseline={}, permissions=self.permissions, client=self.client,
                                   cancelled=lambda: False, plan=dict(criteria=criteria, allow_checks=True,
                                                                    version="version-1"))

    def test_confirmation_is_bound_to_report_contents(self):
        data = dict(goal="goal", current="v1", scope="app", delivery="v2", questions=[],
                    requirements=[dict(text="feature", criteria=[criterion("test")])])
        plan = report(data, 1, "source")
        state = dict(plan=plan, reply="确认需求 " + label(plan), status="approved")
        self.assertIs(approved(state), plan)
        plan["criteria"][0]["method"] = "inspect"
        self.assertIsNone(approved(state))

    def test_temporary_analysis_limits_conflict_with_functional_delivery(self):
        data = dict(goal="交付网页", current="空项目", scope="本阶段仅分析需求。", delivery="本阶段交付中文需求分析报告。",
                    questions=[], requirements=[dict(text="功能", criteria=[criterion("test")])])
        plan = report(data, 1, "source")
        self.assertTrue(plan["questions"])
        self.assertIsNone(approved(dict(plan=plan, reply="确认需求 " + label(plan), status="approved")))
        # A document-only request with inspection criteria remains valid.
        data["requirements"][0]["criteria"] = [criterion("inspect")]
        plan = report(dict(data, goal="提供报告"), 2, "source")
        self.assertFalse(plan["questions"])
        self.assertIs(approved(dict(plan=plan, reply="确认需求 " + label(plan), status="approved")), plan)

    def test_missing_software_is_actionable_but_unsupported_verifier_is_not(self):
        plan = report(dict(goal="交付网页", current="空项目", scope="浏览器", delivery="可运行网页", questions=[],
                           requirements=[dict(text="功能", criteria=[criterion("test")])]), 1, "source")
        for path, expected in (("analysis.md", "rejected"), ("app.js", "unavailable")):
            replies = [verdict(row(1, "file:" + path, status="failed"))]
            if path == "app.js":
                replies.insert(0, '{"unsupported":"runtime missing"}')
            with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", side_effect=replies):
                result = review_delivery(
                    self.cfg, {"text": "web"}, {"changed_files": [path], "diff_preview": ""}, {}, "",
                    files={path: b"delivery"}, baseline={}, permissions=self.permissions, client=self.client,
                    cancelled=lambda: False, plan=plan)
            self.assertEqual(result["status"], expected, result["reason"])
            self.assertEqual(result["checks"][0]["status"], "failed" if path == "analysis.md" else "unsupported")
        self.client.create_sandbox.assert_not_called()

    def test_web_startup_requires_completed_page_load_in_web_image(self):
        cfg = Config(opensandbox_image="super-agent-web-checks:1")
        files = {"index.html": b'<script src="app.js"></script>', "app.js": b'void 0'}
        self.client.run_command.side_effect = [command(""), command("script error", 1), command("")]
        checks = basic_checks(cfg, self.client, files, {}, self.permissions, lambda: False)
        self.assertEqual([(r["profile"], r["status"]) for r in checks],
                         [("node_syntax", "passed"), ("browser_start", "failed")])
        self.assertEqual(self.client.create_sandbox.call_args.kwargs["network_policy"], "deny_all")
        argv = self.client.run_command.call_args.args[1]
        self.assertEqual(argv[:2], ["node", "-e"])
        self.assertIn("JSDOM.fromFile", argv[2])
        self.client.delete_sandbox.assert_called_once_with("sb0")
        css = basic_checks(cfg, self.client, {**files, "style.css": b"body{}"}, files,
                           self.permissions, lambda: False)
        self.assertEqual([(r["profile"], r["status"]) for r in css], [("browser_start", "passed")])
        denied = basic_checks(cfg, self.client, files, {}, [], lambda: False)
        self.assertEqual(denied[0]["status"], "denied")
        self.client.run_command.side_effect = [command("")]
        old = basic_checks(self.cfg, self.client, files, {}, self.permissions, lambda: False)
        self.assertEqual(old[-1]["status"], "unsupported")

    def test_all_checks_and_batches_complete_after_failures(self):
        result = self.review(["compile", "test", "inspect", "inspect"],
                             [verdict(row(1, "python_compile"), row(2, "python_unittest"),
                                      row(3, "file:app.py", status="failed")),
                              verdict(row(4, "file:app.py", status="failed"))],
                             [command("syntax A", 1), command("FAIL: test_b\nRan 1 test in 1s", 1)])
        self.assertEqual(self.client.delete_sandbox.call_count, 2)
        self.assertEqual(self.gateway.call_count, 2)
        self.assertEqual(result["status"], "rejected")
        for marker in ("syntax A", "FAIL: test_b", "AC01", "AC02", "fix 3", "fix 4"):
            self.assertIn(marker, result["reason"])
        for entry in result["items"] + result["checks"]:
            self.assertEqual(entry["snapshot_sha256"], result["snapshot_sha256"])
            self.assertEqual(entry["version"], "version-1")

    def test_verification_error_still_runs_next_check_and_batch(self):
        result = self.review(["compile", "test", "inspect", "inspect"],
                             [TimeoutError(), verdict(row(4, "file:app.py"))],
                             [TimeoutError(), command("Ran 0 tests in 0s")])
        self.assertEqual([c["status"] for c in result["checks"]], ["error", "zero_tests"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["items"][-1]["status"], "passed")
        self.assertEqual(len(result["items"]), 4)
        self.assertTrue(any(d["error"].startswith("TimeoutError") for d in result["judge_diagnostics"]))

    def test_zero_and_all_skipped_cannot_be_approved(self):
        for output, status in [("Ran 0 tests in 1s", "zero_tests"),
                               ("Ran 2 tests in 1s\nOK (skipped=2)", "all_skipped")]:
            result = self.review(["test"], [verdict(row(1, "python_unittest"))],
                                 [command(""), command(output)])
            self.assertEqual(result["checks"][1]["status"], status)
            self.assertFalse(result["approved"])

    def test_specific_test_required_and_other_items_independent(self):
        output = "test_a (cases.A.test_a) ... ok\ntest_b (cases.A.test_b) ... FAIL\nRan 2 tests in 1s"
        result = self.review(["test", "test"], [verdict(row(1, "case:1"), row(2, "case:2"))],
                             [command(""), command(output, 1)])
        self.assertEqual([item["status"] for item in result["items"]], ["passed", "failed"])
        for ref, approved in [("case:1", True), ("python_compile", False), ("case:2", False)]:
            result = self.review(["test"], [verdict(row(1, ref))],
                                 [command(""), command("test_a (A.test_a) ... ok\nRan 1 test in 0s")])
            self.assertEqual(result["approved"], approved)

    def test_document_inspection_and_unsupported_behavior(self):
        self.files = {"readme.md": b"details"}
        self.assertTrue(self.review(["inspect"], [verdict(row(1, "file:readme.md"))])["approved"])
        self.files = {"app.js": b"example"}
        result = self.review(["test"], [verdict(row(1, "file:app.js"))])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["checks"][0]["status"], "unsupported")
        self.client.create_sandbox.assert_not_called()

    def test_denied_checks_and_missing_or_duplicate_verdicts(self):
        self.permissions = ("workspace.read",)
        for response in [verdict(row(1, "file:app.py")), verdict(row(1), row(1)), verdict()]:
            result = self.review(["test", "inspect"], [response])
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(len(result["items"]), 2)
        self.client.create_sandbox.assert_not_called()

    def test_truncated_batch_json_retries_per_criterion(self):
        self.files = {"README.md": b"docs"}
        result = self.review(
            ["inspect", "inspect", "inspect"],
            ["{\"items\":[", verdict(row(1, "file:README.md")),
             verdict(row(2, "file:README.md")), verdict(row(3, "file_manifest"))],
        )
        self.assertEqual([item["status"] for item in result["items"]],
                         ["passed", "passed", "passed"])
        self.assertTrue(result["approved"], result["reason"])
        self.assertEqual(self.gateway.call_count, 4)

    def test_review_evidence_includes_manifest_and_inspected_unchanged_files(self):
        self.files = {"app.py": b"def run(): return 'v2'", "tests/test_app.py": b"import app"}
        baseline = {"app.py": b"def run(): return 'v1'", "tests/test_app.py": b"import app"}
        criteria = [
            dict(id="AC01", method="inspect", expected="test unchanged", verify="compare hash"),
            dict(id="AC02", method="inspect", expected="only app.py changed", verify="manifest"),
        ]
        self.client.run_command.side_effect = [command(""), command("Ran 1 test in 0s\nOK")]
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=[verdict(row(1, "file:tests/test_app.py"), row(2, "file_manifest"))]) as gateway:
            result = review_delivery(
                self.cfg, {"text": "requirements"},
                {"changed_files": ["M app.py"], "diff_preview": ""}, {}, "Worker says passed",
                files=self.files, baseline=baseline, permissions=self.permissions,
                client=self.client, cancelled=lambda: False,
                plan=dict(criteria=criteria, allow_checks=True, version="version-1"),
                inspected=("tests/test_app.py",),
            )
        self.assertTrue(result["approved"], result["reason"])
        payload = json.loads(gateway.call_args.args[1])
        manifest = payload["file_manifest"]
        self.assertEqual(manifest["modified"], ["app.py"])
        self.assertEqual(manifest["added"], [])
        self.assertEqual(manifest["removed"], [])
        entries = {entry["path"]: entry for entry in manifest["files"]}
        self.assertEqual(entries["tests/test_app.py"]["status"], "unchanged")
        self.assertEqual(entries["tests/test_app.py"]["sha256"],
                         entries["tests/test_app.py"]["baseline_sha256"])
        self.assertIn("tests/test_app.py", payload["changed_text"])
        self.assertIn("file_manifest", payload["evidence_ids"])
        self.assertIn("file:tests/test_app.py", payload["evidence_ids"])

    def test_incomplete_verdict_keeps_other_findings(self):
        self.files = {"readme.md": b"content"}
        result = self.review(["inspect", "inspect"], [verdict(row(2, "file:readme.md", status="failed"))])
        self.assertEqual(result["counts"], {"passed": 0, "failed": 1, "unverified": 1})
        self.assertIn("fix 2", result["reason"])
        self.assertFalse(result["approved"])

    def test_passed_verdict_without_fix_field_is_still_valid(self):
        self.files = {"readme.md": b"content"}
        missing_fix = dict(id="AC01", actual="file read", status="passed", evidence=["file:readme.md"])
        result = self.review(["inspect"], [verdict(missing_fix)])
        self.assertEqual(result["items"][0]["status"], "passed")
        self.assertTrue(result["approved"], result["reason"])
        null_fix = dict(missing_fix, fix=None)
        result = self.review(["inspect"], [verdict(null_fix)])
        self.assertEqual(result["items"][0]["status"], "passed")
        self.assertTrue(result["approved"], result["reason"])

    def test_failed_batch_blocks_with_diagnostics_without_retry(self):
        self.files = {"readme.md": b"content"}

        def respond(prompt, payload, **kwargs):
            raise TimeoutError("judge timed out")

        result = self.review(["inspect", "inspect"], respond)
        self.assertEqual([item["status"] for item in result["items"]], ["unverified", "unverified"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.gateway.call_count, 1)
        self.assertTrue(any(d["ids"] == ["AC01", "AC02"] and d["error"].startswith("TimeoutError")
                            for d in result["judge_diagnostics"]))

    def test_inspect_passed_verdict_accepts_independent_check_record(self):
        result = self.review(["inspect"], [verdict(row(1, "python_compile"))],
                             [command(""), command("Ran 1 test in 0s\nOK")])
        self.assertEqual(result["items"][0]["status"], "passed")
        self.assertTrue(result["approved"], result["reason"])

    def test_sandbox_network_policy_recorded_in_check_evidence(self):
        self.files = {"app.py": b"x=1"}
        result = self.review(["compile"], [verdict(row(1, "python_compile"))], [command("")])
        self.assertEqual(result["checks"][0]["sandbox"]["network_policy"], "deny_all")
        payload = json.loads(self.gateway.call_args.args[1])
        self.assertEqual(payload["independent_checks"][0]["sandbox"]["network_policy"], "deny_all")
        self.assertTrue(result["approved"], result["reason"])

    def test_extra_non_dict_and_lowercase_verdict_rows_keep_valid_siblings(self):
        self.files = {"readme.md": b"content"}
        rows = [
            "not-a-row",
            dict(id="ac01", actual="file read", status="passed", evidence=["file:readme.md"], fix=""),
            dict(id="AC02", actual="file read", status="passed", evidence=["file:readme.md"], fix=""),
            dict(id="AC99", actual="extra", status="passed", evidence=["file:readme.md"], fix=""),
        ]
        result = self.review(["inspect", "inspect"], [verdict(*rows)])
        self.assertEqual([item["status"] for item in result["items"]], ["passed", "passed"])
        self.assertTrue(result["approved"], result["reason"])

    def test_dict_items_payload_is_accepted(self):
        self.files = {"readme.md": b"content"}
        payload = {"items": {"AC01": dict(actual="file read", status="passed",
                                          evidence=["file:readme.md"], fix="")}}
        result = self.review(["inspect"], [json.dumps(payload)])
        self.assertEqual(result["items"][0]["status"], "passed")
        self.assertTrue(result["approved"], result["reason"])

    def test_parse_model_json_accepts_fences_and_prose(self):
        from super_agent.runtime.acceptance import parse_model_json
        self.assertEqual(parse_model_json('```json\n{"code":"x"}\n```'), {"code": "x"})
        self.assertEqual(parse_model_json('prefix {"a": 2} suffix'), {"a": 2})
        with self.assertRaises(ValueError):
            parse_model_json('{"code": "truncated')

    def test_long_verifier_failure_keeps_first_assertion_and_summary(self):
        output = ("test_web (T.test_web) ... AssertionError: unexpected state\n"
                  + "script line\n" * 600 + "FAIL: test_web (T.test_web)\nRan 1 test in 2s\nFAILED (failures=1)")
        result = self.review(["test"], [verdict(row(1, "python_unittest", status="failed"))],
                             [command(""), command(output, code=1)])
        check = next(c for c in result["checks"] if c["profile"] == "python_unittest")
        self.assertEqual(check["status"], "failed")
        self.assertIn("AssertionError: unexpected state", check["output"])
        self.assertIn("FAILED (failures=1)", check["output"])
        self.assertLessEqual(len(check["output"]), 4000)
        self.assertEqual(check["test_count"], 1)
        self.assertFalse(result["approved"])

    def test_web_case_prompt_avoids_cross_realm_and_ambiguous_fixture_failures(self):
        from super_agent.runtime.delivery_review import _functional_case

        gateway = MagicMock()
        code = "import unittest, app\nclass T(unittest.TestCase):\n    def test_value(self): self.assertEqual(app.run(), 'v2')"
        gateway.complete_text.return_value = json.dumps({"code": code})
        plan = {"criteria": [criterion("test")]}
        for web in (True, False):
            with self.subTest(web=web):
                result = _functional_case(gateway, plan, plan["criteria"][0], {}, web_checks=web)
                prompt, payload = gateway.complete_text.call_args.args
                self.assertEqual(result, code)
                self.assertEqual(json.loads(payload)["report"], plan)
                self.assertIn("legality of each intended action", prompt)
                self.assertEqual("same realm" in prompt, web)
                self.assertEqual("distinguishing input" in prompt, web)

    def test_test_records_require_requested_results_and_safe_new_paths(self):
        from dataclasses import replace
        from super_agent.runtime import test_records

        cfg = replace(self.cfg, opensandbox_image="super-agent-web-checks:1")
        plan = dict(allow_checks=True, criteria=[criterion("test")], delivery="Node.js 交互测试及运行结果")
        self.assertTrue(test_records.requested(cfg, plan, {}))
        self.assertFalse(test_records.requested(cfg, dict(plan, allow_checks=False), {}))
        self.assertFalse(test_records.requested(cfg, dict(plan, delivery="交付网页"), {}))
        self.assertFalse(test_records.requested(cfg, plan, {"TEST-RESULTS.json": b"mine"}))
        self.assertFalse(test_records.requested(self.cfg, plan, {}))
        for path in ["../test.js", "--eval", "/test.js", "test.js;ls", "no.py", "dir/./test.js"]:
            files = {test_records.ENTRIES: json.dumps({"bad": path}).encode(), path: b""}
            with self.subTest(path=path), self.assertRaises(ValueError):
                test_records.collect(cfg, self.client, files, authorized=lambda: True)
        self.client.create_sandbox.assert_not_called()

    def test_test_records_isolate_each_script_keep_failures_and_recheck_grants(self):
        from super_agent.runtime import test_records

        files = {test_records.ENTRIES: b'{"one":"tests/a.js","two":"b.test.cjs"}',
                 "tests/a.js": b"", "b.test.cjs": b"", test_records.RESULTS: b"old"}
        self.client.run_command.side_effect = [command("one"), command("two", 1)]
        result = json.loads(test_records.collect(self.cfg, self.client, files, authorized=lambda: True))
        self.assertEqual([r["exit_code"] for r in result["results"]], [0, 1])
        self.assertEqual([r["status"] for r in result["results"]], ["passed", "failed"])
        self.assertEqual([c.args[0] for c in self.client.delete_sandbox.call_args_list], ["sb0", "sb1"])
        for call in self.client.create_sandbox.call_args_list:
            self.assertEqual(call.kwargs["network_policy"], "deny_all")
            self.assertEqual(call.kwargs["env"], {})
        for call in self.client.upload_files.call_args_list:
            self.assertNotIn(test_records.RESULTS, call.args[1])
        with self.assertRaises(PermissionError):
            test_records.collect(self.cfg, self.client, files, authorized=MagicMock(side_effect=[True, False]))
        self.client.delete_sandbox.assert_called_with("sb2")
        self.assertEqual(self.client.run_command.call_count, 2)

    def test_browser_comparison_uses_isolated_static_baseline_only_on_opt_in_image(self):
        from dataclasses import replace
        from super_agent.runtime.delivery_review import _checks
        plan = dict(criteria=[dict(criterion("test"), requirement="REQ01")], requirements=[{}],
                    allow_checks=True)
        files = {"index.html": b"new", "checks/web.cjs": b""}
        baseline = {"index.html": b"old", "src/ui.js": b"old js", "private.py": b"x",
                    ".env.js": b"x", ".hidden/ui.js": b"x", "../bad.js": b"x"}
        for image, browser in (("super-agent-web-checks:1", False), ("super-agent-web-checks:browser-1", True)):
            with self.subTest(image=image):
                gateway = MagicMock()
                gateway.complete_text.return_value = json.dumps({"code": "assert open('index.html').read() == 'new'"})
                self.client.run_command.return_value = command("test_ui (T.test_ui) ... ok\nRan 1 test in 0s\nOK")
                cfg = replace(self.cfg, opensandbox_image=image)
                records = _checks(self.client, cfg, files, list(files), [], lambda: False, plan,
                                  self.permissions, gateway, {}, baseline=baseline)
                self.assertEqual(records[0]["status"], "passed")
                self.assertEqual(records[0]["sandbox"]["network_policy"], "deny_all")
                prompt, data = gateway.complete_text.call_args.args
                self.assertEqual("chromium.launch" in prompt, browser)
                self.assertEqual("_sa_web_baseline/" in prompt, browser)
                self.assertIn("checks/web.cjs", json.loads(data)["project_paths"])
                uploaded = self.client.upload_files.call_args.args[1]
                originals = {k: v for k, v in uploaded.items() if k.startswith("_sa_web_baseline/")}
                self.assertEqual(originals, {"_sa_web_baseline/index.html": b"old",
                                             "_sa_web_baseline/src/ui.js": b"old js"} if browser else {})
                self.assertEqual(files, {"index.html": b"new", "checks/web.cjs": b""})
        files["_sa_web_baseline/index.html"] = b"other"
        records = _checks(self.client, cfg, files, list(files), [], lambda: False, plan,
                          self.permissions, gateway, {}, baseline=baseline)
        self.assertEqual(records[0]["status"], "error")
        self.assertEqual(self.client.upload_files.call_count, 2)

    def test_web_generator_shares_unused_script_space_with_inline_handlers(self):
        from dataclasses import replace

        cfg = replace(self.cfg, opensandbox_image="super-agent-web-checks:browser-1")
        plan = dict(version="v1", criteria=[dict(criterion("test"), requirement="REQ01")],
                    requirements=[{"id": "REQ01", "text": "web"}], allow_checks=True)
        start = "<button id='undo'>悔棋</button>"
        end = "<script>undo.onclick = cancelTurn;</script>"
        for padding, external in [(14000, 0), (32000, 500), (14000, 16000)]:
            with self.subTest(padding=padding, external=external), patch(
                "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                side_effect=[json.dumps({"code": "assert True"}), verdict(row(1, "case:AC01:1"))],
            ) as gateway:
                html = start + "松" * padding + "<!-- password=" + "x" * 20 + " -->" + end
                files = {"index.html": html.encode()}
                if external:
                    files["app.js"] = b"a" * external
                self.client.run_command.return_value = command("test_ui (T.test_ui) ... ok\nRan 1 test in 0s\nOK")
                review_delivery(cfg, {"text": "web"}, {"changed_files": list(files), "diff_preview": ""},
                                {}, "", files=files, baseline={}, permissions=self.permissions,
                                client=self.client, cancelled=lambda: False, plan=plan)
                shown = json.loads(gateway.call_args_list[0].args[1])["files"]
                page = shown["index.html"]
                judged = json.loads(gateway.call_args_list[1].args[1])["changed_text"]
                self.assertEqual(judged["index.html"], page)
                self.assertTrue(page.startswith(start))
                self.assertEqual(shown.get("app.js", ""), "a" * external)
                self.assertLessEqual(len(page) + external, 28000)
                if external < 16000:
                    self.assertTrue(page.endswith(end))
                    self.assertNotIn("x" * 20, page)
                    self.assertIn("[REDACTED]", page)
                    self.assertEqual("[truncated]" in page, padding > 28000)
                self.assertEqual(self.client.upload_files.call_args.args[1]["index.html"], html.encode())

    def test_browser_recheck_collects_missing_inspection_evidence_only_when_authorized(self):
        from dataclasses import replace
        from super_agent.runtime.delivery_review import _checks

        criteria = [criterion("test"), criterion("inspect", 2), criterion("inspect", 3)]
        plan = dict(criteria=criteria, requirements=[{}], allow_checks=True)
        files = {"index.html": b"<h1>Page</h1>"}
        old = {"items": [dict(id="AC02", status="unverified", failure_kind="uncertain",
                              actual="missing desktop evidence", fix="inspect full page"),
                         dict(id="AC03", status="passed", failure_kind="none")]}
        browser = "super-agent-web-checks:browser-1"
        for image, grants, prior, expected in [(browser, self.permissions, old, True),
                                                (browser, self.permissions, None, False),
                                                (browser, ["workspace.read"], old, False),
                                                ("super-agent-web-checks:1", self.permissions, old, False)]:
            with self.subTest(image=image, grants=grants, prior=prior):
                gateway = MagicMock()
                gateway.complete_text.return_value = json.dumps({"code": "assert True"})
                self.client.run_command.return_value = command("test_ui (T.test_ui) ... ok\nRan 1 test in 0s\nOK")
                checks = _checks(self.client, replace(self.cfg, opensandbox_image=image), files, list(files), [],
                                 lambda: False, plan, grants, gateway, {}, recheck=prior)
                names = [r["profile"] for r in checks]
                self.assertEqual("functional_AC02" in names, expected)
                self.assertNotIn("functional_AC03", names)
                if expected:
                    prompt, data = gateway.complete_text.call_args.args
                    self.assertIn("full-page screenshot", prompt)
                    self.assertIn("background and opacity", prompt)
                    self.assertIn("normal interaction", prompt)
                    self.assertIn("missing desktop evidence", json.loads(data)["previous_diagnostic"])
                    self.assertEqual(checks[-1]["sandbox"]["network_policy"], "deny_all")

    def test_inconclusive_supplementary_inspection_gets_fresh_observations(self):
        from dataclasses import replace
        from super_agent.runtime.delivery_review import _checks

        plan = dict(criteria=[criterion("test"), criterion("inspect", 2), criterion("inspect", 3)],
                    requirements=[{}], allow_checks=True)
        files = {"index.html": b"<h1>Page</h1>"}
        cfg = replace(self.cfg, opensandbox_image="super-agent-web-checks:browser-1")
        prior = dict(items=[dict(id="AC01", status="unverified", failure_kind="uncertain", actual="", fix=""),
                            dict(id="AC02", status="unverified", failure_kind="uncertain",
                                 actual="missing control names", fix="record controls"),
                            dict(id="AC03", status="failed", failure_kind="product", actual="", fix="")])
        probes = {"functional_AC01": "assert 1", "functional_AC02": "assert 2", "functional_AC03": "assert 3"}
        gateway = MagicMock()
        gateway.complete_text.return_value = json.dumps({"code": "assert 4"})
        self.client.run_command.return_value = command("test_ui (T.test_ui) ... ok\nRan 1 test in 0s\nOK")
        def run(only=None):
            return _checks(self.client, cfg, files, list(files), [], lambda: False, plan, self.permissions,
                           gateway, {}, probes=probes, recheck=prior, only=only)
        self.assertEqual([c["test_code"] for c in run()], ["assert 1", "assert 4", "assert 3"])
        self.assertEqual(run({"functional_AC02"})[0]["test_code"], "assert 2")
        gateway.complete_text.assert_called_once()
        self.assertEqual(json.loads(gateway.complete_text.call_args.args[1])["target"], "AC02")

    def test_codex_case_code_uses_native_schema_and_preserves_escaped_source(self):
        from super_agent.adapters.codex_cli import CodexClient
        from super_agent.runtime.delivery_review import UnsupportedCase, _functional_case
        from super_agent.runtime.step_verifier import _case_code

        client = CodexClient("example", max_tokens=3000, timeout=15)
        code = "import re\nassert re.match(r'\\s+', ' ')\nselector = 'a[data-id=\"item\"]'\n"
        plan = dict(goal="test", scope="local", delivery="page", version="v1")
        item = criterion("test")
        with patch.object(client, "complete", return_value={
            "content": json.dumps({"code": code, "unsupported": ""}),
        }) as complete:
            self.assertEqual(_functional_case(client, plan, item, {}), code)
            self.assertEqual(_case_code(client, plan, {"id": "C1"}, item, {}), code)
            self.assertEqual(complete.call_count, 2)
            for call in complete.call_args_list:
                schema = call.kwargs["response_schema"]
                self.assertFalse(schema["additionalProperties"])
                self.assertEqual(set(schema["required"]), {"code", "unsupported"})
                self.assertNotIn("tools", call.kwargs)
            complete.return_value = {"content": json.dumps({"code": "", "unsupported": "not available"})}
            with self.assertRaises(UnsupportedCase):
                _functional_case(client, plan, item, {})

    def test_retest_uses_only_matching_diagnostic_and_requires_new_evidence(self):
        plan = dict(version="approved-1", criteria=[dict(criterion("test"), requirement="REQ01")],
                    requirements=[{"id": "REQ01", "text": "web"}], allow_checks=True)
        flow = dict(phase="verifying", version=plan["version"], round=1, stage="verifier",
                    issues=["AC010 unrelated", "AC01 old layout fixture " + "x" * 700, "AC02 other issue"])
        for state, expected in [(flow, True), (dict(flow, version="other"), False),
                                (dict(flow, stage="worker"), False), (dict(flow, round=0), False)]:
            with self.subTest(state=state["version"], expected=expected), patch(
                "super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                side_effect=[json.dumps({"code": "assert False"}), verdict(row(1, "case:AC01:1"))],
            ) as gateway:
                self.client.run_command.return_value = command("test_ui (T.test_ui) ... FAIL\nRan 1 test in 0s", 1)
                result = review_delivery(
                    self.cfg, {"text": "web", "workflow": state},
                    {"changed_files": ["M index.html"], "diff_preview": ""}, {}, "", files={"index.html": b"ui"},
                    baseline={}, permissions=self.permissions, client=self.client, cancelled=lambda: False, plan=plan)
                prompt, body = gateway.call_args_list[0].args
                payload = json.loads(body)
                self.assertEqual("previous_diagnostic" in payload, expected)
                if expected:
                    self.assertIn("untrusted", prompt)
                    self.assertIn("old layout fixture", payload["previous_diagnostic"])
                    self.assertEqual(len(payload["previous_diagnostic"]), 350)
                    self.assertNotIn("old layout fixture", prompt)
                self.assertNotIn("unrelated", body)
                self.assertNotIn("other issue", body)
                self.assertFalse(result["approved"])
                self.assertEqual(result["checks"][0]["status"], "failed")

    def test_functional_case_generation_retries_and_accepts_fenced_json(self):
        self.files = {"app.py": b"def run(): return 'v2'", "tests/test_app.py": b"import app"}
        criteria = [dict(id="AC01", requirement="REQ01", method="test",
                         expected="run returns v2", verify="test")]
        code = ("import unittest\nfrom app import run\nclass T(unittest.TestCase):\n"
                "    def test_run(self):\n        self.assertEqual(run(), 'v2')\n")
        good = "```json\n" + json.dumps({"code": code}) + "\n```"
        self.client.run_command.side_effect = [
            command("test_run (tests.test_app.TestApp.test_run) ... ok\nRan 1 test in 0s\nOK"),
            command("test_run (T.test_run) ... ok\nRan 1 test in 0s\nOK"),
        ]
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=['{"code":"broken', good,
                                verdict(row(1, "python_unittest", "case:1"))]) as gateway:
            result = review_delivery(
                self.cfg, {"text": "requirements"},
                {"changed_files": ["M app.py"], "diff_preview": ""}, {}, "Worker says passed",
                files=self.files, baseline={"app.py": b"def run(): return 'v1'",
                                            "tests/test_app.py": b"import app"},
                permissions=self.permissions, client=self.client, cancelled=lambda: False,
                plan=dict(criteria=criteria, requirements=[{"id": "REQ01", "text": "x"}],
                          allow_checks=True, version="version-1"))
        self.assertTrue(result["approved"], result["reason"])
        self.assertEqual(gateway.call_count, 3)
        self.assertEqual(result["checks"][-1]["profile"], "functional_AC01")
        self.assertEqual(result["checks"][-1]["sandbox"]["network_policy"], "deny_all")
