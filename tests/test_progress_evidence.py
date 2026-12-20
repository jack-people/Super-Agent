"""Phase 4 item 1: verifiable progress evidence distinguishes liveness/output/progress."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.progress import report
from super_agent.application.progress_evidence import (
    classify_failure_category,
    classify_progress_evidence,
    evidence_signature,
)
from super_agent.config import Config
from super_agent.core import Application


class ProgressEvidenceClassificationTests(unittest.TestCase):
    def test_development_zero_change_is_not_effective_progress(self):
        ev = classify_progress_evidence({"changed_files": [], "mode": "opensandbox"}, "accepted")
        self.assertFalse(ev["effective"])
        self.assertEqual(ev["evidence_type"], "none")
        self.assertEqual(ev["failure_category"], "no_changes")

    def test_code_change_and_snapshot_are_effective(self):
        code = classify_progress_evidence({"changed_files": ["a.py"]}, "continued")
        self.assertTrue(code["effective"])
        self.assertEqual(code["evidence_type"], "code_changes")
        self.assertEqual(code["failure_category"], "none")
        snap = classify_progress_evidence({"changed_files": [], "snapshot_id": "snap-1"}, "accepted")
        self.assertTrue(snap["effective"])
        self.assertEqual(snap["evidence_type"], "snapshot")

    def test_test_result_change_is_effective(self):
        ev = classify_progress_evidence({"test_results": "3 passed, 1 failed -> 4 passed"}, "accepted")
        self.assertTrue(ev["effective"])
        self.assertEqual(ev["evidence_type"], "test_results")

    def test_readonly_zero_change_conclusion_is_effective(self):
        ev = classify_progress_evidence({"summary": "checked, no edits needed"}, "inspect")
        self.assertTrue(ev["effective"])
        self.assertEqual(ev["evidence_type"], "conclusion")
        self.assertTrue(ev["readonly"])

    def test_heartbeat_and_repeated_log_are_not_evidence(self):
        # No terminal artefacts at all: a heartbeat or a growing log must not count.
        ev = classify_progress_evidence({"mode": "opensandbox"}, "continued")
        self.assertFalse(ev["effective"])
        self.assertEqual(ev["evidence_type"], "none")

    def test_current_step_is_redacted(self):
        ev = classify_progress_evidence({"summary": "token sk-abcdefghijklmnop done"}, "accepted")
        self.assertNotIn("sk-abcdefghijklmnop", ev["current_step"])

    def test_failure_categories(self):
        cases = [
            (("connection reset", None), "connection"),
            ((None, "no_file_changes"), "no_changes"),
            (("timed out", None), "timeout"),
            (("mandate expired", None), "authorization"),
            (("repetitive log loop", None), "loop"),
            (("goal drift detected", None), "drift"),
            ((None, None), "none"),
            (("some opaque failure", None), "unknown"),
        ]
        for (err, reason), expected in cases:
            self.assertEqual(classify_failure_category(err, reason), expected, (err, reason))

    def test_signature_is_stable(self):
        a = {"evidence_type": "code_changes", "failure_category": "none"}
        b = {"failure_category": "none", "evidence_type": "code_changes"}
        self.assertEqual(evidence_signature(a), evidence_signature(b))


class VerifiableProgressStoreTests(unittest.TestCase):
    def _event(self, external_id):
        return {
            "source": "manual", "external_id": external_id, "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "thread_key": f"web:{external_id}",
            "text": "@super-agent fix export", "addressed": True,
        }

    def test_new_store_has_columns_and_backfills(self):
        with TemporaryDirectory(prefix="sa-pe-schema-") as tmp:
            root = Path(tmp)
            app = Application(root / "state", Config(step_delay=0))
            try:
                cols = {r[1] for r in app.store.db.execute("PRAGMA table_info(assignments)").fetchall()}
                self.assertIn("effective_progress_at", cols)
                self.assertIn("progress_evidence", cols)
                # Backfill of legacy NULL effective progress does not leave stale rows.
                stale = app.store.db.execute(
                    "SELECT COUNT(*) FROM assignments WHERE effective_progress_at IS NULL AND progress_at IS NOT NULL"
                ).fetchone()[0]
                self.assertEqual(stale, 0)
            finally:
                app.close()

    def test_repeated_output_does_not_advance_effective_progress(self):
        with TemporaryDirectory(prefix="sa-pe-output-") as tmp:
            root = Path(tmp)
            app = Application(root / "state", Config(step_delay=0))
            try:
                app.engine.receive(self._event("pe-out-1"))
                claimed = app.engine.claim(worker_id="w-out")
                aid = claimed["assignment_id"]
                before = app.store.db.execute(
                    "SELECT effective_progress_at,progress_at FROM assignments WHERE id=?", (aid,)
                ).fetchone()

                # Repeated log output: byte count grows, but no acknowledged progress point.
                app.store.record_progress(aid, output_bytes=1024, force_progress=False)
                app.store.record_progress(aid, output_bytes=2048, force_progress=False)
                after = app.store.db.execute(
                    "SELECT effective_progress_at,progress_at,last_output_bytes FROM assignments WHERE id=?", (aid,)
                ).fetchone()
                self.assertEqual(after["effective_progress_at"], before["effective_progress_at"])
                self.assertIsNone(after["effective_progress_at"])
                self.assertGreater(after["last_output_bytes"], 0)
                self.assertGreater(after["progress_at"], before["progress_at"])

                # An acknowledged progress point does advance effective progress.
                app.store.record_progress(aid, output_bytes=4096, force_progress=True)
                forced = app.store.db.execute(
                    "SELECT effective_progress_at FROM assignments WHERE id=?", (aid,)
                ).fetchone()
                self.assertIsNotNone(forced["effective_progress_at"])
            finally:
                app.close()

    def test_finish_records_evidence_and_repeat_count(self):
        with TemporaryDirectory(prefix="sa-pe-finish-") as tmp:
            root = Path(tmp)
            app = Application(root / "state", Config(step_delay=0))
            ticket_id = None
            try:
                created = app.engine.receive(self._event("pe-fin-1"))
                ticket_id = created["task_id"]
                app.engine.claim(worker_id="w-fin")
                app.engine.finish_managed(ticket_id, "ready_for_review", result=json.dumps({
                    "changed_files": ["mod.py"], "summary": "fixed exporter", "mode": "opensandbox",
                }, ensure_ascii=False))
                with app.store.tx(write=False) as db:
                    info = report(db, ticket_id)
                self.assertIsNotNone(info["progress_evidence"])
                self.assertEqual(info["progress_evidence"]["evidence_type"], "code_changes")
                self.assertTrue(info["progress_evidence"]["effective"])
                self.assertIsNotNone(info["effective_progress_at"])
                self.assertTrue(any("有效进展证据" in e for e in info["evidence"]))
            finally:
                app.close()

    def test_watchdog_uses_effective_progress_for_stall(self):
        with TemporaryDirectory(prefix="sa-pe-wd-") as tmp:
            root = Path(tmp)
            cfg = Config(step_delay=0, heartbeat_timeout=300, watchdog_interval=60.0, progress_timeout=10)
            app = Application(root / "state", cfg)
            try:
                created = app.engine.receive(self._event("pe-wd-1"))
                task_id = created["task_id"]
                claimed = app.engine.claim(worker_id="w-wd")
                aid = claimed["assignment_id"]
                old = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
                fresh = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    # Output progress is fresh (from repeated logs) but effective progress is stale.
                    db.execute("UPDATE assignments SET progress_at=?,effective_progress_at=?,heartbeat_at=? WHERE id=?",
                               (fresh, old, fresh, aid))
                # Despite fresh output progress, stale effective progress triggers a
                # Watchdog action. First a gentle NUDGE (tiered design) ...
                actions = app.watchdog.inspect_once()
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]["action"], "NUDGE")
                # ... and the nudge must NOT advance effective progress.
                after_nudge = app.store.db.execute(
                    "SELECT effective_progress_at FROM assignments WHERE id=?", (aid,)
                ).fetchone()
                self.assertEqual(after_nudge["effective_progress_at"], old)

                # After nudge cooldown, the still-stale effective progress escalates.
                app.watchdog._last_semantic_check.clear()
                expired_nudge = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET last_nudge_at=? WHERE id=?", (expired_nudge, aid))
                actions2 = app.watchdog.inspect_once()
                self.assertEqual(len(actions2), 1)
                self.assertEqual(actions2[0]["action"], "ESCALATE_STALL")
                self.assertEqual(app.store.task(task_id)["task"]["status"], "blocked")
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
