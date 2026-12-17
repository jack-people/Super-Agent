"""Tests for Section 6 Watchdog upgrades: semantic soft-loop/drift inspection, tiered NUDGE, and worker leases."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.config import Config
from super_agent.core import Application
from super_agent.ports.models import SlowPathDecision
from super_agent.watchdog.service import Watchdog, detect_semantic_soft_loop


class WatchdogSemanticNudgeTests(unittest.TestCase):
    def _event(self, external_id: str, thread_key: str, text: str = "@super-agent Fix export pipeline"):
        return {
            "source": "manual",
            "external_id": external_id,
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "thread_key": thread_key,
            "text": text,
            "addressed": True,
        }

    def test_soft_loop_triggers_gentle_nudge_first_respects_cooldown_then_escalates(self):
        with TemporaryDirectory(prefix="sa-wd-nudge-") as tmp:
            root = Path(tmp)
            cfg = Config(
                step_delay=0,
                heartbeat_timeout=30,
                loop_repeat_threshold=5,
                watchdog_max_nudges=1,
                watchdog_nudge_cooldown=15.0,
                watchdog_semantic_enabled=True,
                watchdog_interval=60.0,
            )
            app = Application(root / "state", cfg)
            q = app.event_bus.subscribe("*")
            try:
                created = app.engine.receive(self._event("nudge-1", "web:nudge-1"))
                task_id = created["task_id"]
                thread_id = created["thread_id"]
                claimed = app.engine.claim(worker_id="w-nudge")

                ws = app.workers.directory / task_id / "attempt-1"
                ws.mkdir(parents=True, exist_ok=True)
                # Varying timestamps + non-consecutive lines evade exact repetition, caught by normalized soft-loop check
                soft_lines = []
                for i in range(6):
                    soft_lines.append(f"2026-12-09T10:00:0{i}Z [pid={1000+i}] ToolError: connection reset on chunk 0xabc{i}def12345")
                    soft_lines.append(f"INFO step={i} retrying step")
                (ws / "executor.stdout.log").write_text("\n".join(soft_lines) + "\n", encoding="utf-8")
                self.assertIsNotNone(detect_semantic_soft_loop(ws, threshold=5))

                # 1. First detection -> gentle in-flight NUDGE (task stays running, follow-up injected into Subscription)
                a1 = app.watchdog.inspect_once()
                self.assertEqual(len(a1), 1)
                self.assertEqual(a1[0]["action"], "NUDGE")
                self.assertEqual(a1[0]["nudge_count"], 1)
                self.assertEqual(app.store.task(task_id)["task"]["status"], "running")

                # Follow-up event should be queued in the active assignment's subscription
                polled = app.store.poll_assignment_events(claimed["assignment_id"])
                self.assertEqual(len(polled), 1)
                self.assertIn("Watchdog 轻纠偏", json.loads(polled[0]["payload"])["text"])

                # 2. Within cooldown -> skipped quietly
                a2 = app.watchdog.inspect_once()
                self.assertEqual(a2, [])

                # 3. After cooldown expires and soft loop still persists -> escalate to blocked
                expired_nudge = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET last_nudge_at=? WHERE id=?", (expired_nudge, claimed["assignment_id"]))

                a3 = app.watchdog.inspect_once()
                self.assertEqual(len(a3), 1)
                self.assertEqual(a3[0]["action"], "ESCALATE_LOOP")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")

                seen = []
                while not q.empty():
                    item = q.get_nowait()
                    if isinstance(item, dict) and item["thread_id"] == thread_id and item["type"] == "watchdog.action":
                        seen.append(item["payload"]["action"])
                self.assertEqual(seen, ["NUDGE", "ESCALATE_LOOP"])
            finally:
                app.event_bus.unsubscribe("*", q)
                app.close()

    def test_llm_semantic_watchdog_detects_goal_drift_nudges_and_escalates(self):
        class SemanticMockGateway:
            model_name = "mock-semantic-wd"

            def __init__(self):
                self.responses = [
                    "not json at all",  # Check 1: malformed output should safely do nothing
                    json.dumps({
                        "verdict": "nudge",
                        "category": "goal_drift",
                        "reason": "editing unrelated CSS instead of fixing CSV exporter",
                        "nudge_message": "Stop modifying web styling; return to exporter.py line 42.",
                    }),
                    json.dumps({
                        "verdict": "escalate",
                        "category": "goal_drift",
                        "reason": "persisted editing unrelated files after nudge",
                    }),
                ]
                self.calls = 0

            def evaluate_trigger(self, prompt_bundle, slow_input):
                return SlowPathDecision(decision="accepted", reason="ok", requested_permissions=slow_input.permission_ceiling)

            def complete_text(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 220) -> str:
                idx = min(self.calls, len(self.responses) - 1)
                self.calls += 1
                return self.responses[idx]

        with TemporaryDirectory(prefix="sa-wd-llm-") as tmp:
            root = Path(tmp)
            gw = SemanticMockGateway()
            cfg = Config(
                step_delay=0,
                heartbeat_timeout=30,
                watchdog_max_nudges=1,
                watchdog_nudge_cooldown=10.0,
                watchdog_semantic_enabled=True,
                watchdog_semantic_interval=1.0,
                watchdog_interval=60.0,
            )
            app = Application(root / "state", cfg, model_gateway=gw)
            try:
                created = app.engine.receive(self._event("drift-1", "web:drift-1", text="@super-agent Fix exporter.py bug"))
                task_id = created["task_id"]
                claimed = app.engine.claim(worker_id="w-drift")
                ws = app.workers.directory / task_id / "attempt-1"
                ws.mkdir(parents=True, exist_ok=True)
                (ws / "executor.stdout.log").write_text("Updating docs typography spacing...\n", encoding="utf-8")

                # Check 1: malformed LLM output -> safe no-op
                self.assertEqual(app.watchdog.inspect_once(), [])
                self.assertEqual(app.store.task(task_id)["task"]["status"], "running")

                # Reset semantic throttle timer and run Check 2 -> NUDGE with custom guidance
                app.watchdog._last_semantic_check.clear()
                a_nudge = app.watchdog.inspect_once()
                self.assertEqual(len(a_nudge), 1)
                self.assertEqual(a_nudge[0]["action"], "NUDGE")
                polled = app.store.poll_assignment_events(claimed["assignment_id"])
                self.assertIn("exporter.py line 42", json.loads(polled[0]["payload"])["text"])

                # Expire cooldown + throttle -> Check 3 -> ESCALATE_DRIFT -> blocked
                app.watchdog._last_semantic_check.clear()
                expired = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET last_nudge_at=? WHERE id=?", (expired, claimed["assignment_id"]))
                a_esc = app.watchdog.inspect_once()
                self.assertEqual(len(a_esc), 1)
                self.assertEqual(a_esc[0]["action"], "ESCALATE_DRIFT")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")
            finally:
                app.close()

    def test_remote_worker_node_lease_prevents_duplicate_recover_in_control_plane(self):
        with TemporaryDirectory(prefix="sa-wd-lease-") as tmp:
            root = Path(tmp)
            cfg = Config(runtime_role="control-plane", step_delay=0, heartbeat_timeout=5, watchdog_interval=60.0)
            app = Application(root / "state", cfg)
            try:
                created = app.engine.receive(self._event("lease-1", "web:lease-1"))
                task_id = created["task_id"]
                claimed = app.engine.claim(worker_id="remote-worker-1")

                # Remote worker process registers fresh lease while assignment heartbeat stalls
                app.store.upsert_worker_node("remote-worker-1", role="worker", pid=99999, status="alive")
                old_hb = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (old_hb, claimed["assignment_id"]))

                # Control-plane has 0 local worker threads, yet recognizes remote lease -> ESCALATE (never duplicate RECOVER)
                self.assertEqual(len(app.workers.threads), 0)
                a1 = app.watchdog.inspect_once()
                self.assertEqual(a1[0]["action"], "ESCALATE")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")

                # Second case: remote worker stops cleanly -> assignment heartbeat expires -> RECOVER requeues safely
                created2 = app.engine.receive(self._event("lease-2", "web:lease-2"))
                task2_id = created2["task_id"]
                claimed2 = app.engine.claim(worker_id="remote-worker-2")
                app.store.upsert_worker_node("remote-worker-2", role="worker", pid=99998, status="stopped")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (old_hb, claimed2["assignment_id"]))

                a2 = app.watchdog.inspect_once()
                self.assertEqual(a2[0]["action"], "RECOVER")
                self.assertEqual(app.store.task(task2_id)["task"]["status"], "queued")
            finally:
                app.close()

    def test_schema_v7_version(self):
        with TemporaryDirectory(prefix="sa-v7-") as tmp:
            app = Application(Path(tmp) / "state", Config())
            try:
                self.assertGreaterEqual(app.store.db.execute("PRAGMA user_version").fetchone()[0], 7)
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
