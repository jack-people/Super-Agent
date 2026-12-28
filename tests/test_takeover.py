"""S5: same-machine cross-process takeover primitives (epoch + conditional lease).

The tests drive ContextStore / JITContextManager directly so the atomic and
conditional-update guarantees are verifiable without a second machine. The two
process drill scripts live under tests/jit_remediation/round2_takeover.py and
r3_worker_a/b; the invariants asserted here are the same ones that drill checks
across real processes.
"""
from __future__ import annotations

import sqlite3
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from pathlib import Path

from super_agent.runtime.direct_model_executor import DirectModelExecutor
from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-s5-takeover-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "context.sqlite"
        self.store = ContextStore.sqlite(self.db)
        self.addCleanup(self.store.close)

    def _manager(self, owner: str, lease_seconds: float = 3.0, *, session_log: bool = False):
        settings = ContextSettings(lease_seconds=lease_seconds, session_log_enabled=session_log)
        return JITContextManager(self.store, settings, task_id="T-S5", owner=owner,
                                 lease_seconds=lease_seconds)

    def _started(self, owner="worker-a", lease_seconds=3.0, *, session_log=False):
        manager = self._manager(owner, lease_seconds, session_log=session_log)
        manager.start_task(
            task_id="T-S5", goal="takeover", constraints=[], acceptance=[],
            user_prompt="do the work", instruction_event_id="instr-1",
            first_step={"id": "S1", "objective": "step one", "checks": []},
            budget_ref="shared-budget.sqlite",
        )
        return manager

    @staticmethod
    def _expire_lease(store, task_id="T-S5"):
        with store.tx() as db:
            db.execute("UPDATE ctx_task_states SET lease_until='2000-01-01T00:00:00.000+00:00' WHERE task_id=?",
                       (task_id,))

    # -- atomic epoch grant ----------------------------------------------
    def test_settlement_releases_checkpoint_even_without_session_log(self):
        from super_agent.infrastructure.execution_lease import release_context

        manager = self._started(lease_seconds=7200, session_log=False)
        self.assertTrue(manager.save_checkpoint(snapshot_sha256="abc", snapshot_ref="ref")["ok"])
        checkpoint = self.store.get_checkpoint("T-S5")
        self.assertEqual((checkpoint.assignment, checkpoint.epoch), ("worker-a", 1))
        other = self._manager("worker-b")
        with self.store.tx() as db:
            release_context(db, "T-S5", "stale")
        self.assertEqual(other.resume()["status"], "lease_held")
        with self.store.tx() as db:
            release_context(db, "T-S5", "worker-a")
        self.assertEqual(other.resume()["status"], "resumed")
        self.assertTrue(other.claim_execution(assignment="worker-b")["ok"])
        self.assertFalse(manager.renew_lease(assignment="worker-a")["ok"])

    def test_claim_grants_monotonic_epoch_and_rejects_live_lease(self):
        manager = self._started(owner="worker-a", lease_seconds=5.0)
        self.assertEqual(self.store.get_state("T-S5").epoch, 1)  # start_task grants first epoch
        claim = manager.claim_execution(assignment="A1")
        self.assertTrue(claim["ok"])
        self.assertEqual(claim["epoch"], 2)
        self.assertEqual(self.store.get_state("T-S5").epoch, 2)
        other = self._manager("worker-b", lease_seconds=5.0)
        blocked = other.claim_execution(assignment="B1")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "lease_held")
        self.assertEqual(self.store.get_state("T-S5").epoch, 2)
        manager.claim_execution(assignment="A2")
        self.assertEqual(self.store.get_state("T-S5").epoch, 3)

    def test_expected_epoch_guard_refuses_stale_reclaim(self):
        manager = self._started(owner="worker-a", lease_seconds=5.0)
        stale = manager.claim_execution(assignment="A1", expected_epoch=7)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["reason"], "epoch_mismatch")
        self.assertEqual(self.store.get_state("T-S5").epoch, 1)

    def test_expired_lease_takeover_grants_new_epoch(self):
        self._started(owner="worker-a", lease_seconds=0.0)
        self._expire_lease(self.store)
        b = self._manager("worker-b", lease_seconds=30.0)
        claimed = b.claim_execution(assignment="B1")
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["epoch"], 2)
        self.assertEqual(self.store.lease_state("T-S5")["lease_owner"], "worker-b")
        a = self._manager("worker-a", lease_seconds=30.0)
        self.assertFalse(a.claim_execution(assignment="A2")["ok"])

    # -- conditional renewal (no read-once) ------------------------------
    def test_renew_requires_owner_and_epoch_and_advances_expiry(self):
        manager = self._started(owner="worker-a", lease_seconds=2.0)
        manager.claim_execution(assignment="A1")
        epoch = self.store.get_state("T-S5").epoch
        renewed = manager.renew_lease(assignment="A1")
        self.assertTrue(renewed["ok"])
        bad = self.store.renew_lease("T-S5", "worker-a", "2100-01-01T00:00:00+00:00",
                                     expected_epoch=epoch + 99)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason"], "epoch_mismatch")
        self.assertFalse(self.store.renew_lease(
            "T-S5", "intruder", "2100-01-01T00:00:00+00:00", expected_epoch=epoch).get("ok"))

    def test_db_transient_disconnect_fails_closed_without_epoch_bump(self):
        manager = self._started(owner="worker-a", lease_seconds=5.0)
        manager.claim_execution(assignment="A1")
        epoch_before = self.store.get_state("T-S5").epoch
        original = manager.store
        class BrokenStore:
            def renew_lease(self, *a, **k):
                raise sqlite3.OperationalError("database is locked")
        manager.store = BrokenStore()
        result = manager.renew_lease()
        self.assertFalse(result["ok"])
        self.assertIn("store_unavailable", result["reason"])
        manager.store = original
        self.assertEqual(self.store.get_state("T-S5").epoch, epoch_before)

    # -- paused tasks are not auto-started --------------------------------
    def test_paused_task_is_not_auto_started_on_lease_expiry(self):
        manager = self._started(owner="worker-a", lease_seconds=0.0)
        manager.mutate(lambda s: setattr(s, "suspended", True))
        self._expire_lease(self.store)
        b = self._manager("worker-b", lease_seconds=30.0)
        result = b.take_over(assignment="B1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "paused")
        self.assertTrue(self.store.get_state("T-S5").suspended)

    # -- user cancel during takeover -------------------------------------
    def test_cancel_during_takeover_keeps_block_info(self):
        self._started(owner="worker-a", lease_seconds=0.0)
        self._expire_lease(self.store)
        b = self._manager("worker-b", lease_seconds=30.0)
        b.store.claim_lease = lambda *a, **k: {"ok": False, "reason": "user_cancelled"}
        result = b.take_over(assignment="B1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "claim")
        self.assertEqual(result["reason"], "user_cancelled")

    # -- late writes / delivery are rejected after lease loss -------------
    def test_late_reply_cannot_advance_task_after_lease_loss(self):
        manager = self._started(owner="worker-a", lease_seconds=0.0)
        manager.claim_execution(assignment="A1")
        self._expire_lease(self.store)
        b = self._manager("worker-b", lease_seconds=30.0)
        self.assertTrue(b.claim_execution(assignment="B1")["ok"])
        # A's late state mutation and delivery gate are rejected by live-lease guards.
        mutated = manager.mutate(lambda s: setattr(s, "finished", True))
        self.assertFalse(mutated["ok"])
        self.assertEqual(mutated["error"], "LEASE_LOST")
        gate = manager.final_gate(snapshot_sha256="a" * 64)
        self.assertFalse(gate.get("ok"))
        self.assertEqual(gate.get("reason_code"), "LEASE_LOST")
        # Budget reference survives unchanged (no reset on takeover).
        self.assertEqual(self.store.get_state("T-S5").budget_ref, "shared-budget.sqlite")

    def test_executor_takeover_switch_blocks_different_owner(self):
        self._started(owner="worker-a")
        self._expire_lease(self.store)
        other = self._manager("worker-b")
        executor = DirectModelExecutor.__new__(DirectModelExecutor)
        executor.config = SimpleNamespace(context_takeover_enabled=False)
        with self.assertRaisesRegex(RuntimeError, "takeover_disabled"):
            executor._check_takeover(other)
        executor.config.context_takeover_enabled = True
        executor._check_takeover(other)

    def test_executor_renews_only_matching_assignment(self):
        first = self._started(owner="worker-a")
        second = SimpleNamespace(renew_lease=lambda **kwargs: {"ok": False})
        executor = DirectModelExecutor.__new__(DirectModelExecutor)
        executor._jit_managers = {("T-S5", "A1"): first, ("T-OTHER", "B1"): second}
        # A manager lookup alone must not authorize a dispatch it has not claimed.
        self.assertFalse(executor.renew_context_lease("T-S5", "A1"))
        self.assertTrue(first.claim_execution(assignment="A1")["ok"])
        self.assertTrue(executor.renew_context_lease("T-S5", "A1"))
        self.assertFalse(executor.renew_context_lease("T-OTHER", "B1"))
        self.assertTrue(executor.renew_context_lease("T-UNKNOWN", "C1"))

    def test_rollback_stops_new_takeovers(self):
        self._started(owner="worker-a", lease_seconds=0.0)
        self._expire_lease(self.store)
        b = self._manager("worker-b", lease_seconds=30.0)
        b.store.claim_lease = lambda *a, **k: {"ok": False, "reason": "takeover_rollout_paused"}
        result = b.claim_execution(assignment="B1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "takeover_rollout_paused")
        self.assertEqual(self.store.get_state("T-S5").epoch, 1)


if __name__ == "__main__":
    unittest.main()
