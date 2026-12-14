"""Phase 5 item 2: deterministic Slow-Path batching tests."""
import unittest

from super_agent.application.batching import (
    BatchableEvent,
    DIRECT_INTENTS,
    apply_batch_decisions,
    build_batches,
    is_batch_eligible,
    permission_boundary_of,
    to_batchable,
)
from super_agent.application.evaluation import EventDecision, FastPathEvaluator
from super_agent.config import Config

REPO = "eval/replay"
ACTOR = "eval-user"


def _config(**overrides):
    base = dict(
        repository=REPO, allowed_actors=(ACTOR,), workers=1, step_delay=0,
        executor_mode="simulation", evaluator_mode="rules", memory_enabled=False, auto_accept=False,
    )
    base.update(overrides)
    return Config(**base)


def _event(eid, text="fix a bug", thread="t1", actor=ACTOR, kind="comment", addressed=True, source="feishu"):
    return {
        "source": source, "external_id": eid, "repository": REPO, "actor": actor,
        "kind": kind, "text": text, "addressed": addressed,
        "thread_key": f"eval:{thread}" if thread else None,
    }


def _batchable(eid, seq, intent="work", thread="t1", actor=ACTOR, config=None):
    return to_batchable(_event(eid, thread=thread, actor=actor), intent, config or _config(), arrival_seq=seq)


class EligibilityTests(unittest.TestCase):
    def test_direct_intents_never_batched(self):
        cfg = _config()
        fast = FastPathEvaluator()
        for intent in DIRECT_INTENTS:
            evt = _event(f"direct-{intent}")
            decision = fast.evaluate(evt, cfg)
            self.assertFalse(
                is_batch_eligible(evt, intent, decision),
                f"direct intent {intent} must not wait for a batch",
            )

    def test_permission_rejection_not_batched(self):
        cfg = _config()
        evt = _event("unauthorized", actor="outsider")
        fast = FastPathEvaluator().evaluate(evt, cfg)
        self.assertEqual(fast.decision, "rejected")
        self.assertFalse(is_batch_eligible(evt, "work", fast))

    def test_subscription_target_not_batched(self):
        evt = _event("sub")
        fast = FastPathEvaluator().evaluate(evt, _config())
        self.assertFalse(is_batch_eligible(evt, "update", fast, subscription_target=True))

    def test_semantic_intents_are_eligible(self):
        cfg = _config()
        fast = FastPathEvaluator().evaluate(_event("sem"), cfg)
        for intent in ("work", "fresh", "inspect", "question", None):
            self.assertTrue(is_batch_eligible(_event("sem"), intent, fast))

    def test_unknown_intent_excluded_conservatively(self):
        evt = _event("unknown")
        fast = FastPathEvaluator().evaluate(evt, _config())
        self.assertFalse(is_batch_eligible(evt, "mystery", fast))


class BoundaryTests(unittest.TestCase):
    def test_permission_boundary_includes_repo_and_ceiling(self):
        cfg = _config()
        b = permission_boundary_of(_event("x"), cfg)
        self.assertEqual(b[0], REPO)
        self.assertIsInstance(b[1], tuple)

    def test_different_repositories_separate(self):
        cfg = _config()
        e1 = to_batchable(_event("r1"), "work", cfg, arrival_seq=0)
        e2 = dict(_event("r2"))
        e2["repository"] = "other/repo"
        e2 = to_batchable(e2, "work", _config(repository="other/repo"), arrival_seq=1)
        batches = build_batches([e1, e2])
        self.assertEqual(len(batches), 2)
        self.assertNotEqual(batches[0].permission_boundary, batches[1].permission_boundary)

    def test_different_permission_ceilings_separate(self):
        # Real executor mode lets us vary the ceiling via mandate_permissions;
        # simulation mode fixes the ceiling to simulation.execute only.
        base = dict(repository=REPO, allowed_actors=(ACTOR,), workers=1, step_delay=0,
                    evaluator_mode="rules", memory_enabled=False, auto_accept=False,
                    executor_mode="local_process", executor_command=("python", "-c", "pass"),
                    workspace_root=".")
        low = Config(**base, mandate_permissions=("workspace.read",))
        high = Config(**base, mandate_permissions=("workspace.read", "workspace.write"))
        e1 = to_batchable(_event("p1"), "work", low, arrival_seq=0)
        e2 = to_batchable(_event("p2"), "work", high, arrival_seq=1)
        self.assertNotEqual(e1.permission_boundary, e2.permission_boundary)
        batches = build_batches([e1, e2])
        self.assertEqual(len(batches), 2)


