"""Sealed rechecks use real task state and sandbox calls with offline fakes."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from super_agent.application import requirements
from super_agent.application.recheck import SnapshotRecheck
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.clock import now
from super_agent.domain.errors import UserError
from super_agent.runtime.delivery_review import replay_legacy_review as review_delivery
from tests.test_autonomous_verifier import finish
from super_agent.runtime.tool_artifacts import ToolArtifacts
from super_agent.tools.cli.testing import snapshot


def plan():
    return requirements.report(dict(goal="交付应用", current="旧版", scope="功能", delivery="可运行应用",
                                    questions=[], requirements=[dict(text="交互", criteria=[
                                        dict(method="test", expected="正确输出", verify="运行交互")])]), 1, "request")


CODE = ("import unittest\nfrom pathlib import Path\nclass Probe(unittest.TestCase):\n"
        "    def setUp(self): Path('page.html').read_text().index('app ')\n"
        "    def test_output(self): self.assertEqual(Path('page.html').read_text(), 'app')\n")
PASS = dict(stdout="", stderr="test_output (Probe) ... ok\nRan 1 test in 1s\nOK", exit_code=0)
FAIL = dict(stdout="", stderr="test_output (Probe) ... FAIL\nRan 1 test in 1s\nFAILED", exit_code=1)


def previous(files, approved):
    identity = snapshot(files)
    return dict(approved=False, plan=approved, snapshot_sha256=identity, checks=[
        dict(profile="functional_AC01", version=approved["version"], snapshot_sha256=identity,
             test_code=CODE, status="passed")])


def judge(kind):
    return json.dumps(dict(items=[dict(id="AC01", actual="observed", fix="reproduce",
                                       failure_kind=kind, status="passed" if kind == "none" else "failed",
                                       evidence=["case:AC01:1"])]))


class ProbeTests(unittest.TestCase):
    def test_probe_repair_reports_and_enforces_remaining_space(self):
        from super_agent.runtime.probe_repair import repair_probe

        source = CODE + "#" + "a" * (12000 - len(CODE) - 4)
        record = dict(test_code=source, output="failed")
        gateway = Mock()
        for n in (3, 4):
            gateway.complete_text.return_value = json.dumps(dict(
                kind="test_script", reason="correct fixture",
                edits=[dict(before="'app '", after="'" + "a" * (4 + n) + "'")]))
            result = repair_probe(gateway, {}, {"method": "inspect"}, {}, record, "")
            prompt, payload = gateway.complete_text.call_args.args
            self.assertIn("max_growth", prompt)
            self.assertEqual(json.loads(payload)["max_growth"], 3)
            self.assertEqual(result is not None, n == 3)
        self.assertEqual(record["test_code"], source)

    def review(self, kind, runs, patch_data, prior_items=()):
        cfg = Config(verifier_permissions=["workspace.read", "checks.run"])
        self.client = Mock()
        self.client.create_sandbox.side_effect = ["isolated1", "isolated2"]
        self.client.run_command.side_effect = runs
        files, approved = {"page.html": b"app"}, plan()
        replies = [json.dumps(patch_data)]
        with patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                   side_effect=[*replies, judge(kind)]):
            return review_delivery(cfg, {"text": "goal"}, dict(diff_preview="", changed_files=list(files)),
                                   [], "", files=files, baseline={}, permissions=cfg.verifier_permissions,
                                   client=self.client, cancelled=lambda: False, plan=approved,
                                   recheck=dict(previous(files, approved), items=prior_items))

    def test_green_probe_missing_required_interaction_needs_new_evidence(self):
        items = [dict(id="AC01", status="unverified", failure_kind="test_script",
                      actual="only checked the first action", fix="exercise second action")]
        edit = dict(before=": self.assertEqual(",
                    after=":\n        self.assertTrue(Path('page.html').is_file())\n        self.assertEqual(")
        review = self.review("none", [PASS, PASS], dict(kind="test_script", reason="missing action", edits=[edit]), items)
        self.assertTrue(review["approved"], review["reason"])
        self.assertEqual(self.client.run_command.call_count, 2)
        self.assertEqual(review["probe_repairs"][0]["previous"]["status"], "passed")
        self.assertIn("is_file", review["checks"][0]["test_code"])
        # A successful exit and an optimistic verdict cannot replace missing coverage.
        refused = self.review("none", [PASS], dict(kind="uncertain"), items)
        self.assertFalse(refused["approved"])
        self.assertEqual(self.client.run_command.call_count, 1)

    def test_repair_requires_new_evidence_and_never_changes_delivery(self):
        patch_data = dict(kind="test_script", reason="wrong fixture",
                          edits=[dict(before="'app '", after="'app'")])
        review = self.review("none", [FAIL, PASS], patch_data)
        self.assertTrue(review["approved"], review["reason"])
        self.assertEqual(review["probe_repairs"][0]["previous"]["status"], "failed")
        first, second = self.client.upload_files.call_args_list
        self.assertNotEqual(first.args[0], second.args[0])
        self.assertEqual(first.args[1]["page.html"], second.args[1]["page.html"])
        self.assertEqual(self.client.delete_sandbox.call_count, 2)
        self.assertEqual(first.args[1]["_sa_independent_case.py"], CODE.encode())
        self.assertNotEqual(first.args[1]["_sa_independent_case.py"], second.args[1]["_sa_independent_case.py"])

    def test_no_automatic_product_repair_for_script_or_ambiguous_failure(self):
        for kind in ("product", "test_script", "environment", "uncertain", "none"):
            with self.subTest(kind=kind):
                review = self.review(kind, [FAIL, PASS], dict(kind=kind, reason="bad assumption", edits=[
                    dict(before="self.assertEqual(Path('page.html').read_text(), 'app')", after="pass")]))
                self.assertFalse(review["approved"])
                self.assertEqual(review["status"], "rejected" if kind == "product" else "unavailable")
                self.assertEqual(self.client.run_command.call_count, 2 if kind == "test_script" else 1)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.app = Application(self.root, channels=[])
        self.addCleanup(self.app.close)
        config = Config(executor_mode="direct_model", executor_review_enabled=True, workspace_root=str(self.root),
                        evaluator_mode="model_gateway", evaluator_provider="openai_compatible",
                        evaluator_model="verifier", evaluator_endpoint="http://127.0.0.1:9/v1",
                        verifier_permissions=["workspace.read", "checks.run"])
        self.app.engine.config = config
        self.client = Mock()
        self.client.create_sandbox.return_value = "fresh"
        self.client.run_command.return_value = PASS
        self.client.run_command.side_effect = lambda sid, argv, cwd, timeout: (
            dict(exit_code=0, stdout=json.dumps({"preview": "focus"}))
            if argv[:4] == ["python", "-I", "-B", "-c"] else self.client.run_command.return_value)
        self.executor = Mock(client=self.client, model_dir=self.root, git="git", ledger=None)
        self.executor._task_deadline.return_value = float("inf")
        artifacts = ToolArtifacts(self.root / "snapshots", lambda: self.executor)
        self.app.engine.router.artifacts = artifacts
        event = dict(source="manual", external_id="one", repository=config.repository,
                     actor="local-user", addressed=True, kind="issue", text="开发演示应用", thread_key="web:one")
        received = self.app.engine.receive(event)
        ticket = self.ticket = received["task_id"]
        approved = plan()
        binding = SimpleNamespace(project_id="a"*32, binding_version=1, base_commit="b"*40)
        self.files = {"page.html": b"app", "test-results.json": b"{}", "test-entries.json": b"{}"}
        meta = artifacts.snapshots.capture_bundle(self.files, [], binding.base_commit, ticket=ticket, attempt=1,
                                                 assignment="original", binding=binding)
        self.digest = meta["sha256"]
        source = self.root / "report.json"
        self.report = source
        source.write_text(json.dumps(dict(
            task_id=ticket, attempt=1, snapshot_id=meta["snapshot_id"], snapshot_sha256=self.digest,
            return_code=0, stop_reason="evaluator_review_failed", acceptance_plan=approved,
            final_gate=dict(ok=True, committed=True, snapshot_sha256=snapshot(self.files)),
            evaluator_review=previous(self.files, approved), diff_preview="", changed_files=list(self.files)
        )), encoding="utf-8")
        sha = hashlib.sha256(source.read_bytes()).hexdigest()
        result = dict(snapshot_id=meta["snapshot_id"], snapshot_sha256=self.digest, snapshot_uri=meta["uri"],
                      sha256=sha, artifact=str(source), mode="direct_model", block_reason="evaluator_review_failed")
        stamp = now()
        state = dict(status="approved", plan=approved, reply="确认需求 " + requirements.label(approved))
        with self.app.store.tx() as db:
            db.execute("INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,binding_version,"
                       "status,created_at,updated_at) VALUES(?,?,?,?,?,?,1,'active',?,?)",
                       (binding.project_id, config.repository, event["actor"], "managed", "demo",
                        str(self.root), stamp, stamp))
            db.execute("INSERT INTO project_access(project_id,principal,source,role,version,created_at) "
                       "VALUES(?,?,'manual','owner',1,?)", (binding.project_id, event["actor"], stamp))
            db.execute("UPDATE tasks SET status='blocked',result=?,attempt=1,workspace=?,project_id=?,"
                       "binding_version=1,base_commit=? WHERE id=?",
                       (json.dumps(result), str(self.root), binding.project_id, binding.base_commit, ticket))
            db.execute("UPDATE tickets SET status='blocked' WHERE id=?", (ticket,))
            db.execute("UPDATE threads SET status='blocked' WHERE id=?", (received["thread_id"],))
            db.execute("UPDATE mandates SET permissions_json=? WHERE ticket_id=?",
                       (json.dumps(["workspace.read", "checks.run"]), ticket))
            db.execute("UPDATE evaluations SET plan_json=? WHERE trigger_id=(SELECT event_id FROM tasks WHERE id=?)",
                       (json.dumps(dict(requirements=state)), ticket))
            db.execute("INSERT INTO assignments(id,ticket_id,executor_type,worker_id,status,attempt_no,started_at,"
                       "heartbeat_at,created_at) VALUES('original',?,'direct_model','worker','blocked',1,?,?,?)",
                       (ticket, stamp, stamp, stamp))
            for kind, uri, digest in [("workspace-snapshot", meta["uri"], self.digest),
                                      ("execution-report", str(source), sha)]:
                db.execute("INSERT INTO artifacts(id,ticket_id,assignment_id,uri,sha256,kind,created_at) "
                           "VALUES(?,?,'original',?,?,?,?)", (kind, ticket, uri, digest, kind, stamp))

    def start(self, previous=""):
        job = SnapshotRecheck(self.app.delivery, self.ticket, self.digest)
        with patch("super_agent.application.recheck.threading.Thread.start"):
            job.start(previous)
        return job

    def execute(self, job, kind):
        gateway = Mock(model_name="verifier")
        decision, status = ("pass", "passed") if kind == "none" else ("revise", "failed")
        gateway.complete_text.side_effect = [json.dumps(dict(op="run", python=CODE)),
                                              json.dumps(finish(["AC01"], ["E1"], decision, status))]
        with patch("super_agent.application.recheck._baseline", return_value={}), \
                patch("super_agent.application.recheck.resolve_task_binding"), \
                patch("super_agent.model_management.gateway", return_value=gateway) as choose:
            with self.app.engine.execution_operation():
                status = job._run()
        self.assertEqual({c.args[1] for c in choose.call_args_list}, {"verifier"})
        self.executor.execute.assert_not_called()
        return status

    def test_block_then_recheck_is_fenced_and_stops_for_human(self):
        original = self.report.read_bytes()
        first = self.start()
        for key in ("", first.run_id):
            with self.assertRaises(UserError):
                self.start(key)
        self.client.run_command.return_value = FAIL
        self.assertEqual(self.execute(first, "product"), "blocked")
        second = self.start(first.run_id)
        self.client.run_command.return_value = PASS
        self.assertEqual(self.execute(second, "none"), "ready_for_review")
        self.assertEqual(self.report.read_bytes(), original)
        bundle = self.app.store.task(self.ticket)
        self.assertEqual(bundle["task"]["status"], "ready_for_review")
        self.assertEqual(bundle["task"]["attempt"], 1)
        self.assertEqual([a["status"] for a in bundle["assignments"]], ["blocked"])
        self.assertEqual(len(json.loads(bundle["task"]["result"])["rechecks"]), 2)
        self.assertEqual(json.loads(bundle["task"]["result"])["review_summary"]["preview"]["status"], "passed")
        visible = self.app.delivery.handle(self.ticket, {"action": "list", "digest": self.digest})
        self.assertEqual({f["name"] for f in visible["files"]}, set(self.files))
        with self.assertRaises(UserError):
            self.start(second.run_id)

    def test_blocked_step_replays_original_test_without_releasing_the_delivery(self):
        from super_agent.application import execution_book as book
        from tests.test_acceptance_contract import document
        data = document(False)
        data["cases"][0].pop("contract")
        data["steps"][0]["artifacts"] = ["page.html"]
        plan = book.normalize(data, 1, "request")
        identity = snapshot(self.files)
        report = json.loads(self.report.read_text(encoding="utf8"))
        code = ("import unittest\nclass Case(unittest.TestCase):\n"
                "    def test_read(self): self.assertEqual(open('page.html').read(), 'app')\n")
        original = dict(case_id="TC01", status="failed", snapshot_sha256=identity,
                        profile="python_unittest", repair_stop="protected_check", test_code=code)
        report.update(acceptance_plan=plan, stop_reason="case verification blocked", evaluator_review=None,
                      final_gate={"ok": False}, context_step_transitions=[dict(
                          evidence=dict(step_id="S01", task_id=self.ticket, case_results=[original],
                                        snapshot_sha256=identity), finalized=dict(step_id="S01", ok=False))])
        raw = json.dumps(report).encode()
        self.report.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        with self.app.store.tx() as db:
            db.execute("UPDATE artifacts SET sha256=? WHERE ticket_id=? AND kind='execution-report'", (sha, self.ticket))
            result = json.loads(db.execute("SELECT result FROM tasks WHERE id=?", (self.ticket,)).fetchone()["result"])
            result.update(sha256=sha, block_reason=report["stop_reason"])
            db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(result), self.ticket))
            state = dict(status="approved", plan=plan, reply="确认需求 " + requirements.label(plan))
            db.execute("UPDATE evaluations SET plan_json=? WHERE trigger_id=(SELECT event_id FROM tasks WHERE id=?)",
                       (json.dumps(dict(requirements=state)), self.ticket))
        prior = ""
        for _ in range(2):
            job = self.start(prior)
            with patch("super_agent.application.recheck._baseline", return_value={}), \
                    patch("super_agent.application.recheck.resolve_task_binding"), \
                    patch("super_agent.model_management.gateway") as choose:
                choose.return_value.model_name = "verifier"
                choose.return_value.complete_text.side_effect = [
                    json.dumps(dict(op="run", python=code)), json.dumps(finish(["TC01"], ["E1"]))]
                self.assertEqual(job._run(), "blocked")
                self.assertEqual(choose.return_value.complete_text.call_count, 2)
            prior = job.run_id
            task = self.app.store.task(self.ticket)["task"]
            stored = json.loads(task["result"])
            self.assertEqual((task["status"], task["attempt"]), ("blocked", 1))
            self.assertEqual(stored["block_reason"], result["block_reason"])
            self.assertEqual(stored["rechecks"][-1]["status"], "step_passed")
            self.assertEqual(self.report.read_bytes(), raw)
            self.assertIn(code, self.client.run_command.call_args.args[1][-1])
        self.assertEqual(len(stored["rechecks"]), 2)
        job = self.start(prior)
        finding = dict(case_id="TC01", failure_kind="product", contract_failure=True, status="failed",
                       actual="第 1 项未通过", test_code="private probe")
        failure = dict(plan=plan, step_id="S01", approved=False, status="step_failed",
                       checks=[finding, dict(case_id="TC02", status="failed", failure_kind="test_script",
                                             actual="private probe output", repair_stop="invalid_patch"),
                               dict(case_id="TC03", status="passed", repair_stop="uncertain")],
                       snapshot_sha256=identity)
        with patch("super_agent.application.recheck._baseline", return_value={}), \
                patch("super_agent.application.recheck.resolve_task_binding"), \
                patch("super_agent.application.recheck.replay_step", return_value=failure), \
                patch("super_agent.model_management.gateway"):
            self.assertEqual(job._run(), "blocked")
        latest = json.loads(self.app.store.task(self.ticket)["task"]["result"])["rechecks"][-1]
        self.assertEqual(latest["findings"], [
            dict(case_id="TC01", kind="product", reason="第 1 项未通过"),
            dict(case_id="TC02", kind="test_script", reason="验收脚本修复方案格式或校验未通过")])
        self.assertNotIn("private probe", json.dumps(latest))
        self.assertEqual(self.report.read_bytes(), raw)

    def test_tampered_report_and_revocation_fail_closed(self):
        original = self.report.read_bytes()
        self.report.write_bytes(original + b" ")
        with self.assertRaises(UserError):
            self.start()
        self.report.write_bytes(original)
        job = self.start()
        with self.app.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", ("a"*32,))
        job.run()
        self.assertEqual(self.app.store.task(self.ticket)["task"]["status"], "blocked")
        self.client.create_sandbox.assert_not_called()
        self.executor.execute.assert_not_called()

    def test_stale_run_cannot_publish_over_replacement(self):
        stale = self.start()
        with self.app.store.tx() as db:
            result = json.loads(db.execute("SELECT result FROM tasks WHERE id=?", (self.ticket,)).fetchone()["result"])
            result["rechecks"][-1]["heartbeat"] = "2020-01-01T00:00:00+00:00"
            db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(result), self.ticket))
        current = self.start(stale.run_id)
        stale.run()
        self.client.create_sandbox.assert_not_called()
        self.assertEqual(self.execute(current, "none"), "ready_for_review")
        history = json.loads(self.app.store.task(self.ticket)["task"]["result"])["rechecks"]
        self.assertEqual([r["status"] for r in history], ["interrupted", "approved"])

    def test_does_not_reuse_a_tampered_recheck_or_unapproved_plan(self):
        first = self.start()
        self.client.run_command.return_value = FAIL
        self.assertEqual(self.execute(first, "product"), "blocked")
        report = self.root / "rechecks" / (first.run_id + ".json")
        report.write_bytes(report.read_bytes() + b" ")
        second = self.start(first.run_id)
        with self.assertRaises(UserError):
            self.execute(second, "none")
        second._interrupt()
        with self.app.store.tx() as db:
            db.execute("UPDATE evaluations SET plan_json='{}'")
        with self.assertRaises(UserError):
            self.start(second.run_id)
        self.assertEqual(self.app.store.task(self.ticket)["task"]["status"], "blocked")
