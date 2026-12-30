"""Tests for Section 6 Watchdog upgrades: semantic soft-loop/drift inspection, tiered NUDGE, and worker leases."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from super_agent.config import Config
from super_agent.core import Application
from super_agent.infrastructure import capture, journal
from super_agent.ports.models import SlowPathDecision
from super_agent.runtime.model_worker import _format_log_line
from super_agent.watchdog.service import Watchdog, detect_semantic_soft_loop


class WatchdogSemanticNudgeTests(unittest.TestCase):
    def _claim(self, **settings):
        tmp = TemporaryDirectory(prefix="sa-wd-window-")
        self.addCleanup(tmp.cleanup)
        app = Application(Path(tmp.name) / "state", Config(
            step_delay=0, heartbeat_timeout=30, watchdog_interval=60,
            loop_repeat_threshold=4, **settings,
        ))
        self.addCleanup(app.close)
        tid = app.engine.receive(self._event("window", "web:window"))["task_id"]
        aid = app.engine.claim(worker_id="w-window")["assignment_id"]
        ws = app.workers.directory / tid / "attempt-1"
        ws.mkdir(parents=True, exist_ok=True)
        return app, aid, ws

    @staticmethod
    def _expire(app, aid):
        expired = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET last_nudge_at=? WHERE id=?", (expired, aid))

    def test_paged_tool_reads_keep_arguments_and_identical_retries_still_match(self):
        def read(step, *, total=797, **params):
            result = json.dumps({
                "ok": True, "tool": "read_file", "context_ref": f"tool_output-{step:012x}-{'ab' * 20}",
                "preview": json.dumps({"start_line": params["offset"] + 1, "total_lines": total,
                                       "content": "x" * 400}),
            })
            return _format_log_line(step, "read_file", json.dumps(params), result)

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "executor.stdout.log"
            ranges = [(320, 220), (540, 270), (200, 300), (500, 300), (360, 145), (660, 145),
                      (440, 70), (584, 80), (730, 70), (100, 105), (293, 70), (640, 30),
                      (346, 18), (190, 20)]
            pages = [read(i, path="index.html", offset=start, limit=count)
                     for i, (start, count) in enumerate(ranges, 7)]
            path.write_text("\n".join(pages), encoding="utf-8")
            self.assertIsNone(detect_semantic_soft_loop(tmp, 8))
            changes = [read(i, path="index.html", offset=0, limit=20, total=800+i) for i in range(8)]
            path.write_text("\n".join(changes), encoding="utf-8")
            self.assertIsNone(detect_semantic_soft_loop(tmp, 8))
            # The distinguishing argument can be beyond the old 240-character cutoff.
            path.write_text("\n".join(read(i, path="x" * 230, offset=0, limit=i)
                                      for i in range(1, 10)), encoding="utf-8")
            self.assertIsNone(detect_semantic_soft_loop(tmp, 8))
            retries = [read(i, offset=320, path="index.html", limit=220) for i in range(8, 15)]
            path.write_text("\n".join([pages[0], *retries]), encoding="utf-8")
            self.assertIn("8x normalized pattern", detect_semantic_soft_loop(tmp, 8))

    def test_exact_and_alternating_loops_need_fresh_cycles_after_each_nudge(self):
        app, aid, ws = self._claim(watchdog_max_nudges=2)
        stdout, stderr = ws / "executor.stdout.log", ws / "executor.stderr.log"
        stdout.write_text("retrying operation\n" * 4, encoding="utf-8")
        stderr.write_text("other stream\n" * 3, encoding="utf-8")
        self.assertEqual(app.watchdog.inspect_once()[0]["nudge_count"], 1)
        self._expire(app, aid)
        stdout.touch()
        self.assertEqual(app.watchdog.inspect_once(), [])
        with stderr.open("a", encoding="utf-8") as out:
            out.write("other stream\n")
        self.assertEqual(app.watchdog.inspect_once(), [])
        with stdout.open("a", encoding="utf-8") as out:
            out.write("completed next operation\n")
        self.assertEqual(app.watchdog.inspect_once(), [])
        with stderr.open("a", encoding="utf-8") as out:
            out.write("attempt A\nattempt B\n" * 4)
        self.assertEqual(app.watchdog.inspect_once()[0]["nudge_count"], 2)
        self._expire(app, aid)
        self.assertEqual(app.watchdog.inspect_once(), [])
        stderr.write_text("operation failed\n" * 4, encoding="utf-8")
        self.assertEqual(app.watchdog.inspect_once()[0]["action"], "ESCALATE_LOOP")

    def test_migrated_running_assignment_starts_with_a_safe_baseline(self):
        app, aid, ws = self._claim()
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET nudge_count=1, nudge_log_cursor=NULL WHERE id=?", (aid,))
        self._expire(app, aid)
        log = ws / "executor.stdout.log"
        log.write_text("old retry\n" * 5, encoding="utf-8")
        self.assertEqual(app.watchdog.inspect_once(), [])
        self.assertEqual(app.watchdog.inspect_once(), [])
        stored = app.store.running_assignments()[0]["nudge_log_cursor"]
        self.assertNotIn("old retry", stored)
        self.assertEqual(json.loads(stored)[log.name][0], log.stat().st_size)
        with log.open("a", encoding="utf-8") as out:
            out.write("new retry\n" * 4)
        self.assertEqual(app.watchdog.inspect_once()[0]["action"], "ESCALATE_LOOP")

    def test_batch_report_never_becomes_live_evidence_during_review_or_revision(self):
        app, aid, ws = self._claim()
        app.watchdog.model_gateway = Mock()
        (ws / "executor.stdout.log").write_text("retrying operation\n" * 6, encoding="utf-8")
        (ws / "executor.stderr.log").write_text("old command error\n" * 6, encoding="utf-8")
        for mode in ("direct_model", "opensandbox"):
            with app.store.tx() as db:
                db.execute("UPDATE assignments SET executor_type=? WHERE id=?", (mode, aid))
            self.assertEqual(app.watchdog.inspect_once(), [])
        app.watchdog.model_gateway.complete_text.assert_not_called()
        expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (expired, aid))
        self.assertEqual(app.watchdog.inspect_once()[0]["action"], "RECOVER")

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
                    soft_lines.append(f"INFO diagnostic {chr(65 + i)}")
                (ws / "executor.stdout.log").write_text("\n".join(soft_lines) + "\n", encoding="utf-8")
                self.assertIn("ToolError", detect_semantic_soft_loop(ws, threshold=5))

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

                # 3. A restarted inspector cannot reuse the pre-nudge output.
                self._expire(app, claimed["assignment_id"])
                restarted = Watchdog(app.store, cfg, workers=app.workers, engine=app.engine)
                self.assertEqual(restarted.inspect_once(), [])
                with (ws / "executor.stdout.log").open("a", encoding="utf-8") as out:
                    out.write("completed a different operation\n")
                    out.write("\n".join(soft_lines[:8]) + "\n")
                self.assertEqual(app.watchdog.inspect_once(), [])
                with (ws / "executor.stdout.log").open("a", encoding="utf-8") as out:
                    out.write(soft_lines[8] + "\n")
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
                self.assertEqual(app.watchdog.inspect_once(), [])
                self.assertEqual(gw.calls, 2)
                with (ws / "executor.stdout.log").open("a", encoding="utf-8") as out:
                    out.write("still updating unrelated styles after nudge\n")
                a_esc = app.watchdog.inspect_once()
                self.assertEqual(len(a_esc), 1)
                self.assertEqual(a_esc[0]["action"], "ESCALATE_DRIFT")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")
            finally:
                app.close()

    @staticmethod
    def _action(app, aid):
        with app.store.tx(write=False) as db:
            record, = db.execute(
                "SELECT b.body FROM interaction_events e JOIN interaction_contents c "
                "ON c.interaction_id=e.interaction_id JOIN interaction_bodies b ON b.content_ref=c.content_ref "
                "WHERE e.kind='watchdog.action' AND e.assignment_id=?", (aid,)).fetchall()
        return json.loads(record["body"])

    def test_managed_expiry_does_not_imply_worker_death_or_replay_late_receipt(self):
        app, aid, ws = self._claim(watchdog_semantic_enabled=False)
        with app.store.tx() as db:
            db.execute("UPDATE assignments SET lease_until_ms=1,executor_type='opensandbox' WHERE id=?", (aid,))
            db.execute("UPDATE tasks SET workspace=? WHERE id=?", (str(ws), ws.parent.name))
        with journal.for_task(app.store, ws.parent.name, aid):
            call = capture.Tool("write_file", {})
            call.start("test")
        with patch.object(app.watchdog, "_worker_liveness", side_effect=AssertionError):
            self.assertEqual(app.watchdog.inspect_once()[0]["action"], "ESCALATE")
        diag = self._action(app, aid)["diagnostics"]
        self.assertEqual((diag["managed"], diag["timeout"], diag["liveness_source"]), (True, "lease", "lease"))
        self.assertIsNone(diag["worker_alive"])
        self.assertEqual(diag["effect_receipt"], "unknown")
        call.finish({"ok": True})
        self.assertFalse(app.watchdog.inspect_once())
        self.assertEqual(self._action(app, aid)["diagnostics"], diag)
        with app.store.tx(write=False) as db:
            self.assertEqual([r["kind"] for r in db.execute(
                "SELECT kind FROM interaction_events WHERE assignment_id=? "
                "AND kind IN ('tool.started','tool.succeeded') ORDER BY kind", (aid,))],
                ["tool.started", "tool.succeeded"])

    def test_diagnostic_and_node_probe_failure_preserve_existing_recovery(self):
        for fail in (True, False):
            app, aid, _ = self._claim(watchdog_semantic_enabled=False)
            with app.store.tx() as db:
                db.execute("UPDATE assignments SET heartbeat_at='2001-01-01',progress_at='unknown' WHERE id=?", (aid,))
            from super_agent.watchdog import service
            with patch.object(app.store, "is_worker_node_alive", side_effect=OSError) as probe, \
                    patch.object(service, "_action_diagnostics", wraps=service._action_diagnostics,
                                 side_effect=ValueError if fail else None):
                self.assertEqual(app.watchdog.inspect_once()[0]["action"], "RECOVER")
                self.assertFalse(app.watchdog.inspect_once())
                probe.assert_called_once()
            action = self._action(app, aid)
            if fail:
                self.assertNotIn("diagnostics", action)
            else:
                self.assertEqual(action["diagnostics"]["liveness_source"], "probe_error")
                self.assertIsNone(action["diagnostics"]["worker_alive"])
                self.assertIsNone(action["diagnostics"]["heartbeat_age_ms"])


    def test_pause_cancel_and_live_stall_keep_distinct_dispositions(self):
        old = "2001-01-01T00:00:00+00:00"
        for status, cancel, expected, action in (("pausing", 0, "paused", "ESCALATE"),
                                                  ("running", 1, "cancelled", "ESCALATE"),
                                                  ("running", 0, "blocked", "ESCALATE_STALL")):
            app, aid, ws = self._claim(watchdog_semantic_enabled=False, progress_timeout=1, watchdog_max_nudges=0)
            with app.store.tx() as db:
                db.execute("UPDATE tasks SET status=?,cancel_requested=? WHERE id=?", (status, cancel, ws.parent.name))
                db.execute("UPDATE assignments SET progress_at=?,effective_progress_at=? WHERE id=?", (old, old, aid))
                if action == "ESCALATE":
                    db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (old, aid))
            self.assertEqual(app.watchdog.inspect_once()[0]["action"], action)
            self.assertFalse(app.watchdog.inspect_once())
            event = self._action(app, aid)
            self.assertEqual(event["task_status"], expected)
            if action == "ESCALATE_STALL":
                self.assertIsNone(event["diagnostics"]["timeout"])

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
                self.assertFalse(app.watchdog.inspect_once())
                diag = self._action(app, claimed["assignment_id"])["diagnostics"]
                self.assertEqual((diag["timeout"], diag["worker_alive"], diag["liveness_source"]),
                                 ("heartbeat", True, "node"))
                self.assertGreaterEqual(diag["heartbeat_age_ms"], 29000)
                self.assertFalse(diag["managed"])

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
