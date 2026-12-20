"""P2-5: same-machine crash/restart breakpoints through the real execution chain.

Every scenario runs a fault-free control and an isolated crashed subprocess,
then starts a clean process on the same durable state. The restarted worker
must use the normal claim/finish path; no live messages are passed between
processes. All roots are temporary and removed strictly.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
import p2_interrupt_worker as worker  # noqa: E402
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

WORKER = HERE / "p2_interrupt_worker.py"


def _env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONUTF8"] = "1"
    for key in list(result):
        if "proxy" in key.lower():
            result.pop(key)
    return result


class BreakpointBase(unittest.TestCase):
    def setUp(self):
        self._tmp = short_temporary_directory("sa-p2-breakpoint-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        cleanup_temporary_directory(self._tmp)

    def run_mode(self, root: Path, mode: str, breakpoint: str, *, restore: int = 0,
                 action: str = "", review: int = 1) -> dict:
        command = [sys.executable, "-B", str(WORKER), "--root", str(root),
                   "--mode", mode, "--breakpoint", breakpoint,
                   "--restore", str(restore), "--review", str(review)]
        if action:
            command += ["--action", action]
        proc = subprocess.run(command, cwd=str(ROOT), env=_env(), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(proc.returncode, 0, f"{mode}/{action}: {proc.stderr[-2000:]}")
        name = "action.json" if mode == "action" else "report.json"
        return json.loads((root / name).read_text(encoding="utf-8"))

    def crash(self, root: Path, breakpoint: str, *, restore: int = 1,
              review: int = 1) -> dict:
        ready = root / "ready.json"
        proc = subprocess.Popen(
            [sys.executable, "-B", str(WORKER), "--root", str(root), "--mode", "crash",
             "--breakpoint", breakpoint, "--restore", str(restore), "--review", str(review)],
            cwd=str(ROOT), env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace")
        try:
            waited = 0.0
            while not ready.exists() and proc.poll() is None and waited < 90:
                time.sleep(0.1)
                waited += 0.1
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"crash process exited early: {err[-2000:]}\n{out[-800:]}")
            self.assertTrue(ready.exists(), "crash breakpoint never signalled ready")
            info = json.loads(ready.read_text(encoding="utf-8"))
            proc.kill()
            proc.wait(timeout=15)
            return info
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def tamper(self, root: Path, kind: str, breakpoint: str = "after_read_checkpoint") -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(WORKER), "--root", str(root), "--mode", "tamper",
             "--breakpoint", breakpoint, "--restore", "1", "--tamper", kind],
            cwd=str(ROOT), env=_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, f"tamper {kind}: {proc.stderr[-1500:]}")

    def drill(self, breakpoint: str, *, restore: int = 1, review: int = 1,
              actions: tuple[str, ...] = ()) -> tuple[dict, dict]:
        base = self.root / breakpoint
        control = self.run_mode(base / "ctrl", "control", breakpoint, review=review)
        running = base / "run"
        self.crash(running, breakpoint, restore=restore, review=review)
        for action in actions:
            self.run_mode(running, "action", breakpoint, action=action, review=review)
        restarted = self.run_mode(running, "restart", breakpoint, restore=restore, review=review)
        return control, restarted

    @staticmethod
    def digest(report: dict, index: int = 0) -> str:
        items = report.get("request_digests") or []
        return items[index] if len(items) > index else ""


class ContextCheckpointBreakpoints(BreakpointBase):
    def test_checkpoint_saved_next_round_not_sent_matches_control(self):
        control, restarted = self.drill("after_checkpoint")
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["restore"]["status"], "restored")
        self.assertEqual(restarted["request_count"], 1)
        self.assertEqual(self.digest(restarted), self.digest(control, 1))
        self.assertEqual(restarted["worktree_app"], control["worktree_app"])
        self.assertEqual(restarted["uploads_new_content"], 1)
        self.assertEqual(restarted["outbox_statuses"], ["ready_for_review"])
        self.assertEqual(restarted["budget_ledger"]["pending"], 0)

    def test_request_sent_reply_not_persisted_blocks_without_new_request(self):
        _, restarted = self.drill("after_request")
        self.assertIn("context_resume_blocked[restore_unsettled_request]",
                      restarted["execute_error"])
        self.assertEqual(restarted["request_count"], 0)
        self.assertEqual(restarted["report_tool_calls"], None)
        # The crash had already reserved two requests before the kill; a blocked
        # restart must not add a third charge or settle the old reservation.
        self.assertEqual(restarted["budget_ledger"]["charges"], 2)
        self.assertIsNone(restarted["budget"], "blocked restart has no execution report")

    def test_intent_written_action_not_executed_verifies_before_continue(self):
        _, restarted = self.drill("intent_pending")
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["restore"]["status"], "no_checkpoint")
        self.assertEqual(restarted["restore"]["fallback"], "fresh_start_after_verification")
        intents = restarted["intents"]
        self.assertTrue(any(item.get("tool") == "write_file" and item.get("applied") is True
                            for item in intents), intents)
        self.assertEqual(restarted["uploads_new_content"], 1)

    def test_confirm_not_persisted_rechecks_and_finishes_once(self):
        _, restarted = self.drill("confirm_pending")
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["uploads_new_content"], 1)
        self.assertEqual(restarted["outbox_statuses"], ["ready_for_review"])

    def test_partial_tool_group_preserves_confirmed_result(self):
        _, restarted = self.drill("partial_tool_group")
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["uploads_new_content"], 1)
        self.assertEqual(restarted["budget_ledger"]["pending"], 0)

    def test_partial_after_checkpoint_missing_result_blocks(self):
        _, restarted = self.drill("partial_after_checkpoint")
        self.assertIn("restore_missing_tool_result", restarted["execute_error"])
        self.assertEqual(restarted["request_count"], 0)
        self.assertEqual(restarted["outbox_statuses"], [])

    def test_read_checkpoint_keeps_first_rebuilt_request(self):
        control, restarted = self.drill("after_read_checkpoint")
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["restore"]["status"], "restored")
        self.assertEqual(self.digest(restarted), self.digest(control, 1))
        self.assertEqual(restarted["worktree_app"], control["worktree_app"])
        self.assertEqual(restarted["instruction_cursor"], control["instruction_cursor"])


class UserInterventionBreakpoints(BreakpointBase):
    def test_crash_gap_readonly_amendment_takes_precedence(self):
        _, restarted = self.drill("after_read_checkpoint", review=0,
                                 actions=("amend_readonly",))
        self.assertTrue(restarted["context_state"]["readonly"], restarted["context_state"])
        instructions = restarted["instructions"]
        self.assertEqual([item["text"] for item in instructions if item["applied"]],
                         ["Update app.py so run() returns v2 and verify it",
                          "补充：改为只读，只分析，不再修改"])
        self.assertEqual(restarted["intents"], [], restarted["intents"])
        self.assertEqual(restarted["uploads_new_content"], 0)
        self.assertEqual(restarted["worktree_app"], "def run():\n    return 'v1'\n")

    def test_crash_gap_supplement_applied_once(self):
        _, restarted = self.drill("after_read_checkpoint", review=0,
                                 actions=("supplement",))
        texts = [item["text"] for item in restarted["instructions"] if item["applied"]]
        self.assertEqual(texts.count("补充：修改后必须保留 run() 名称"), 1, texts)
        self.assertIn("补充：修改后必须保留 run() 名称",
                      restarted["context_state"]["constraints"])
        self.assertFalse(restarted["context_state"]["readonly"])
        intent = [item for item in restarted["intents"] if item.get("tool") == "write_file"]
        self.assertEqual(len(intent), 1, restarted["intents"])
        self.assertTrue(intent[0]["applied"])

    def test_inflight_readonly_preempts_old_write_call(self):
        _, restarted = self.drill("inflight_readonly")
        self.assertEqual(restarted["status"], "blocked")
        self.assertEqual(restarted["error"], "补充需求须重新确认。")
        self.assertTrue(restarted["context_state"]["readonly"])
        texts = [item["text"] for item in restarted["instructions"] if item["applied"]]
        self.assertEqual(texts.count("补充：改为只读，只分析，不再修改"), 1, texts)
        self.assertEqual(restarted["intents"], [], restarted["intents"])
        self.assertEqual(restarted["uploads_new_content"], 0)

    def test_pause_during_crash_never_auto_executes(self):
        _, restarted = self.drill("pause_resume",
                                 actions=("pause", "recover", "resume"))
        self.assertEqual(restarted["claimable"], False)
        self.assertEqual(restarted["request_count"], 0)
        self.assertEqual(restarted["uploads_new_content"], 0)
        self.assertEqual(restarted["task_error"], "暂停期间服务中断，未确认的执行结果不会标为成功。")

    def test_cancel_during_crash_is_not_revived(self):
        _, restarted = self.drill("cancel_after_crash", actions=("cancel", "recover"))
        self.assertEqual(restarted["claimable"], False)
        self.assertEqual(restarted["task_status"], "cancelled")
        self.assertEqual(restarted["request_count"], 0)
        self.assertEqual(restarted["uploads_new_content"], 0)

    def test_amendment_while_paused_requires_resume_and_confirmation(self):
        base = self.root / "pause_amendment"
        self.crash(base / "run", "after_read_checkpoint")
        self.run_mode(base / "run", "action", "after_read_checkpoint", action="pause")
        first = self.run_mode(base / "run", "action", "after_read_checkpoint",
                              action="amend_readonly")
        self.assertEqual(first["result"]["decision"], "clarify")
        self.assertIsNone(first["result"]["task_id"])
        self.run_mode(base / "run", "action", "after_read_checkpoint", action="recover")
        second = self.run_mode(base / "run", "action", "after_read_checkpoint",
                               action="amend_readonly")
        self.assertEqual(second["result"]["decision"], "clarify")


class DurableStateFailureBreakpoints(BreakpointBase):
    def _tampered_restart(self, kind: str) -> dict:
        root = self.root / kind
        self.crash(root / "run", "after_read_checkpoint", restore=1)
        self.tamper(root / "run", kind)
        return self.run_mode(root / "run", "restart", "after_read_checkpoint", restore=1)

    def test_corrupt_log_refuses_restore_without_model_request(self):
        report = self._tampered_restart("corrupt_log")
        self.assertIn("restore_checkpoint_has_no_session_cursor", report["execute_error"])
        self.assertEqual(report["request_count"], 0)
        self.assertEqual(report["report_tool_calls"], None)

    def test_corrupt_artifact_refuses_restore_without_model_request(self):
        report = self._tampered_restart("artifact_corrupt")
        self.assertIn("restore_artifact_corrupt", report["execute_error"])
        self.assertEqual(report["request_count"], 0)

    def test_expired_reference_refuses_restore_without_model_request(self):
        report = self._tampered_restart("expired_ref")
        self.assertIn("restore_sensitive_payload_not_replayable", report["execute_error"])
        self.assertEqual(report["request_count"], 0)

    def test_project_mismatch_refuses_restore_without_model_request(self):
        report = self._tampered_restart("project_mismatch")
        self.assertIn("restore_project_mismatch", report["execute_error"])
        self.assertEqual(report["request_count"], 0)
        self.assertEqual(report["restore_diagnostic"]["status"], "unauthorized")


class RestoreSwitchBreakpoints(BreakpointBase):
    def test_restore_off_stops_new_restore_but_keeps_verification(self):
        control, restarted = self.drill("after_checkpoint", restore=0)
        self.assertEqual(restarted["restore"]["enabled"], False)
        self.assertEqual(restarted["restore"]["status"], "not_needed")
        self.assertTrue(restarted["restore"]["history_reset"])
        self.assertEqual(restarted["status"], "ready_for_review", restarted["error"])
        self.assertEqual(restarted["worktree_app"], control["worktree_app"])

        _, fresh_retry = self.drill("after_request", restore=0)
        self.assertEqual(fresh_retry["restore"]["enabled"], False)
        self.assertEqual(fresh_retry["restore"]["status"], "not_needed")
        self.assertTrue(fresh_retry["restore"]["history_reset"])
        # Restore is off, so the fresh attempt re-runs the script; the already
        # confirmed write is not repeated and the old reservation stays pending.
        self.assertEqual(fresh_retry["uploads_new_content"], 1)
        self.assertEqual(fresh_retry["budget"]["unconfirmed_requests"], 1)
        self.assertGreaterEqual(fresh_retry["budget_ledger"]["pending"], 1)


if __name__ == "__main__":
    unittest.main()
