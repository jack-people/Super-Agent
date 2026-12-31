"""Step repair accounting, durable feedback and expiry of repair authority."""
import json
import time
import unittest
from unittest.mock import Mock

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.governance.boundary import BUDGET
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.step_recovery import StepRecovery
from super_agent.runtime.model_worker import run_tool_loop
from super_agent.runtime.worker_budget import BudgetExceeded
from tests.test_execution_book_context import case_results, complete_step, make_v2_context


BASE = [{"role": "system", "content": "rules"}, {"role": "user", "content": "work"}]
MISSING = dict(ok=False, status="not_verified", reason_code="ARTIFACT_REFS_MISSING",
               reason="missing artifact refs: README.md", step_id="S01")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.settings = ContextSettings(enabled=True, executor_max_steps=3, session_log_enabled=True,
                                        shadow_rebuild_enabled=True, restore_enabled=True)
        self.manager, self.store, _ = make_v2_context(self, settings=self.settings)

    def loop(self, client, **options):
        return run_tool_loop(client=client, system_prompt="rules", user_prompt="work",
                             context_manager=self.manager, tools=[], execute_tool=Mock(),
                             deadline=time.monotonic()+30, **options)

    def test_checkpoint_preserves_allowance_and_feedback_then_releases_normal_calls(self):
        manager = self.manager
        manager.before_request(BASE, [], 1)
        manager.calls_used = 2
        repair = manager.builder.step_recovery
        repair.limit = 3
        self.assertTrue(repair.begin(MISSING, manager.state))
        repair.used = 1
        self.assertTrue(manager.save_progress_checkpoint()["ok"])
        saved = json.loads(self.store.get_checkpoint(manager.task_id).pressure_json)
        resumed = JITContextManager(self.store, self.settings, task_id=manager.task_id, project="repo", owner="w1")
        resumed.seed_pressure(saved)
        self.assertEqual(resumed.calls_used, 2)
        request = resumed.before_request(BASE, [], 3)
        state = json.loads(request.messages[1]["content"].split("\n", 1)[1])
        self.assertTrue(state["step_repair"]["active"])
        self.assertEqual(state["max_calls_left_including_this"], 2)
        self.assertIn("README.md", str(request.messages))
        resumed.calls_used = 3
        resumed.builder.step_recovery.used += 1
        self.assertTrue(complete_step(resumed, "S01", "sha", ["TC01"])["ok"])
        after = json.loads(self.store.get_checkpoint(manager.task_id).pressure_json)
        self.assertFalse(after["step_recovery"]["step_id"])
        self.assertEqual(after["step_recovery"]["used"], 2)
        next_request = resumed.before_request(BASE, [], 4)
        state = json.loads(next_request.messages[1]["content"].split("\n", 1)[1])
        self.assertEqual(state["current_step"]["id"], "S02")
        self.assertEqual(state["max_calls_left_including_this"], 2)
        self.assertEqual(state["step_repair"]["calls_left"], 1)
        self.assertFalse(state["step_repair"]["active"])
        self.assertNotIn("missing artifact refs", str(next_request.messages))

    def test_implicit_pass_moves_to_next_step_without_debiting_development_for_repair(self):
        client = Mock()
        client.complete.return_value = {"content": "submit", "tool_calls": []}
        def gate():
            if client.complete.call_count == 1:
                return dict(ok=False, step_result=MISSING, reason_code="NOT_FINISHED")
            step = self.manager.state.current_step
            result = complete_step(self.manager, step["id"], "sha", step["case_ids"])
            self.assertTrue(result["ok"], result)
            return dict(ok=result["finished"], step_result=result, reason_code="NOT_FINISHED")

        result = self.loop(client, max_steps=3, step_repair_calls=2, final_gate=gate)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["steps"], result["step_repair_calls"]), (4, 1))
        states = [json.loads(call.args[0][1]["content"].split("\n", 1)[1])
                  for call in client.complete.call_args_list]
        self.assertEqual([s["max_calls_left_including_this"] for s in states], [3, 2, 2, 1])
        self.assertEqual([s["step_repair"]["active"] for s in states], [False, True, False, False])

    def test_no_extra_calls_on_block_disabled_or_cancelled(self):
        for code, limit, cancel in (("VERIFIER_BLOCKED", 2, False), ("ARTIFACT_REFS_MISSING", 0, False),
                                    ("ARTIFACT_REFS_MISSING", 2, True)):
            with self.subTest(code=code, limit=limit, cancel=cancel):
                client = Mock()
                client.complete.return_value = {"content": "submit", "tool_calls": []}
                gate = Mock(return_value=dict(ok=False, step_result=dict(MISSING, reason_code=code)))
                result = self.loop(client, max_steps=1, step_repair_calls=limit, final_gate=gate,
                                   cancelled=lambda: cancel and gate.called)
                self.assertEqual(result["status"], "cancelled" if cancel else "blocked")
                client.complete.assert_called_once()
                self.assertEqual(result["step_repair_calls"], 0)

    def test_token_limit_still_stops_the_repair(self):
        client = Mock()
        client.complete.side_effect = [{"content": "submit"}, BudgetExceeded("task_tokens")]
        result = self.loop(client, max_steps=1, step_repair_calls=2,
                           final_gate=lambda: dict(ok=False, step_result=MISSING))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["error"], "task_tokens")
        self.assertEqual(client.complete.call_count, 2)

    def test_resume_counts_only_new_calls_and_does_not_increase_saved_allowance(self):
        self.manager.calls_used = 4
        repair = self.manager.builder.step_recovery
        repair.limit = 2
        repair.used = 1
        self.assertTrue(repair.begin(MISSING, self.manager.state))
        client = Mock()
        client.complete.return_value = {"content": "submit", "tool_calls": []}
        result = self.loop(client, max_steps=3, initial_messages=BASE, step_repair_calls=6,
                           final_gate=lambda: dict(ok=False, step_result=MISSING))
        self.assertEqual(result["error"], "step_repair_exhausted")
        self.assertEqual(result["step_recovery"]["limit"], 2)
        self.assertEqual(result["step_recovery"]["used"], 2)
        self.assertEqual((result["steps"], result["step_repair_calls"]), (1, 1))
        client.complete.assert_called_once()

    def test_changed_instruction_revokes_active_repair_before_sending_request(self):
        self.manager.calls_used = 3
        repair = self.manager.builder.step_recovery
        repair.limit = 3
        self.assertTrue(repair.begin(MISSING, self.manager.state))
        self.manager.append_instruction(event_id="readonly", text="只读，不再修改", author="router")
        client = Mock()
        result = self.loop(client, max_steps=3, initial_messages=BASE, step_repair_calls=3)
        client.complete.assert_not_called()
        self.assertFalse(result["step_recovery"]["step_id"])
        self.assertEqual(result["step_repair_calls"], 0)

    def test_sandbox_unavailable_is_not_reported_as_missing_case_evidence(self):
        state = self.manager.state
        self.assertTrue(self.manager.step_complete(step_id="S01", revision=state.revision,
                                                  artifact_refs=[], pending_checks=[])["ok"])
        result = self.manager.finalize_step(verification=dict(reason_code="SANDBOX_UNREADABLE",
                                                             source="trusted_check_runner"), snapshot_sha256="")
        self.assertEqual(result["reason_code"], "SANDBOX_UNREADABLE")
        self.assertFalse(StepRecovery(limit=6).begin(result, self.manager.state))

    def test_only_confirmed_check_failures_grant_repairs(self):
        for status, code in (("error", "CHECK_ERROR"), ("not_verified", "CHECK_MISSING"),
                             ("timeout", "CHECK_TIMEOUT"), ("failed", "CHECK_FAILED")):
            with self.subTest(status=status):
                state = self.manager.state
                self.assertTrue(self.manager.step_complete(step_id="S01", revision=state.revision,
                                                          artifact_refs=[], pending_checks=["compile"])["ok"])
                evidence = dict(case_results=case_results(state.workflow["plan"], ["TC01"], "sha"),
                                checks=[dict(profile="compile", status=status, snapshot_sha256="sha")])
                result = self.manager.finalize_step(verification=evidence, snapshot_sha256="sha")
                self.assertEqual(result["reason_code"], code)
                self.assertIn("compile", result["reason"])
                self.assertEqual(StepRecovery(limit=6).begin(result, self.manager.state), status == "failed")

    def test_budget_settings_and_invalid_checkpoint(self):
        self.assertIn("executor_step_repair_calls", BUDGET)
        self.assertEqual(Config().executor_step_repair_calls, 6)
        for invalid in (True, -1, 25, "6"):
            with self.assertRaises(UserError):
                Config(executor_step_repair_calls=invalid)
        with self.assertRaises(ValueError):
            StepRecovery.restore(dict(used=3, limit=6), calls_used=2)
        with self.assertRaises(ValueError):
            StepRecovery.restore(dict(limit=6, step_id="S01", reason_code="VERIFIER_BLOCKED",
                                      instruction_version=1), calls_used=2)
        self.assertEqual(StepRecovery.restore(None, 2).remaining(3, 2), 1)
