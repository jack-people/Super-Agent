"""P2 automatic shadow comparison on the real direct_model call path (A01/A02)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402
import p2_interrupt_worker as worker  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402


def _config(repo: Path, *, management=True, log=True, shadow=True, restore=False) -> Config:
    return Config(
        repository="example/demo", allowed_actors=("local-user",),
        executor_mode="direct_model", evaluator_mode="model_gateway",
        workspace_root=str(repo), evaluator_provider="openai_compatible",
        evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="deepseek-v4-flash",
        executor_model="deepseek-v4-pro", evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        opensandbox_domain="http://127.0.0.1:8080", opensandbox_image="python:3.12-slim",
        opensandbox_network_policy="deny_all", opensandbox_timeout_seconds=120,
        step_delay=0, task_timeout=60,
        mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        executor_task_tokens=100000, executor_review_enabled=True, verifier_max_revisions=2,
        context_management_enabled=management, context_session_log_enabled=log,
        context_shadow_rebuild_enabled=shadow, context_restore_enabled=restore,
        context_takeover_enabled=True, workers=1,
    )


class P2ShadowSwitchTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-shadow-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _run(self, name: str, *, management=True, log=True, shadow=True, restore=False,
             tamper=False) -> dict:
        root = self.root / name
        root.mkdir(parents=True, exist_ok=True)
        repo = root / "repo"
        dm._init_git_repo(repo)
        config = _config(repo, management=management, log=log, shadow=shadow, restore=restore)
        app = Application(root / "state", config)
        sandbox = worker.PersistentWorkspaceSandbox(root / "sandbox")
        old = getattr(app.workers.executor, "client", None)
        app.workers.executor.client = sandbox
        if hasattr(old, "close"):
            old.close()
        try:
            with patch("super_agent.application.requirements.analyze", return_value=dm._draft()):
                request = worker._event("Update app.py so run() returns v2 and verify it", "p2-shadow")
                proposal = app.engine.receive(request)
                approval = proposal["clarification_prompt"].split("「")[-1].split("」")[0]
                created = app.engine.receive(dict(request, external_id="approve", text=approval))
            self.assertEqual(created["decision"], "accepted", created)
            task_id = str(created["task_id"])
            claimed = app.engine.claim("w-shadow")
            chat = worker.ScriptChat(worker._replies_write_then_text())
            app.workers.executor.chat_client = chat
            original = JITContextManager.save_progress_checkpoint

            def tampering(self_manager):
                result = original(self_manager)
                if tamper and result.get("ok") and not getattr(self_manager, "_p2_tampered", False):
                    self_manager._p2_tampered = True
                    import hashlib as _hashlib
                    checkpoint = app.context_store.get_checkpoint(task_id)
                    artifact = app.context_store.get_artifact(
                        checkpoint.history_ref, task_id=task_id, expected_project=checkpoint.project)
                    messages = json.loads(artifact["content"])
                    for message in messages:
                        if message.get("role") == "tool":
                            message["content"] = str(message.get("content")) + " tampered"
                    content = json.dumps(messages, ensure_ascii=False, sort_keys=True)
                    with app.context_store.tx() as db:
                        db.execute("UPDATE ctx_artifacts SET content=?, sha256=? WHERE artifact_id=?",
                                   (content, _hashlib.sha256(content.encode("utf-8")).hexdigest(),
                                    checkpoint.history_ref))
                return result

            with patch.object(JITContextManager, "save_progress_checkpoint", tampering), \
                    patch("super_agent.adapters.models.HttpJsonModelGateway.complete_text",
                          return_value=dm._verdict(dm._judgment(ref="file:app.py"))):
                app.workers.execute(claimed)
            report = worker._report(app, sandbox, task_id, chat)
            report["entry_kinds"] = {}
            if app.context_store is not None:
                with app.context_store.tx(write=False) as db:
                    entries = db.execute(
                        "SELECT kind,count(*) c FROM ctx_session_entries WHERE task_id=? GROUP BY kind",
                        (task_id,)).fetchall()
                report["entry_kinds"] = {row["kind"]: row["c"] for row in entries}
            return report
        finally:
            app.close()

    def test_a01_management_off_preserves_original_path(self):
        report = self._run("off", management=False, log=False, shadow=False)
        self.assertEqual(report["status"], "ready_for_review", report["execute_error"])
        self.assertEqual(report["request_count"], 2)
        self.assertIsNone(report["shadow"])
        self.assertEqual(report["entry_kinds"], {})
        self.assertEqual(report["outbox_statuses"], ["ready_for_review"])
        self.assertEqual(report["uploads_new_content"], 1)

    def test_a01_log_off_reports_disabled_shadow_without_claiming_recovery(self):
        report = self._run("nolog", management=True, log=False, shadow=True)
        self.assertEqual(report["status"], "ready_for_review", report["execute_error"])
        self.assertEqual(report["request_count"], 2)
        shadow = report["shadow"]
        self.assertEqual(shadow["main_requests"], 2)
        self.assertEqual(shadow["compared"], 0)
        self.assertEqual(shadow["disabled_reasons"], {"session_log_disabled": 2})
        self.assertEqual(report["entry_kinds"], {})

    def test_a02_log_on_shadow_off_records_only(self):
        report = self._run("noshadow", management=True, log=True, shadow=False)
        self.assertEqual(report["status"], "ready_for_review", report["execute_error"])
        shadow = report["shadow"]
        self.assertEqual(shadow["main_requests"], 2)
        self.assertEqual(shadow["compared"], 0)
        self.assertEqual(shadow["disabled_reasons"], {"shadow_disabled": 2})
        self.assertGreater(report["entry_kinds"].get("tool_result", 0), 0)
        self.assertNotIn("shadow_compare", report["entry_kinds"])

    def test_a02_automatic_shadow_counts_match_client_requests(self):
        report = self._run("shadow", management=True, log=True, shadow=True)
        self.assertEqual(report["status"], "ready_for_review", report["execute_error"])
        self.assertEqual(report["request_count"], 2)
        shadow = report["shadow"]
        self.assertEqual(shadow["main_requests"], 2)
        self.assertEqual(shadow["skipped_no_checkpoint"], 1)
        self.assertEqual(shadow["compared"], 1)
        self.assertEqual(shadow["matched"], 1)
        self.assertEqual(shadow["diff"], 0)
        self.assertEqual(shadow["uncomparable"], 0)
        self.assertEqual(shadow["errors"], 0)
        # Denominator independently recomputable from client-observed main requests.
        self.assertEqual(shadow["main_requests"],
                         shadow["compared"] + shadow["skipped_no_checkpoint"]
                         + sum(shadow["disabled_reasons"].values()))
        self.assertEqual(shadow["compared"],
                         shadow["matched"] + shadow["diff"] + shadow["uncomparable"]
                         + shadow["errors"])
        self.assertEqual(len(shadow["requests"]), 2)
        self.assertEqual(report["entry_kinds"].get("shadow_compare"), 1)
        self.assertEqual(report["uploads_new_content"], 1)
        self.assertEqual(report["outbox_statuses"], ["ready_for_review"])
        # Shadow switch adds no model call, tool action or budget charge.
        base = self._run("shadow_base", management=True, log=True, shadow=False)
        self.assertEqual(report["request_count"], base["request_count"])
        self.assertEqual(report["request_digests"], base["request_digests"])
        self.assertEqual(report["budget"], base["budget"])
        self.assertEqual(report["report_tool_calls"], base["report_tool_calls"])

    def test_a02_restore_switch_stays_off_on_normal_run_and_diff_only_reports(self):
        normal = self._run("restore_on", management=True, log=True, shadow=True, restore=True)
        self.assertEqual(normal["status"], "ready_for_review", normal["execute_error"])
        self.assertEqual(normal["restore"]["enabled"], True)
        self.assertEqual(normal["restore"]["status"], "not_needed")
        self.assertEqual(normal["request_count"], 2)
        self.assertEqual(normal["budget"], self._run("restore_cmp", management=True, log=True,
                                                    shadow=True)["budget"])
        tampered = self._run("tampered", management=True, log=True, shadow=True, tamper=True)
        self.assertEqual(tampered["status"], "ready_for_review", tampered["execute_error"])
        shadow = tampered["shadow"]
        self.assertEqual(shadow["diff"], 1)
        self.assertEqual(shadow["matched"], 0)
        self.assertEqual(shadow["compared"], 1)
        diff = [item for item in shadow["requests"] if item["status"] == "diff"][0]
        self.assertTrue(any("content" in d["path"] for d in diff["differences"]))
        # The main workflow still used the live request and delivered the correct result.
        self.assertEqual(tampered["worktree_app"], worker.NEW_CONTENT)
        self.assertEqual(tampered["uploads_new_content"], 1)
        self.assertEqual(tampered["outbox_statuses"], ["ready_for_review"])


if __name__ == "__main__":
    unittest.main()
