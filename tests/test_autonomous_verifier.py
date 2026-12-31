"""Protocol, sandbox boundaries, provenance and the independent Verifier lifecycle."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from super_agent.adapters.codex_cli import CodexClient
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

    def test_codex_step_corrects_empty_tools_then_runs_and_returns_evidence(self):
        blocked = finish(["TC01"], [], "blocked", "unverified")
        blocked["reason"] = "本次请求的工具列表为空，无法执行测试。"
        run = dict(op="run", python="print('observed from sandbox')")
        replies = iter([blocked, run, finish(["TC01"], ["E1"])])
        requests = []

        def launch(args, **opts):
            schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text(encoding="utf-8"))
            prompt = opts["stdin"].read().decode()
            instructions, body = prompt.rsplit("\n", 1)
            request = json.loads(body)
            requests.append((instructions, request, schema))
            reply = dict(content=json.dumps(next(replies)))
            events = [dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(reply))),
                      dict(type="turn.completed", usage=dict(input_tokens=20, output_tokens=10))]
            for event in events:
                opts["stdout"].write((json.dumps(event) + "\n").encode())
            return Mock(returncode=0, poll=lambda: 0)

        observe = Mock()
        gateway = CodexClient("test", max_tokens=8000, timeout=10, observe=observe)
        with patch("super_agent.adapters.codex_cli.executable", return_value="codex"), \
                patch("super_agent.adapters.codex_cli.Popen", side_effect=launch):
            result = self.run_with(gateway, step=self.step)
        self.assertEqual(result["status"], "step_passed", result["reason"])
        self.assertFalse(result["approved"])
        self.assertTrue(result["verifier"]["empty_tools_retry"])
        self.assertEqual(len(self.client.commands_run), 1)
        self.assertEqual(observe.call_count, 3)
        self.assertEqual(len(requests), 3)
        for instructions, request, schema in requests:
            self.assertNotIn("Choose only tools", instructions)
            self.assertIn('op="run"', instructions)
            self.assertNotIn("tools", request)
            self.assertEqual(schema["required"], ["content"])
        systems = [request["messages"][0]["content"] for _, request, _ in requests]
        self.assertEqual([verifier._RUN_REMINDER in text for text in systems], [False, True, False])
        payload = json.loads(requests[-1][1]["messages"][1]["content"])
        self.assertTrue(payload["can_run"])
        self.assertEqual(payload["findings"], {})
        self.assertIn("observed from sandbox", payload["recent"][0]["result"]["observation"])
        self.assertEqual(result["checks"][0]["evidence"], ["E1"])

    def test_codex_verification_rejects_native_calls_even_with_valid_content(self):
        gateway = CodexClient("test", max_tokens=8000, timeout=10)
        reply = dict(content=json.dumps(finish(self.ids, ["file:main.py"])),
                     tool_calls=[dict(name="run", arguments="{}")])
        with patch("super_agent.adapters.codex_cli.executable", return_value="codex"), \
                patch("super_agent.adapters.codex_cli.Popen", return_value=Mock(returncode=0, poll=lambda: 0)), \
                patch("super_agent.adapters.codex_cli._read_events", return_value=(reply, {})):
            result = self.run_with(gateway)
        self.assertEqual(result["decision"], "blocked")
        self.assertEqual(result["verifier"]["error"], "ModelWorkerError")
        self.assertFalse(self.client.created_sandboxes)

    def test_codex_final_retries_only_once_and_preserves_block(self):
        blocked = finish(self.ids, [], "blocked", "unverified")
        blocked["reason"] = "The tool list is empty."
        gateway = CodexClient("test", max_tokens=8000, timeout=10)
        with patch.object(gateway, "complete_text", side_effect=[json.dumps(blocked)] * 2) as call:
            result = self.run_with(gateway)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(result["reason"], blocked["reason"])
        self.assertEqual(result["decision"], "blocked")
        self.assertFalse(result["approved"])
        self.assertFalse(self.client.created_sandboxes)

    def test_no_correction_without_grants_after_execution_or_for_other_blocks(self):
        blocked = finish(self.ids, [], "blocked", "unverified")
        blocked["reason"] = '请求中 "tools": []'
        for grants, actions in [
            (["workspace.read"], [blocked]),
            (GRANTS, [dict(blocked, reason="浏览器无法启动")]),
            (GRANTS, [dict(op="run", argv=["missing-tool"]), blocked]),
        ]:
            with self.subTest(grants=grants, actions=actions):
                gateway = CodexClient("test", max_tokens=8000, timeout=10)
                with patch.object(gateway, "complete_text", side_effect=list(map(json.dumps, actions))) as call:
                    result = self.run_with(gateway, permissions=grants)
                self.assertEqual(call.call_count, len(actions))
                self.assertEqual(result["reason"], actions[-1]["reason"])
                self.assertNotIn("empty_tools_retry", result["verifier"])
        other = scripted(blocked)
        self.assertEqual(self.run_with(other)["reason"], blocked["reason"])
        other.complete_text.assert_called_once()
        self.assertNotIn("verification", other.complete_text.call_args.kwargs)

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

    def test_final_console_check_is_separate_from_product_verdict(self):
        from super_agent.runtime.acceptance import review_summary
        files = {"site/index.html": b"<main>Demo</main>", "site/main.js": b"void 0", "other.py": b"pass"}
        self.client = Mock()
        self.client.create_sandbox.return_value = "preview"
        for code in ("space", "resource", "blank", "script", "isolation", "unknown"):
            self.client.run_command.return_value = dict(exit_code=0, stdout=json.dumps({"preview": code}))
            report = self.run_with(scripted(dict(op="read", path="site/index.html"), finish(self.ids, ["E1"])),
                                   files=files)
            self.assertEqual(report["approved"], code == "space", report["reason"])
            self.assertEqual(report["decision"], "pass" if code == "space" else "blocked")
            self.assertEqual(report["preview"]["snapshot_sha256"], snapshot(files))
            self.assertEqual(report["preview"], review_summary(report)["preview"])
            self.assertEqual(report["counts"]["failed"], 0)
            self.assertEqual(self.client.create_sandbox.call_args.kwargs["network_policy"], "deny_all")
            upload = self.client.upload_files.call_args.args[1]
            self.assertEqual(set(json.loads(upload["bundle.json"])["page"]["assets"]), {"site/main.js"})
            self.client.delete_sandbox.assert_called_with("preview")
        self.client.reset_mock()
        denied = self.run_with(scripted(dict(op="read", path="site/index.html"), finish(self.ids, ["E1"])),
                               files=files, permissions=["workspace.read"])
        self.assertEqual(denied["preview"]["code"], "permission")
        self.client.create_sandbox.assert_not_called()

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
