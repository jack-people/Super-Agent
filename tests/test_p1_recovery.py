"""P1-4: interruption/restart drills, intent recovery, budget and delivery gaps.

The interrupted halves run in isolated OS subprocesses (tests/p1_interrupt_worker.py)
with their own temporary state directories; the parent kills them at ready.json
and restarts with the same state. No real service, database or sandbox is touched.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import p1_interrupt_worker as worker  # noqa: E402
import test_direct_model_executor as dm  # noqa: E402

from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.runtime.context.config import ContextSettings  # noqa: E402
from super_agent.runtime.context.manager import JITContextManager  # noqa: E402
from super_agent.runtime.context.storage import ContextStore  # noqa: E402
from super_agent.runtime.direct_model_executor import DirectModelExecutor  # noqa: E402

WORKER = HERE / "p1_interrupt_worker.py"


def _env():
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    for name in list(env):
        lowered = name.lower()
        if any(word in lowered for word in ("proxy",)):
            env.pop(name, None)
    return env


class RecoveryDrillTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="sa-p1-recover-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _spawn(self, root: Path, mode: str):
        return subprocess.Popen(
            [sys.executable, "-B", str(WORKER), "--root", str(root), "--mode", mode],
            cwd=str(HERE.parent), env=_env(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace",
        )

    def _kill_at_ready(self, root: Path, mode: str) -> dict:
        ready = root / "ready.json"
        proc = self._spawn(root, mode)
        try:
            deadline = 60.0
            waited = 0.0
            import time
            while not ready.exists() and proc.poll() is None and waited < deadline:
                time.sleep(0.1)
                waited += 0.1
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"child exited before ready for {mode}: {err[-2000:]}\n{out[-1000:]}")
            self.assertTrue(ready.exists(), f"ready.json missing for {mode}")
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

    def _run(self, root: Path, mode: str) -> dict:
        proc = self._spawn(root, mode)
        try:
            out, err = proc.communicate(timeout=90)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.assertEqual(proc.returncode, 0, f"{mode} failed: {err[-2000:]}\n{out[-1000:]}")
        return json.loads((root / "report.json").read_text(encoding="utf-8"))

    # -- breakpoint 1: after claim, before first tool call ------------------
    def test_claim_interrupted_before_first_tool_call(self):
        info = self._kill_at_ready(self.root, "claim_gate")
        self.assertEqual(info["phase"], "claimed_before_first_model_call")
        report = self._run(self.root, "claim_finish")
        before = report["before_recover"]
        self.assertEqual(before["task"]["status"], "running")
        self.assertEqual(before["task"]["attempt"], 1)
        self.assertIsNone(before["task"]["result"])
        self.assertEqual([a["status"] for a in before["assignments"]], ["running"])
        self.assertEqual(before["outbox_statuses"], [])
        after = report["after_recover"]
        self.assertEqual(after["task"]["status"], "queued")
        self.assertEqual(after["task"]["attempt"], 1)
        self.assertIsNone(after["task"]["result"])
        self.assertEqual([a["status"] for a in after["assignments"]], ["interrupted"])
        self.assertEqual(after["outbox_statuses"], [])
        self.assertEqual(report["claimed"]["attempt"], 2)
        self.assertNotEqual(report["claimed"]["assignment_id"], info["assignment_id"])
        finished = report["after_finish"]
        self.assertEqual(finished["task"]["status"], "ready_for_review", finished["task"]["error"])
        self.assertEqual(finished["task"]["attempt"], 2)
        self.assertEqual(finished["outbox_statuses"], ["ready_for_review"])
        statuses = {a["id"]: a["status"] for a in finished["assignments"]}
        self.assertEqual(statuses[info["assignment_id"]], "interrupted")
        self.assertEqual(statuses[report["claimed"]["assignment_id"]], "succeeded")
        self.assertEqual(report["worktree_app"], worker.NEW_CONTENT)

        # No-fault control: same task without interruption produces the same
        # deliverable hash and exactly one completion notification.
        control_root = self.root / "control"
        repo = control_root / "repo"
        dm._init_git_repo(repo)
        dm._commit_file(repo, "app.py", worker.APP_CONTENT)
        app = Application(control_root / "state", worker._config(repo))
        try:
            sandbox = dm.LocalSandboxClient()
            old = getattr(app.workers.executor, "client", None)
            app.workers.executor.client = sandbox
            if hasattr(old, "close"):
                old.close()
            app.workers.executor.chat_client = worker.BudgetChat(
                [dm._reply_tool(("write_file", {"path": "app.py", "content": worker.NEW_CONTENT})),
                 dm._reply_text("done")])
            app.engine.receive(worker._event(control_root, "Update app.py so run() returns v2 and verify it", "ctrl"))
            claimed = app.engine.claim("w-ctrl")
            app.workers.execute(claimed)
            details = app.store.task(claimed["id"])
            result = json.loads(details["task"]["result"])
            control_text = (Path(result["worktree"]) / "app.py").read_text(encoding="utf-8")
            with app.store.tx(write=False) as db:
                control_outbox = [json.loads(row["payload"])["status"] for row in db.execute(
                    "SELECT payload FROM outbox WHERE topic='ticket.status_changed' AND aggregate_id=?",
                    (claimed["id"],)).fetchall()]
            self.assertEqual(details["task"]["status"], "ready_for_review")
            self.assertEqual(details["task"]["attempt"], 1)
            self.assertEqual(control_text, report["worktree_app"])
            self.assertEqual(hashlib.sha256(control_text.encode()).hexdigest(),
                             hashlib.sha256(report["worktree_app"].encode()).hexdigest())
            self.assertEqual(control_outbox, ["ready_for_review"])
            self.assertEqual(len(app.store.assignments(claimed["id"])), 1)
            sandbox.close()
        finally:
            app.close()

    # -- breakpoint 1 (context): default block vs allowed takeover path -----
    def test_context_claim_default_blocks_and_takeover_resumes(self):
        blocked_root = self.root / "default"
        info = self._kill_at_ready(blocked_root, "ctx_claim_gate")
        self.assertEqual(info["phase"], "context_started_before_first_model_call")
        blocked = self._run(blocked_root, "ctx_default_block")
        self.assertEqual(blocked["after_recover"]["task"]["status"], "queued")
        self.assertEqual([a["status"] for a in blocked["after_recover"]["assignments"]], ["interrupted"])
        self.assertEqual(blocked["claimed"]["attempt"], 2)
        self.assertIn("context_resume_blocked[takeover_disabled]", blocked["execute_error"])
        self.assertEqual(blocked["after_execute"]["task"]["status"], "running")
        self.assertIsNone(blocked["after_execute"]["task"]["result"])
        self.assertEqual(blocked["after_execute"]["outbox_statuses"], [])

        takeover_root = self.root / "takeover"
        self._kill_at_ready(takeover_root, "ctx_claim_gate")
        resumed = self._run(takeover_root, "ctx_takeover_resume")
        self.assertEqual(resumed["after_recover"]["task"]["status"], "queued")
        self.assertEqual(resumed["claimed"]["attempt"], 2)
        self.assertEqual(resumed["after_finish"]["task"]["status"], "ready_for_review",
                         resumed["after_finish"]["task"]["error"])
        self.assertEqual(resumed["after_finish"]["outbox_statuses"], ["ready_for_review"])
        statuses = {a["id"]: a["status"] for a in resumed["after_finish"]["assignments"]}
        self.assertEqual(sorted(statuses.values()), ["interrupted", "succeeded"])
        self.assertGreaterEqual(resumed["ctx_epoch"], 2)

    # -- breakpoint 4: budget reserved then process killed -------------------
    def test_budget_reservation_survives_interruption(self):
        info = self._kill_at_ready(self.root, "budget_reserve_kill")
        self.assertEqual(info["snapshot"]["unconfirmed_requests"], 1)
        self.assertEqual(info["snapshot"]["task_tokens"], 656)
        report = self._run(self.root, "budget_after")
        self.assertEqual(report["after_restart"]["unconfirmed_requests"], 1)
        self.assertEqual(report["after_restart"]["task_tokens"], 656)
        self.assertEqual(report["after_settle"]["task_tokens"], 150)
        self.assertEqual(report["after_settle"]["unconfirmed_requests"], 0)
        self.assertAlmostEqual(report["after_settle"]["task_estimated_usd"], 0.00015, places=9)
        # A duplicate settlement callback changes nothing.
        self.assertEqual(report["after_duplicate_settle"], report["after_settle"])
        # Unknown usage retains the reservation conservatively.
        self.assertEqual(report["after_unknown_usage"]["unconfirmed_requests"], 1)
        self.assertEqual(report["after_unknown_usage"]["task_tokens"], 150 + 200 + 256 + 100)
        # An independent new request for another task is still billed on its own.
        self.assertEqual(report["other_task"]["task_tokens"], 15)
        self.assertEqual(report["other_task"]["unconfirmed_requests"], 0)
        self.assertGreater(report["shared_daily"], report["after_unknown_usage"]["daily_estimated_usd"])

    # -- breakpoint 5: result committed, delivery unconfirmed ----------------
    def test_committed_result_with_unconfirmed_delivery_is_recoverable(self):
        committed = self._run(self.root, "result_commit")
        self.assertEqual(committed["task"]["status"], "ready_for_review")
        self.assertEqual(committed["task"]["attempt"], 1)
        self.assertTrue(committed["task"]["result"])
        self.assertEqual(committed["outbox_statuses"], ["ready_for_review"])
        self.assertIn(["ticket.status_changed", "pending"], committed["outbox_topics"])
        self.assertTrue(all(status == "pending" for _, status in committed["outbox_topics"]))
        self.assertTrue(committed.get("snapshot_id"), committed.get("result_keys"))
        restarted = self._run(self.root, "result_restart")
        self.assertEqual(restarted["before_recover"]["task"]["status"], "ready_for_review")
        self.assertEqual(restarted["after_recover"]["task"]["status"], "ready_for_review")
        self.assertIsNone(restarted["claim_after_restart"])
        self.assertGreaterEqual(restarted["outbox_dispatch"][0], 1)
        self.assertEqual(restarted["outbox_dispatch"][1], 0)
        self.assertEqual(restarted["outbox_rows"], [{"topic": "ticket.status_changed", "status": "published"}])
        self.assertEqual(len(restarted["after_restart"]["assignments"]), 1)
        self.assertEqual(restarted["after_restart"]["task"]["attempt"], 1)
        self.assertTrue(restarted["exported_files"], "review export recovery must produce output files")

    # -- breakpoints 2/3: pending intents, verification and unknown effects --
    def test_pending_intent_recovery_verifies_or_blocks(self):
        proc = self._spawn(self.root, "intent_seed_write")
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err[-2000:])
        ready = json.loads((self.root / "ready.json").read_text(encoding="utf-8"))
        intent_key = ready["intent_key"]

        store = ContextStore.sqlite(self.root / "context.sqlite")
        self.addCleanup(store.close)
        manager = JITContextManager(store, ContextSettings(), task_id="T-intent", owner="B1")
        with store.tx() as db:
            db.execute(
                "UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' WHERE task_id=?",
                ("T-intent",),
            )
        claimed = manager.claim_execution(assignment="B1")
        self.assertTrue(claimed["ok"], claimed)
        self.assertEqual(len(manager.pending_intents()), 1)
        executor = DirectModelExecutor.__new__(DirectModelExecutor)

        class Handle:
            def __init__(self, files):
                self.files = files

            def export_changes(self):
                return {"files": {path: base64.b64encode(raw).decode("ascii")
                                  for path, raw in self.files.items()}, "deleted": []}

        # Case A: file already written before the crash -> verified on site, no replay.
        verified = executor._verify_pending_intents(manager, Handle({"app.py": worker.NEW_CONTENT.encode()}))
        self.assertEqual(verified, [{"intent_key": intent_key, "tool": "write_file", "applied": True}])
        self.assertEqual(manager.pending_intents(), [])
        intent = store.intents("T-intent")[0]
        self.assertEqual(intent["status"], "confirmed")
        self.assertEqual(intent["result"]["resume"], "verified_on_site")
        self.assertTrue(intent["result"]["applied"])
        duplicate = manager.begin_side_effect(
            step_id="S1", tool="write_file", args={"path": "app.py", "content": worker.NEW_CONTENT})
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["status"], "confirmed_other_owner")
        self.assertTrue(duplicate["result"]["applied"])

        # Case B: intent recorded but action never executed -> verified not applied, retried once.
        other = JITContextManager(store, ContextSettings(), task_id="T-intent2", owner="B2")
        other.start_task(task_id="T-intent2", goal="update", constraints=[], acceptance=[],
                         user_prompt="Update app.py", instruction_event_id="instr-2",
                         first_step={"id": "S1", "objective": "step", "checks": []}, budget_ref="")
        args = {"path": "app.py", "content": worker.NEW_CONTENT}
        first = other.begin_side_effect(step_id="S1", tool="write_file", args=args)
        self.assertFalse(first["duplicate"])
        verified = executor._verify_pending_intents(other, Handle({"app.py": worker.APP_CONTENT.encode()}))
        self.assertEqual(verified[0]["applied"], False)
        self.assertEqual(other.pending_intents(), [])
        stored = [row for row in store.intents("T-intent2") if row["intent_key"] == first["intent_key"]]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["status"], "confirmed")
        self.assertFalse(stored[0]["result"]["applied"])
        retry = other.begin_side_effect(step_id="S1", tool="write_file", args=args)
        self.assertTrue(retry["retry"])
        self.assertFalse(retry["duplicate"])
        self.assertEqual(len([row for row in store.intents("T-intent2")
                              if row["intent_key"] == first["intent_key"]]), 1)
        other.confirm_side_effect(first["intent_key"], {"applied": True, "ok": True})
        self.assertEqual(other.pending_intents(), [])
        # A different operation identity is a separate chargeable intent.
        second = other.begin_side_effect(step_id="S1", tool="write_file",
                                         args={"path": "other.py", "content": "X = 1\n"})
        self.assertNotEqual(second["intent_key"], first["intent_key"])
        self.assertEqual(len(store.intents("T-intent2")), 2)

        # Case C: unconfirmable side effects block recovery and stay pending.
        third = JITContextManager(store, ContextSettings(), task_id="T-intent3", owner="B3")
        third.start_task(task_id="T-intent3", goal="run", constraints=[], acceptance=[],
                         user_prompt="Run command", instruction_event_id="instr-3",
                         first_step={"id": "S1", "objective": "step", "checks": []}, budget_ref="")
        for tool, tool_args in (("run_command", {"command": "echo x >> log.txt"}),
                                ("edit_file", {"path": "app.py", "old_text": "v1", "new_text": "v2"})):
            intent = third.begin_side_effect(step_id="S1", tool=tool, args=tool_args)
            with self.assertRaisesRegex(RuntimeError, "INTENT_UNVERIFIED"):
                executor._verify_pending_intents(third, Handle({"app.py": worker.NEW_CONTENT.encode()}))
            self.assertIn(intent["intent_key"], [row["intent_key"] for row in third.pending_intents()])
            stored = [row for row in store.intents("T-intent3") if row["intent_key"] == intent["intent_key"]]
            self.assertEqual(stored[0]["status"], "pending")

        class BrokenHandle:
            def export_changes(self):
                raise RuntimeError("sandbox disconnected")

        with self.assertRaisesRegex(RuntimeError, "sandbox disconnected"):
            executor._verify_pending_intents(third, BrokenHandle())
        self.assertEqual(len(third.pending_intents()), 2)


if __name__ == "__main__":
    unittest.main()