class GroupingTests(unittest.TestCase):
    def test_max_batch_cap(self):
        cfg = _config()
        events = [_batchable(f"e{i}", i, thread=None, config=cfg) for i in range(10)]
        batches = build_batches(events, max_batch=3)
        self.assertEqual(len(batches), 4)
        self.assertTrue(all(b.size <= 3 for b in batches))

    def test_token_budget_cap(self):
        cfg = _config()
        events = [_batchable(f"t{i}", i, thread=None, config=cfg) for i in range(6)]
        batches = build_batches(events, max_batch=100, max_context_tokens=100,
                               token_estimator=lambda e: 40)
        self.assertGreaterEqual(len(batches), 3)
        self.assertTrue(all(b.estimated_tokens <= 80 for b in batches))

    def test_same_thread_preserves_order_and_not_split(self):
        cfg = _config()
        events = [
            _batchable("a1", 0, thread="A", config=cfg),
            _batchable("b1", 1, thread="B", config=cfg),
            _batchable("a2", 2, thread="A", config=cfg),
            _batchable("a3", 3, thread="A", config=cfg),
        ]
        batches = build_batches(events, max_batch=3)
        # Thread A events (3) must stay together; B separated due to cap.
        thread_a_batches = [b for b in batches if any(e.thread_key == "eval:A" for e in b.events)]
        self.assertEqual(len(thread_a_batches), 1)
        a_events = [e for e in thread_a_batches[0].events if e.thread_key == "eval:A"]
        self.assertEqual([e.event_id for e in a_events], ["feishu:a1", "feishu:a2", "feishu:a3"])

    def test_arrival_order_within_batch(self):
        cfg = _config()
        events = [_batchable(f"o{i}", 10 - i, thread=None, config=cfg) for i in range(5)]
        batches = build_batches(events, max_batch=10)
        ids = [e.event_id for b in batches for e in b.events]
        self.assertEqual(ids, ["feishu:o4", "feishu:o3", "feishu:o2", "feishu:o1", "feishu:o0"])

    def test_invalid_limits_rejected(self):
        with self.assertRaises(ValueError):
            build_batches([], max_batch=0)
        with self.assertRaises(ValueError):
            build_batches([], max_context_tokens=0)
        with self.assertRaises(ValueError):
            build_batches([], max_wait_ms=1001)


class DecisionApplicationTests(unittest.TestCase):
    def test_one_call_per_batch_and_event_id_mapping(self):
        cfg = _config()
        events = [_batchable(f"m{i}", i, thread=None, config=cfg) for i in range(6)]
        batches = build_batches(events, max_batch=3)
        calls = []

        def decide_batch(group):
            calls.append(group)
            return {
                ev.event_id: {"decision": "inspect", "reason": "batch ok", "confidence": 0.9}
                for ev in group
            }

        decisions, report = apply_batch_decisions(batches, decide_batch)
        self.assertEqual(len(calls), len(batches))
        self.assertEqual(report.batched_calls, len(batches))
        self.assertEqual(report.naive_calls, 6)
        self.assertEqual(report.calls_saved, 6 - len(batches))
        self.assertEqual(len(decisions), 6)
        self.assertTrue(all(d.decision == "inspect" for d in decisions.values()))
        self.assertEqual(report.degraded, 0)

    def test_results_ordered_by_arrival_seq(self):
        cfg = _config()
        events = [_batchable(f"s{i}", i, thread=None, config=cfg) for i in range(4)]
        batches = build_batches(events, max_batch=10)

        def decide_batch(group):
            return {ev.event_id: {"decision": "inspect", "reason": "ok"} for ev in group}

        decisions, _ = apply_batch_decisions(batches, decide_batch)
        self.assertEqual(list(decisions.keys()), ["feishu:s0", "feishu:s1", "feishu:s2", "feishu:s3"])

    def test_partial_failure_degrades_only_one_event(self):
        cfg = _config()
        events = [_batchable(f"f{i}", i, thread=None, config=cfg) for i in range(3)]
        batches = build_batches(events, max_batch=10)

        def decide_batch(group):
            return {
                ev.event_id: (
                    {"decision": "inspect", "reason": "ok"}
                    if ev.event_id != "feishu:f1" else {"decision": "BOGUS"}
                )
                for ev in group
            }

        decisions, report = apply_batch_decisions(batches, decide_batch)
        self.assertEqual(report.degraded, 1)
        self.assertEqual(decisions["feishu:f0"].decision, "inspect")
        self.assertEqual(decisions["feishu:f2"].decision, "inspect")
        self.assertEqual(decisions["feishu:f1"].decision, "clarify")  # safe fallback

    def test_batch_level_failure_all_degrade_but_no_crash(self):
        cfg = _config()
        events = [_batchable(f"x{i}", i, thread=None, config=cfg) for i in range(3)]
        batches = build_batches(events, max_batch=10)

        def bad_batch(group):
            raise RuntimeError("model down")

        decisions, report = apply_batch_decisions(batches, bad_batch)
        self.assertEqual(report.degraded, 3)
        self.assertEqual(len(decisions), 3)

    def test_single_fallback_used_for_missing_entry(self):
        cfg = _config()
        events = [_batchable("sf", 0, thread=None, config=cfg)]
        batches = build_batches(events)

        def decide_batch(group):
            return {}  # missing decision

        def single(ev):
            return EventDecision("ignored", "single fallback", model="single")

        decisions, report = apply_batch_decisions(batches, decide_batch, single_fallback=single)
        self.assertEqual(decisions["feishu:sf"].decision, "ignored")
        self.assertEqual(report.degraded, 1)

    def test_revision_check_rejects_stale_event(self):
        cfg = _config()
        events = [_batchable(f"r{i}", i, thread=None, config=cfg) for i in range(2)]
        batches = build_batches(events, max_batch=10)

        def decide_batch(group):
            return {ev.event_id: {"decision": "inspect", "reason": "ok"} for ev in group}

        decisions, report = apply_batch_decisions(
            batches, decide_batch,
            revision_check=lambda ev: ev.event_id != "feishu:r1",
        )
        self.assertNotIn("feishu:r1", decisions)
        self.assertEqual(report.revision_rejected, 1)

    def test_report_serializable(self):
        cfg = _config()
        events = [_batchable(f"j{i}", i, thread=None, config=cfg) for i in range(2)]
        batches = build_batches(events)

        def decide_batch(group):
            return {ev.event_id: {"decision": "inspect", "reason": "ok"} for ev in group}

        _, report = apply_batch_decisions(batches, decide_batch)
        data = report.to_dict()
        self.assertIn("calls_saved", data)
        self.assertIn("batches", data)
        self.assertEqual(data["event_count"], 2)


if __name__ == "__main__":
    unittest.main()
