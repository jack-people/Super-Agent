"""Phase 5 item 3: many-to-many subscription fan-out policy tests."""
import unittest

from super_agent.application.subscription_policy import (
    EXCLUSIVE_WRITE,
    OBSERVATION,
    SubscriptionView,
    classify_event,
    dedupe_key,
    eligible_subscribers,
    fanout,
    lifecycle_check,
    write_has_ambiguous_targets,
)


def _sub(sid, thread="t1", worker="w1", actor="alice", repo="org/repo",
         cursor=1, status="active", event_filter="*", attempt=1, astatus="running"):
    return SubscriptionView(
        subscription_id=sid, thread_id=thread, assignment_id=f"a-{sid}",
        worker_id=worker, actor=actor, repository=repo,
        cursor_seq=cursor, status=status, event_filter=event_filter,
        attempt_no=attempt, assignment_status=astatus,
    )


def _event(kind="comment", intent_text="", actor="alice", source="feishu", read_only=False):
    return {
        "source": source, "external_id": "e1", "repository": "org/repo",
        "actor": actor, "kind": kind, "text": intent_text, "addressed": True,
        "read_only": read_only,
    }


class ClassificationTests(unittest.TestCase):
    def test_ci_is_observation(self):
        self.assertEqual(classify_event(_event(kind="ci"), None), OBSERVATION)

    def test_question_is_observation(self):
        self.assertEqual(classify_event(_event(), "question"), OBSERVATION)

    def test_write_intents_are_exclusive(self):
        for intent in ("work", "fresh", "update", "resume", "restart", "manage", "inspect"):
            self.assertEqual(classify_event(_event(), intent), EXCLUSIVE_WRITE, intent)

    def test_direct_intents_not_writes(self):
        for intent in ("progress", "cancel", "pause", "release", "mixed"):
            self.assertEqual(classify_event(_event(), intent), OBSERVATION, intent)

    def test_unknown_write_defaults_exclusive(self):
        self.assertEqual(classify_event(_event(), "mystery"), EXCLUSIVE_WRITE)


class FanoutTests(unittest.TestCase):
    def test_observation_broadcasts_to_all_active(self):
        subs = [_sub("s1", worker="w1", cursor=1), _sub("s2", worker="w2", cursor=2)]
        kind, targets = fanout(subs, _event(kind="ci"), None)
        self.assertEqual(kind, OBSERVATION)
        self.assertEqual([t.worker_id for t in targets], ["w1", "w2"])

    def test_exclusive_write_targets_exactly_one(self):
        subs = [_sub("s1", worker="w1", cursor=1), _sub("s2", worker="w2", cursor=2)]
        kind, targets = fanout(subs, _event(), "update")
        self.assertEqual(kind, EXCLUSIVE_WRITE)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].worker_id, "w2")  # highest cursor

    def test_write_never_broadcast_even_with_many_subscribers(self):
        subs = [_sub(f"s{i}", worker=f"w{i}", cursor=i) for i in range(6)]
        kind, targets = fanout(subs, _event(), "work")
        self.assertEqual(kind, EXCLUSIVE_WRITE)
        self.assertEqual(len(targets), 1, "a write instruction must never reach multiple workers")

    def test_ambiguous_write_detected(self):
        subs = [_sub("s1"), _sub("s2", worker="w2")]
        self.assertTrue(write_has_ambiguous_targets(subs, _event(), "resume"))
        self.assertFalse(write_has_ambiguous_targets(subs, _event(kind="ci"), None))

    def test_no_active_subscription(self):
        subs = [_sub("s1", status="closed")]
        kind, targets = fanout(subs, _event(kind="ci"), None)
        self.assertEqual(targets, [])
        self.assertEqual(kind, OBSERVATION)

    def test_thread_scoping(self):
        subs = [_sub("s1", thread="t1"), _sub("s2", thread="t2")]
        _, targets = fanout(subs, _event(kind="ci"), None, thread_id="t1")
        self.assertEqual([t.subscription_id for t in targets], ["s1"])

    def test_event_filter_applied(self):
        subs = [_sub("s1", event_filter="ci"), _sub("s2", event_filter="comment")]
        _, targets = fanout(subs, _event(kind="ci"), None)
        self.assertEqual([t.subscription_id for t in targets], ["s1"])

    def test_repository_isolation(self):
        subs = [_sub("s1", repo="org/repo"), _sub("s2", repo="other/repo")]
        _, targets = fanout(subs, _event(kind="ci"), None)
        self.assertEqual([t.subscription_id for t in targets], ["s1"])

    def test_cross_channel_identity_requires_mapping(self):
        subs = [_sub("s1", actor="feishu:ou_alice")]
        gh = _event(kind="ci", actor="alice-gh", source="github")
        # No mapping -> no delivery.
        self.assertEqual(eligible_subscribers(subs, gh), [])
        # Explicit mapping -> delivered.
        _, targets = fanout(subs, gh, None, identity_map={"feishu:ou_alice": "alice-gh"})
        self.assertEqual([t.subscription_id for t in targets], ["s1"])

    def test_same_actor_delivery(self):
        subs = [_sub("s1", actor="alice")]
        self.assertEqual(len(eligible_subscribers(subs, _event(actor="alice"))), 1)

    def test_ordering_by_cursor(self):
        subs = [_sub("s-late", worker="w2", cursor=5), _sub("s-early", worker="w1", cursor=2)]
        _, targets = fanout(subs, _event(kind="ci"), None)
        self.assertEqual([t.subscription_id for t in targets], ["s-early", "s-late"])


class LifecycleTests(unittest.TestCase):
    def test_active_delivers(self):
        self.assertEqual(lifecycle_check(_sub("s1")).action, "deliver")

    def test_inactive_unsubscribes(self):
        self.assertEqual(lifecycle_check(_sub("s1", status="closed")).action, "unsubscribe")

    def test_assignment_not_running_expires(self):
        self.assertEqual(lifecycle_check(_sub("s1", astatus="completed")).action, "expire")

    def test_stale_attempt_expires(self):
        self.assertEqual(lifecycle_check(_sub("s1", attempt=1), current_attempt=2).action, "expire")

    def test_independent_cursors(self):
        s1 = _sub("s1", cursor=10)
        s2 = _sub("s2", cursor=3)
        self.assertNotEqual(s1.cursor_seq, s2.cursor_seq)
        self.assertEqual(lifecycle_check(s1).action, "deliver")
        self.assertEqual(lifecycle_check(s2).action, "deliver")

    def test_dedupe_key_per_thread(self):
        self.assertEqual(dedupe_key("t1", "e1"), ("t1", "e1"))
        self.assertNotEqual(dedupe_key("t1", "e1"), dedupe_key("t2", "e1"))

    def test_serialization(self):
        sub = _sub("s1")
        self.assertEqual(sub.to_dict()["worker_id"], "w1")
        decision = lifecycle_check(sub)
        self.assertEqual(decision.to_dict()["action"], "deliver")


class FanoutExperimentTests(unittest.TestCase):
    def test_fanout_experiment_invariants(self):
        from super_agent.evaluation import run_fanout_experiment

        exp = run_fanout_experiment()
        self.assertEqual(exp.observation_scenarios, exp.observation_full_coverage)
        self.assertEqual(exp.write_scenarios, exp.write_single_target)
        self.assertEqual(exp.write_ambiguous_detected, exp.write_scenarios)
        self.assertEqual(exp.observation_scenarios, 5)
        data = exp.to_dict()
        self.assertIn("note", data)


if __name__ == "__main__":
    unittest.main()
