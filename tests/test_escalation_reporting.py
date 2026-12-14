"""Phase 4 item 4: escalation reporting is transparent, deduped, and redacted."""
from __future__ import annotations

import json
import unittest

from super_agent.application.reporting import ReportFormatter, RestrainedReportingPolicy
from super_agent.watchdog.service import describe_watchdog_action, normalize_error_signature


def _outbox(payload, *, topic="watchdog.action", oid="outbox-1"):
    return {"id": oid, "topic": topic, "aggregate_id": payload.get("ticket_id", "t1")}


class EscalationReportingTests(unittest.TestCase):
    def test_automatic_recovery_is_silent(self):
        policy = RestrainedReportingPolicy()
        for action in ("RECOVER", "RECOVER_BACKOFF", "NUDGE"):
            d = policy.evaluate(_outbox({"action": action}), {"action": action, "task_status": "queued"})
            self.assertFalse(d.should_notify, action)
            self.assertEqual(d.severity, "silent", action)

    def test_escalation_notifies_with_reason_and_actions(self):
        policy = RestrainedReportingPolicy()
        payload = {
            "action": "ESCALATE_DEADLOCK", "task_status": "blocked", "ticket_id": "t1",
            "attempt": 2, "error": "repeated failure", "failure_category": "loop",
            "reason": "same failure repeated twice", "actions_taken": "已停止任务。",
            "next_step": "请人工排查根因。", "dedupe_token": "loop:repeated",
        }
        d = policy.evaluate(_outbox(payload), payload)
        self.assertTrue(d.should_notify)
        self.assertEqual(d.milestone, "blocked")
        self.assertIn("attempt-2", d.dedupe_scope)
        self.assertIn("loop:repeated", d.dedupe_scope)

        envelope, rendered = ReportFormatter.format_notification(d, _outbox(payload), payload)
        self.assertIn("诊断原因", rendered)
        self.assertIn("已采取动作", rendered)
        self.assertIn("已停止任务", rendered)
        self.assertIn("下一步", rendered)

    def test_same_anomaly_dedupes_but_different_attempt_does_not(self):
        policy = RestrainedReportingPolicy()
        base = {"action": "ESCALATE_LOOP", "task_status": "blocked", "ticket_id": "t1",
                "attempt": 1, "dedupe_token": "loop:repeat"}
        d1 = policy.evaluate(_outbox(base, oid="o1"), base)
        d2 = policy.evaluate(_outbox(base, oid="o2"), base)
        self.assertEqual(d1.dedupe_scope, d2.dedupe_scope)  # same anomaly -> one delivery
        recovered = dict(base, attempt=2)  # after recovery a new attempt -> re-notify
        d3 = policy.evaluate(_outbox(recovered, oid="o3"), recovered)
        self.assertNotEqual(d1.dedupe_scope, d3.dedupe_scope)

    def test_feishu_card_shows_cause_action_next_step(self):
        policy = RestrainedReportingPolicy()
        payload = {
            "action": "ESCALATE_STALL", "task_status": "blocked", "ticket_id": "t1",
            "attempt": 1, "error": "stalled", "block_reason": "no progress",
            "actions_taken": "已停止任务。", "next_step": "请查看执行记录。",
        }
        d = policy.evaluate(_outbox(payload), payload)
        envelope, _ = ReportFormatter.format_notification(d, _outbox(payload), payload)
        body = envelope["feishu_card"]["elements"][0]["content"]
        self.assertIn("已处理", body)
        self.assertIn("已停止任务", body)
        self.assertIn("下一步", body)

    def test_escalation_narrative_is_defined_for_all_actions(self):
        for action in ("RECOVER", "RECOVER_BACKOFF", "NUDGE", "ESCALATE", "ESCALATE_LOOP",
                       "ESCALATE_DRIFT", "ESCALATE_STALL", "ESCALATE_DEADLOCK",
                       "ESCALATE_AUTH", "ESCALATE_CANCEL", "ESCALATE_CONCURRENT"):
            taken, nxt = describe_watchdog_action(action, 30)
            self.assertTrue(taken, action)
            self.assertTrue(nxt, action)

    def test_dedupe_token_is_stable_and_normalized(self):
        # dedupe_token is built from failure_category + the fixed watchdog reason,
        # which contains no volatile data; the normalizer still strips hex/PIDs.
        a = normalize_error_signature("loop:watchdog: repetitive log loop at 0xabc123def456")
        b = normalize_error_signature("loop:watchdog: repetitive log loop at 0xfff000aaa111")
        self.assertEqual(a, b)
        self.assertEqual(a, normalize_error_signature(a))

    def test_secret_like_text_is_redacted_in_escalation(self):
        policy = RestrainedReportingPolicy()
        payload = {
            "action": "ESCALATE", "task_status": "blocked", "ticket_id": "t1", "attempt": 1,
            "reason": "key sk-test-vendor-key-999 failed", "error": "boom",
        }
        d = policy.evaluate(_outbox(payload), payload)
        _, rendered = ReportFormatter.format_notification(d, _outbox(payload), payload)
        self.assertNotIn("sk-test-vendor-key-999", rendered)


if __name__ == "__main__":
    unittest.main()
