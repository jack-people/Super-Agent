"""P2 A06/A11: 50-round long task, round-35 interruption, restore and cross-step pins.

Runs the real direct-model executor with a scripted model and a persistent
workspace sandbox.  The interrupted halves run in isolated OS subprocesses with
their own temporary state directories; the parent kills them at ready.json and
restarts a clean process on the same state.  No real service, database or model
is touched.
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
sys.path.insert(0, str(HERE))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402
import p2_long_task_worker as long_worker  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402

from super_agent.runtime.context.config import ContextSettings  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.storage import ContextStore  # noqa: E402

WORKER = HERE / "p2_long_task_worker.py"


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    for name in list(env):
        if "proxy" in name.lower():
            env.pop(name, None)
    return env


class LongTaskDrillTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-long-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _spawn(self, root: Path, mode: str, restore: int, line_ending: str = "crlf"):
        return subprocess.Popen(
            [sys.executable, "-B", str(WORKER), "--root", str(root), "--mode", mode,
             "--breakpoint", "long_round_35", "--restore", str(restore),
             "--line-ending", line_ending],
            cwd=str(HERE.parent), env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )

    def _run_mode(self, root: Path, mode: str, restore: int, timeout: float = 180.0,
                  line_ending: str = "crlf") -> dict:
        proc = self._spawn(root, mode, restore, line_ending)
        try:
            out, err = proc.communicate(timeout=timeout)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.assertEqual(proc.returncode, 0, f"{mode} failed: {err[-2000:]}\n{out[-1000:]}")
        return json.loads((root / "report.json").read_text(encoding="utf-8"))

    def _crash_at_round_35(self, root: Path, restore: int, line_ending: str = "crlf") -> dict:
        ready = root / "ready.json"
        proc = self._spawn(root, "crash", restore, line_ending)
        try:
            deadline = 120.0
            waited = 0.0
            while not ready.exists() and proc.poll() is None and waited < deadline:
                time.sleep(0.1)
                waited += 0.1
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"crash child exited before ready: {err[-2000:]}\n{out[-1000:]}")
            self.assertTrue(ready.exists(), "ready.json missing for round-35 crash")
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

    def _assert_scenario(self, root: Path, line_ending: str) -> None:
        """One self-contained scenario: control vs crash/restore on the same input.

        LF and CRLF are both first-class scenarios.  Each compares its own
        control and restored runs byte-for-byte; the two scenarios are not
        required to agree with each other.
        """
        control = self._run_mode(root / "control", "control", 0, line_ending=line_ending)
        # --- control: 50 deterministic rounds, compression, retrieval and pin ---
        self.assertEqual(control["task_status"], "ready_for_review", control.get("execute_error"))
        self.assertEqual(control["main_requests"], 50)
        self.assertLessEqual(control["steps"], 100)
        self.assertEqual(control["tool_calls"], 49)
        shadow = control["shadow"]
        self.assertEqual(shadow["main_requests"], 50)
        self.assertEqual(shadow["compared"], 49)
        self.assertEqual(shadow["matched"], 49)
        self.assertEqual(shadow["diff"], 0)
        self.assertEqual(shadow["uncomparable"], 0)
        self.assertEqual(shadow["errors"], 0)
        self.assertEqual(shadow["skipped_no_checkpoint"], 1)
        self.assertGreaterEqual(control["compressed_turns"], 1)
        self.assertGreaterEqual(control["compress_calls"], 1)
        self.assertEqual(control["retrieval_calls"], 2)
        self.assertEqual(control["retrieval_ok"], 2)
        self.assertEqual(control["pin_calls"], 1)
        self.assertEqual(control["pin_ok"], 1)
        self.assertLessEqual(control["peak_final_request_tokens"], long_worker.TARGET_TOKENS)
        self.assertEqual(control["instruction_cursor"], 2)
        self.assertEqual(control["delivery_count"], 1)
        self.assertEqual(control["uploads_new_content"], 1)
        self.assertEqual(control["uploads_notes"], 4)
        self.assertEqual(control["worktree_app"], long_worker.NEW_CONTENT)
        self.assertEqual(control["worktree_app_sha256"], long_worker.base.NEW_CONTENT_SHA)
        self.assertEqual(control["budget"]["unconfirmed_requests"], 0)
        self.assertEqual(len(control["request_digests"]), 50)

        # --- interrupted at the checkpoint after round 34; clean process restores ---
        run = root / "restore"
        info = self._crash_at_round_35(run, 1, line_ending)
        self.assertEqual(info["main_requests"], 34)
        restored = self._run_mode(run, "restart", 1, line_ending=line_ending)
        self.assertEqual(restored["task_status"], "ready_for_review",
                         restored.get("execute_error") or restored.get("task_error"))
        restore = restored["restore"]
        self.assertTrue(restore["enabled"])
        self.assertEqual(restore["status"], "restored")
        self.assertTrue(restore["restore_allowed"])
        self.assertEqual(restore["entries_read"], 0)
        self.assertGreater(restore["history_count"], 0)
        # First request after restart equals the fault-free round-35 request.
        self.assertEqual(restored["first_request_digest"], control["request_digests"][34])
        self.assertEqual(restored["main_requests"], 16)
        self.assertEqual(restored["tool_calls"], 15)
        shadow = restored["shadow"]
        self.assertEqual(shadow["compared"], 16)
        self.assertEqual(shadow["matched"], 16)
        self.assertEqual(shadow["diff"], 0)
        self.assertEqual(shadow["errors"], 0)
        # Final artifacts, delivery, cursor and budget are equivalent; the restored
        # attempt reuses checkpointed review decisions instead of paying for them again.
        self.assertEqual(restored["worktree_app"], control["worktree_app"])
        self.assertEqual(restored["worktree_app_sha256"], control["worktree_app_sha256"])
        self.assertEqual(restored["delivery_count"], 1)
        self.assertEqual(restored["uploads_new_content"], 1)
        self.assertEqual(restored["instruction_cursor"], control["instruction_cursor"])
        self.assertEqual(restored["budget"]["unconfirmed_requests"], 0)
        self.assertLessEqual(restored["budget"]["task_tokens"], control["budget"]["task_tokens"])
        self.assertGreater(restored["budget"]["task_tokens"], 0)
        self.assertEqual(restored["request_digests"],
                         control["request_digests"][34:])

        # --- restore switch off: explicit fresh boundary, no stale history ---
        run_off = root / "restore_off"
        self._crash_at_round_35(run_off, 0, line_ending)
        fresh = self._run_mode(run_off, "restart", 0, line_ending=line_ending)
        self.assertEqual(fresh["task_status"], "ready_for_review",
                         fresh.get("execute_error") or fresh.get("task_error"))
        self.assertFalse(fresh["restore"]["enabled"])
        self.assertEqual(fresh["restore"]["status"], "not_needed")
        self.assertTrue(fresh["restore"]["history_reset"])
        self.assertEqual(fresh["main_requests"], 50)
        self.assertEqual(fresh["shadow"]["diff"], 0)
        self.assertEqual(fresh["shadow"]["uncomparable_reasons"], {"reset_checkpoint": 1})
        self.assertEqual(fresh["worktree_app"], control["worktree_app"])
        self.assertEqual(fresh["delivery_count"], 1)
        self.assertEqual(fresh["uploads_new_content"], 1)
        self.assertEqual(fresh["instruction_cursor"], control["instruction_cursor"])
        self.assertEqual(fresh["budget"]["unconfirmed_requests"], 0)
        self.assertGreater(fresh["budget"]["task_tokens"], control["budget"]["task_tokens"])

    def test_a06_a11_long_task_control_and_round_35_restore_crlf(self):
        self._assert_scenario(self.root / "crlf", "crlf")

    def test_a06_a11_long_task_control_and_round_35_restore_lf(self):
        self._assert_scenario(self.root / "lf", "lf")


class CrossStepPinTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-pin-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)
        self.store = ContextStore.sqlite(self.root / "context.sqlite")
        self.addCleanup(self.store.close)
        self.settings = ContextSettings(target_tokens=8000, soft_limit_tokens=6000,
                                        reserve_tokens=256, tool_preview_chars=400,
                                        session_log_enabled=True, shadow_rebuild_enabled=True)
        self.manager = JITContextManager(self.store, self.settings, task_id="T-pin",
                                         project="repo", owner="w-pin")
        self.manager.start_task(
            task_id="T-pin", goal="multi-step pin", constraints=["keep evidence"],
            acceptance=["done"], user_prompt="inspect then patch", instruction_event_id="e-pin",
            milestones=[
                {"id": "S1", "objective": "inspect", "requires": [], "status": "in_progress"},
                {"id": "S2", "objective": "patch", "requires": [], "status": "pending"},
                {"id": "S3", "objective": "report", "requires": [], "status": "pending"},
            ],
            first_step={"id": "S1", "objective": "inspect", "requires": [], "checks": []},
        )

    def _advance(self, step_id: str) -> None:
        def mutate(state) -> None:
            for item in state.milestones:
                if item.get("id") == "S1":
                    item["status"] = "completed"
                elif item.get("id") == "S2" and step_id in ("S2", "S3"):
                    item["status"] = "completed" if step_id == "S3" else "in_progress"
                elif item.get("id") == "S3" and step_id == "S3":
                    item["status"] = "in_progress"
            state.current_step = {"id": step_id, "objective": step_id, "requires": [], "checks": []}

        result = self.manager.mutate(mutate)
        self.assertTrue(result.get("ok"), result)

    def _request(self) -> list[dict]:
        base = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        assembly = self.manager.before_request(base, [], 1)
        return assembly.messages

    def test_a06_cross_step_pin_is_resident_through_expiry_and_restore(self):
        body = json.dumps({"ok": True, "path": "data.txt", "content": "PIN_EVIDENCE_LINE"})
        self.manager.record_assistant_reply(
            "", [{"id": "c1", "name": "read_file",
                  "arguments": json.dumps({"path": "data.txt"})}], step_id="S1")
        info = self.manager.record_tool(call_id="c1", name="read_file", args={"path": "data.txt"},
                                        result=body, step_id="S1")["info_id"]
        pinned = self.manager.memory.pin("T-pin", info, expires_step="S2",
                                         reason="needed until patch completes", step_id="S1")
        self.assertTrue(pinned.get("ok"), pinned)

        first = self._request()
        self.assertTrue(any("PIN_EVIDENCE_LINE" in str(m.get("content")) for m in first))
        self.assertIn(info, [pin["info_id"] for pin in self.store.pins("T-pin", status="active")])

        self._advance("S2")
        second = self._request()
        self.assertTrue(any(m.get("role") == "system" and str(m.get("content", "")).startswith("REFERENCE " + info)
                            and "PIN_EVIDENCE_LINE" in str(m.get("content")) for m in second),
                        "pin must stay resident across S1 -> S2")
        saved = self.manager.save_progress_checkpoint()
        self.assertTrue(saved.get("ok"), saved)

        # Restore from the S2 checkpoint keeps the unexpired cross-step pin.
        replay = JITContextManager(self.store, self.settings, task_id="T-pin",
                                   project="repo", owner="w-pin")
        rebuilt = replay.replay_rebuild(expected_project="repo")
        self.assertEqual(rebuilt.get("status"), "rebuilt", rebuilt)
        self.assertTrue(any(m.get("role") == "system" and str(m.get("content", "")).startswith("REFERENCE " + info)
                            and "PIN_EVIDENCE_LINE" in str(m.get("content"))
                            for m in rebuilt.get("messages") or []))

        self._advance("S3")
        third = self._request()
        self.assertFalse(any(m.get("role") == "system" and str(m.get("content", "")).startswith("REFERENCE " + info)
                             for m in third), "pin must expire after its inclusive last step")
        statuses = {pin["info_id"]: pin["status"] for pin in self.store.pins("T-pin")}
        self.assertEqual(statuses.get(info), "expired")
        self.assertNotIn("PIN_EVIDENCE_LINE", json.dumps(third))


if __name__ == "__main__":
    unittest.main()
