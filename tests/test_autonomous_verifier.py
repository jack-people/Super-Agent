"""Protocol, sandbox boundaries, provenance and the independent Verifier lifecycle."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from super_agent.application import execution_book as book
from super_agent.application.recheck import _approved
from super_agent.config import Config
from super_agent.runtime import verifier
from super_agent.tools.cli.testing import snapshot
from tests.test_acceptance_contract import approved
from tests.test_direct_model_executor import LocalSandboxClient


GRANTS = ("workspace.read", "checks.run")


def finish(ids, refs, decision="pass", status="passed", actual="observed"):
    return dict(op="finish", decision=decision, reason="independent result",
                items=[dict(id=k, status=status, evidence=refs, actual=actual,
                            fix="" if status == "passed" else "resolve the problem") for k in ids])


def scripted(*turns):
    gateway = Mock(model_name="scripted-verifier")
    gateway.complete_text.side_effect = [json.dumps(t) for t in turns]
    return gateway


class AutonomousVerifierTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(verifier_permissions=GRANTS)
        self.client = LocalSandboxClient()
        self.addCleanup(self.client.close)
        self.files = {"main.py": b"print(int(input()) * 2)\n", ".env.local": b"private"}
        self.plan = approved(False)
        self.options = dict(files=self.files, baseline={}, plan=self.plan, permissions=GRANTS, cancelled=lambda: False)
        self.step = self.plan["steps"][0]
        self.ids = ["TC01", "AC01"]

    def run_with(self, gateway, **options):
        return verifier.verify(self.config, self.client, gateway, **{**self.options, **options})

    def test_two_independent_setups_and_self_correction_in_one_session(self):
        first = dict(op="run", python="print('setup left, vacancy=0, score=4')")
        second = dict(op="run", argv=["python", "example.py"],
                      files={"example.py": "print('setup right, vacancy=19, score=1')"})
        draft = finish(self.ids, ["E1"], "blocked", "unverified")
        gateway = scripted(first, dict(op="report", items=draft["items"]), second,
                           dict(op="recall", id="E1"),
                           finish(self.ids, ["E1", "E2"], actual="independent inputs differ"))
        with patch("super_agent.runtime.review_loop.complete_review", side_effect=AssertionError), \
                patch("super_agent.runtime.contract_runner.run_contract", side_effect=AssertionError):
            review = self.run_with(gateway)
        self.assertTrue(review["approved"], review["reason"])
        self.assertTrue(_approved(review, self.plan, snapshot(self.files)))
        changed = deepcopy(review)
        changed["verifier"]["records"]["E2"]["result"]["stdout"] = "tampered"
        self.assertFalse(_approved(changed, self.plan, snapshot(self.files)))
        self.assertEqual(gateway.complete_text.call_count, 5)
        data = json.loads(gateway.complete_text.call_args.args[1])
        self.assertIn("setup left", str(data["recent"][-1]))
        self.assertEqual(data["findings"]["TC01"]["status"], "unverified")
        records = review["verifier"]["records"]
        self.assertIn("vacancy=0", records["E1"]["result"]["stdout"])
        self.assertIn("vacancy=19", records["E2"]["result"]["stdout"])
        self.assertEqual(records["E2"]["request"], second)
        self.assertEqual(len(self.client.deleted_sandboxes), 2)
        self.assertNotIn("example.py", self.files)
        self.assertNotIn("private", str(data))

    def test_verifier_may_replace_broken_tests_and_choose_nonzero_exit_as_expected(self):
        gateway = scripted(dict(op="run", argv=["missing-tool"]),
                           dict(op="run", python="import sys;print('expected invalid input');sys.exit(3)"),
                           finish(self.ids, ["E2"]))
        review = self.run_with(gateway)
        self.assertTrue(review["approved"])
        self.assertEqual([review["verifier"]["records"][k]["result"]["exit_code"] for k in ("E1", "E2")],
                         [127, 3])

    def test_submit_step_reuse_evidence_only_on_same_snapshot_and_never_reuse_verdict(self):
        memory = verifier.Memory()
        code = ("import subprocess,sys\nfor _ in range(2):\n"
                "    out=subprocess.check_output([sys.executable,'main.py'],input=b'2\\n')\n"
                "    print(out);assert out.strip()==b'4'")
        result = self.run_with(scripted(dict(op="run", python=code), finish(["TC01"], ["E1"])),
                               step=self.step, memory=memory)
        row = result["checks"][0]
        self.assertEqual(result["status"], "step_passed")
        self.assertFalse(result["approved"])
        self.assertTrue(book.verified_contract(self.plan, self.plan["cases"][0], row, snapshot(self.files)))
        for field in ("actual", "snapshot_sha256", "version", "session", "evidence_digests", "verifier_receipt"):
            bad = dict(row, **{field: "tampered"})
            self.assertFalse(book.verified_contract(self.plan, self.plan["cases"][0], bad, snapshot(self.files)))
        revision = self.run_with(scripted(finish(self.ids, ["E1"], "revise", "failed")), memory=memory)
        self.assertEqual(revision["decision"], "revise")
        self.assertFalse(revision["approved"])
        self.assertEqual(len(self.client.commands_run), 1)
        changed = self.run_with(scripted(finish(self.ids, ["E1"])), memory=memory,
                                files={"main.py": b"print(2)"})
        self.assertFalse(changed["approved"])

    def test_malformed_reports_return_to_same_agent_without_automatic_acceptance(self):
        ok = finish(self.ids, ["E1"])
        duplicate = deepcopy(ok)
        duplicate["items"].append(duplicate["items"][0])
        gateway = scripted(dict(op="read", path="main.py"), finish(self.ids, ["H1"]),
                           finish(["TC01"], ["E1"]), duplicate, ok)
        report = self.run_with(gateway)
        self.assertTrue(report["approved"])
        self.assertEqual(gateway.complete_text.call_count, 5)
        self.assertIn("protocol_error", gateway.complete_text.call_args.args[1])
        self.assertFalse(self.client.commands_run)

    def test_denied_run_or_hidden_path_cannot_generate_verification_evidence(self):
        for action, grants in ((dict(op="run", python="print(1)"), ["workspace.read"]),
                               (dict(op="read", path=".env.local"), GRANTS),
                               (dict(op="read", path="../x"), GRANTS),
                               (dict(op="run", argv=["python"], files={"main.py": ""}), GRANTS)):
            result = self.run_with(scripted(action, finish(self.ids, ["E1"])), permissions=grants)
            self.assertFalse(result["approved"])
            self.assertIn("error", result["verifier"]["records"]["E1"]["result"])
        self.assertFalse(self.client.created_sandboxes)

    def test_no_read_permission_exposes_neither_previews_nor_prior_records(self):
        memory = verifier.Memory()
        previous = self.run_with(scripted(dict(op="read", path="main.py"), finish(self.ids, ["E1"])),
                                 memory=memory)
        self.assertTrue(previous["approved"])
        gw = scripted(finish(self.ids, ["E1"]))
        result = self.run_with(gw, permissions=["checks.run"], memory=memory, previous=previous,
                               context={"diff": "private diff"})
        self.assertFalse(result["approved"])
        self.assertEqual(result["verifier"]["records"], {})
        self.assertEqual(result["evidence"]["changed_text"], {})
        gw.complete_text.assert_not_called()

    def test_cleanup_failure_and_cancellation_block_publication(self):
        with patch.object(self.client, "delete_sandbox", side_effect=OSError):
            report = self.run_with(scripted(dict(op="run", argv=["python", "-V"]), finish(self.ids, ["E1"])))
        self.assertFalse(report["approved"])
        self.assertEqual(report["verifier"]["error"], "CleanupError")
        gw = scripted(finish(self.ids, ["file:main.py"]))
        self.assertFalse(self.run_with(gw, cancelled=lambda: True)["approved"])
        gw.complete_text.assert_not_called()

    def test_manual_review_needs_new_observations(self):
        previous = self.run_with(scripted(dict(op="read", path="main.py"), finish(self.ids, ["E1"])))
        with patch("super_agent.model_management.gateway", return_value=scripted(finish(self.ids, ["E1"]))) as choose:
            result = verifier.review_delivery(self.config, {}, {}, [], "", client=self.client,
                                              recheck=previous, **self.options)
        self.assertFalse(result["approved"])
        self.assertEqual(choose.call_count, 1)
        previous["snapshot_sha256"] = "different"
        with self.assertRaises(ValueError):
            verifier.review_delivery(self.config, {}, {}, [], "", client=self.client, recheck=previous, **self.options)
