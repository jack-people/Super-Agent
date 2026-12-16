"""Complete-round acceptance, including negative evidence and partial failures."""
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

from super_agent.config import Config
from super_agent.runtime.acceptance import acceptance_plan
from super_agent.runtime.delivery_review import review_delivery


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

    def test_plan_reused_until_requirements_change(self):
        raw = json.dumps({"allow_checks": True, "criteria": [criterion("test")]})
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text", return_value=raw) as gateway:
            a = acceptance_plan(self.cfg, {"text": "goal"}, [])
            b = acceptance_plan(self.cfg, {"text": "goal"}, [], a)
            self.assertIs(a, b)
            c = acceptance_plan(self.cfg, {"text": "goal"}, [{"payload": '{"text":"change"}'}], b)
            self.assertNotEqual(c["version"], b["version"])
            self.assertEqual(gateway.call_count, 2)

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

    def test_incomplete_verdict_keeps_other_findings(self):
        self.files = {"readme.md": b"content"}
        result = self.review(["inspect", "inspect"], [verdict(row(2, "file:readme.md", status="failed"))])
        self.assertEqual(result["counts"], {"passed": 0, "failed": 1, "unverified": 1})
        self.assertIn("fix 2", result["reason"])
        self.assertFalse(result["approved"])
