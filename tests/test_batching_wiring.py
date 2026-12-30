"""Batching wired into the live Slow Path (Phase 6 item 4)."""
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from super_agent.application.batch_collector import (
    BatchCollector,
    BatchingPolicy,
    map_batch_response,
)
from super_agent.application.context_builder import ThreadContextBuilder, estimate_tokens
from super_agent.application.evaluation import EvaluationPipeline
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.domain.mandates import effective_permission_ceiling
from super_agent.evaluation import run_batching_wiring_experiment
from super_agent.ports.models import SlowPathInput

REPO = "example/demo"
ACTOR = "alice"


class RecordingGateway:
    """In-process ModelGateway: answers per event_id and records every call."""

    model_name = "batch-recording"

    def __init__(self, *, fail=False, shuffle=False, drop_marker=None, latency=0.0):
        self.calls = []  # list of event_id lists (None for an unbatched call)
        self.bundles = []
        self.seen_max_tokens = []
        self.max_tokens = 1024
        self.fail = fail
        self.shuffle = shuffle
        self.drop_marker = drop_marker
        self.latency = latency
        self._lock = threading.Lock()

    def evaluate_trigger(self, prompt_bundle, slow_input):
        ids = prompt_bundle.get("event_ids")
        with self._lock:
            self.calls.append(list(ids) if ids else None)
            self.bundles.append(prompt_bundle)
            self.seen_max_tokens.append(self.max_tokens)
        if self.latency:
            time.sleep(self.latency)
        if self.fail:
            raise RuntimeError("simulated model outage")
        if not ids:
            return {"intent": "inspect", "reason": "single decision", "confidence": 0.9}
        triggers = {t["event_id"]: t for t in json.loads(prompt_bundle["user_prompt"])["triggers"]}
        items = [
            {"event_id": eid, "intent": "inspect", "reason": f"batched decision for {eid}",
             "confidence": 0.9, "subject": triggers[eid]["trigger"]["text"][:6]}
            for eid in ids
            if not (self.drop_marker and self.drop_marker in triggers[eid]["trigger"]["text"])
        ]
        if self.shuffle:
            items.reverse()
        return {"decisions": items}

    def sizes(self):
        return [len(ids) if ids else 1 for ids in self.calls]


def _config(**overrides):
    base = dict(step_delay=0, repository=REPO, allowed_actors=(ACTOR,), evaluator_mode="model_gateway",
                evaluator_fallback_to_rules=True, memory_enabled=False, workers=1)
    base.update(overrides)
    return Config(**base)


def _event(external_id, text="请开发登录页面", *, thread=None, actor=ACTOR):
    return {"source": "manual", "external_id": external_id, "repository": REPO, "actor": actor, "kind": "issue",
            "thread_key": thread or f"web:{external_id}", "text": text, "addressed": True}


def _run_together(count, fn):
    barrier = threading.Barrier(count)

    def one(index):
        barrier.wait()
        return fn(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(one, range(count)))


class BatchingConfigTests(unittest.TestCase):
    def test_defaults_and_policy(self):
        policy = BatchingPolicy.from_config(Config())
        self.assertTrue(policy.active)
        self.assertEqual((policy.wait_ms, policy.max_batch), (25.0, 4))
        self.assertFalse(BatchingPolicy.from_config(_config(batching_wait_ms=0)).active)
        self.assertFalse(BatchingPolicy.from_config(_config(batching_enabled=False)).active)
        self.assertFalse(BatchingPolicy.from_config(_config(batching_max_batch=1)).active)

    def test_invalid_values_are_rejected(self):
        for overrides in ({"batching_wait_ms": -1}, {"batching_wait_ms": 1001}, {"batching_enabled": "yes"},
                           {"batching_max_batch": 0}, {"batching_max_batch": 17},
                           {"batching_max_context_tokens": 10}, {"batching_max_context_tokens": 64001}):
            with self.subTest(**overrides), self.assertRaises(UserError):
                _config(**overrides)


class CollectorTests(unittest.TestCase):
    def _slow_input(self, event, config):
        return SlowPathInput(event=event, thread_context=None, permission_ceiling=effective_permission_ceiling(config),
                             auto_accept=False, proactive_kinds=())

    def _bundle(self, event, config):
        return ThreadContextBuilder.build_router_prompt_bundle(self._slow_input(event, config), token_budget=3200)

    def test_concurrent_evaluations_share_one_call(self):
        gateway = RecordingGateway()
        config = _config()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event(f"e{i}") for i in range(6)]

        decisions = _run_together(6, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(gateway.sizes(), [4, 2])
        self.assertEqual([d.decision for d in decisions], ["inspect"] * 6)
        for decision, event in zip(decisions, events):
            self.assertTrue(decision.reason.startswith("batched decision for "), decision.reason)
            self.assertEqual(decision.model, "batch-recording")
            self.assertEqual(decision.subject, event["text"][:6])
        snapshot = pipeline.batching_snapshot()
        self.assertEqual((snapshot["batch_calls"], snapshot["calls_saved"], snapshot["largest_batch"]), (2, 4, 4))
        self.assertEqual(snapshot["solo_calls"], 0)

    def test_results_follow_event_id_when_model_reorders(self):
        gateway = RecordingGateway(shuffle=True)
        config = _config()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event(f"e{i}", f"请开发功能{i}号") for i in range(3)]

        decisions = _run_together(3, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(gateway.sizes(), [3])
        self.assertEqual([d.subject for d in decisions], [e["text"][:6] for e in events])

    def test_missing_entry_degrades_only_that_event(self):
        gateway = RecordingGateway(drop_marker="DROPME")
        # The fake drops an entry only for a merged request. Flush as soon as all
        # three arrive, allowing scheduling delays under concurrent test load.
        config = _config(batching_max_batch=3, batching_wait_ms=1000)
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event("a", "请开发DROPME功能"), _event("b"), _event("c")]

        decisions = _run_together(3, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(gateway.sizes(), [3])
        dropped = decisions[0]
        self.assertIn("[fallback]", dropped.model)
        self.assertEqual(dropped.decision, "accepted")
        for decision in decisions[1:]:
            self.assertNotIn("[fallback]", decision.model)
        self.assertEqual(pipeline.batching_snapshot()["missing_results"], 1)

    def test_gateway_failure_degrades_each_event_independently(self):
        gateway = RecordingGateway(fail=True)
        config = _config()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event(f"e{i}") for i in range(5)]

        decisions = _run_together(5, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(len(decisions), 5)
        for decision in decisions:
            self.assertIn("[fallback]", decision.model)
            self.assertEqual(decision.decision, "accepted")
        self.assertGreaterEqual(pipeline.batching_snapshot()["failed_batches"], 1)

    def test_disabled_or_zero_wait_never_waits(self):
        for overrides in ({"batching_wait_ms": 0}, {"batching_enabled": False}, {"batching_max_batch": 1}):
            with self.subTest(**overrides):
                gateway = RecordingGateway()
                config = _config(**overrides)
                pipeline = EvaluationPipeline(model_gateway=gateway)
                events = [_event(f"e{i}") for i in range(4)]
                _run_together(4, lambda i: pipeline.evaluate(events[i], config))
                self.assertEqual(gateway.sizes(), [1, 1, 1, 1])
                self.assertIsNone(pipeline.batch_collector)

    def test_direct_intent_and_unparseable_prompt_bypass_the_batch(self):
        gateway = RecordingGateway()
        config = _config()
        collector = BatchCollector(gateway, BatchingPolicy.from_config(config))
        pause = _event("pause", "暂停")
        start = time.perf_counter()
        collector.evaluate_trigger(self._bundle(pause, config), self._slow_input(pause, config))
        self.assertLess(time.perf_counter() - start, 0.02)

        work = _event("work")
        collector.evaluate_trigger({"system_prompt": "s", "user_prompt": "not json"},
                                   self._slow_input(work, config))
        self.assertEqual(gateway.sizes(), [1, 1])

    def test_lone_event_keeps_original_prompt_and_waits_at_most_the_window(self):
        gateway = RecordingGateway()
        config = _config()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        event = _event("solo")
        bundle = self._bundle(event, config)

        start = time.perf_counter()
        pipeline.evaluate(event, config)
        elapsed = time.perf_counter() - start

        self.assertEqual(gateway.sizes(), [1])
        # Same prompt text, no batch envelope.
        self.assertEqual(gateway.calls, [None])
        self.assertGreaterEqual(elapsed, 0.02)
        self.assertLess(elapsed, 0.5)

    def test_router_and_tool_planner_sharing_a_model_still_batch_separately(self):
        gateway = RecordingGateway()
        config = _config(batching_max_batch=4, batching_wait_ms=250)
        collector = BatchCollector(gateway, BatchingPolicy.from_config(config))

        def run(index):
            role = "router" if index < 2 else "tool_planner"
            event = _event(str(index), "请开发" + role)
            return collector.bind(gateway, role).evaluate_trigger(
                self._bundle(event, config), self._slow_input(event, config))

        _run_together(4, run)
        self.assertEqual(gateway.sizes(), [2, 2])
        for bundle in gateway.bundles:
            entries = json.loads(bundle["user_prompt"])["triggers"]
            self.assertEqual(len({item["trigger"]["text"] for item in entries}), 1)

    def test_different_permission_boundaries_are_never_mixed(self):
        gateway = RecordingGateway()
        config = _config()
        collector = BatchCollector(gateway, BatchingPolicy.from_config(config))
        events = [_event("a"), _event("b")]

        def run(index):
            slow_input = self._slow_input(events[index], config)
            if index == 1:
                slow_input = SlowPathInput(event=slow_input.event, thread_context=None,
                                           permission_ceiling=("workspace.read",), auto_accept=False, proactive_kinds=())
            return collector.evaluate_trigger(self._bundle(events[index], config), slow_input)

        _run_together(2, run)
        self.assertEqual(gateway.sizes(), [1, 1])

    def test_context_budget_splits_large_batches(self):
        gateway = RecordingGateway()
        config = _config(batching_max_context_tokens=1000)
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event(f"e{i}", "请开发" + "很长的需求说明" * 12 + f"{i}") for i in range(5)]
        single_tokens = estimate_tokens(self._bundle(events[0], config)["user_prompt"])
        self.assertGreater(single_tokens * 3, 1000)

        decisions = _run_together(5, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(len(decisions), 5)
        self.assertGreater(len(gateway.calls), 1)
        # At most two large triggers fit the 1000-token budget; a leftover single trigger
        # is sent alone with its original prompt.
        self.assertTrue(all(size <= 2 for size in gateway.sizes()), gateway.calls)

    def test_output_tokens_scale_with_batch_and_are_restored(self):
        gateway = RecordingGateway()
        config = _config()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        _run_together(2, lambda i: pipeline.evaluate(_event(f"e{i}"), config))
        self.assertEqual(gateway.seen_max_tokens, [2048])
        self.assertEqual(gateway.max_tokens, 1024)

    def test_positional_fallback_when_model_omits_event_ids(self):
        members = [type("M", (), {"event_id": "e1"})(), type("M", (), {"event_id": "e2"})()]
        results = map_batch_response({"decisions": [{"intent": "ignore", "reason": "a"}, {"intent": "ignore", "reason": "b"}]}, members)
        self.assertEqual((results["e1"]["reason"], results["e2"]["reason"]), ("a", "b"))
        with self.assertRaises(ValueError):
            map_batch_response({"intent": "ignore", "reason": "single object"}, members)
        with self.assertRaises(ValueError):
            map_batch_response({"decisions": "not a list"}, members)


class RouterWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="sa-batch-")
        self.gateway = RecordingGateway()
        self.app = Application(Path(self.tmp.name) / "state", _config(), model_gateway=self.gateway)

    def tearDown(self):
        self.app.close()
        self.tmp.cleanup()

    def test_router_shares_one_model_call_across_threads(self):
        events = [_event(f"e{i}", f"请开发功能{i}") for i in range(4)]
        results = _run_together(4, lambda i: self.app.engine.receive(events[i]))

        self.assertEqual(self.gateway.sizes(), [4])
        for result in results:
            self.assertEqual(result["decision"], "inspect")
            self.assertTrue(result["task_id"])
        self.assertEqual(self.app.engine.batching_status()["calls_saved"], 3)

    def test_direct_interaction_never_waits_for_a_batch(self):
        first = self.app.engine.receive(_event("w", "请开发登录页面"))
        self.assertTrue(first["task_id"])
        before = len(self.gateway.calls)
        seen = self.app.engine.batching_status()["events"]

        answer = self.app.engine.receive({"source": "manual", "external_id": "p", "repository": REPO, "actor": ACTOR,
                                         "kind": "issue", "thread_key": "web:w", "text": "暂停", "addressed": True})

        self.assertEqual(answer["decision"], "answered")
        self.assertEqual(len(self.gateway.calls), before)
        # The direct interaction never reached the collector, so it never waited.
        self.assertEqual(self.app.engine.batching_status()["events"], seen)

    def test_same_thread_follow_up_is_rechecked_before_write(self):
        first = self.app.engine.receive(_event("t", "请开发登录页面", thread="web:t"))
        follow = {"source": "manual", "external_id": "t-2", "repository": REPO, "actor": ACTOR, "kind": "issue",
                  "thread_key": "web:t", "text": "请检查登录页面", "addressed": True}
        with self.app.store.tx(write=False) as db:
            before = db.execute("SELECT MAX(seq) AS seq FROM thread_events WHERE thread_id=?", (first["thread_id"],)).fetchone()["seq"]

        # Two follow-ups on one thread are judged together, but only one can be written against
        # the same thread revision; the other is re-evaluated before it is admitted.
        _run_together(2, lambda i: self.app.engine.receive(dict(follow, external_id=f"t-{i + 2}")))

        self.assertEqual(self.gateway.sizes()[1:], [2, 1])
        self.assertGreater(len(self.gateway.calls), 2)
        with self.app.store.tx(write=False) as db:
            count = db.execute("SELECT COUNT(*) AS n FROM thread_events WHERE thread_id=?", (first["thread_id"],)).fetchone()["n"]
        self.assertEqual(count, before + 2)


class MergedPromptTests(unittest.TestCase):
    def test_merged_prompt_carries_each_trigger_once(self):
        config = _config()
        gateway = RecordingGateway()
        pipeline = EvaluationPipeline(model_gateway=gateway)
        events = [_event("a", "请开发甲"), _event("b", "请检查乙")]
        _run_together(2, lambda i: pipeline.evaluate(events[i], config))

        self.assertEqual(gateway.sizes(), [2])
        bundle = gateway.bundles[0]
        payload = json.loads(bundle["user_prompt"])
        ids = {t["event_id"] for t in payload["triggers"]}
        self.assertEqual(len(ids), 2)
        texts = {t["trigger"]["text"] for t in payload["triggers"]}
        self.assertEqual(texts, {"请开发甲", "请检查乙"})
        for trigger in payload["triggers"]:
            self.assertNotIn("policy", trigger)
            self.assertNotIn("response_schema", trigger)
        self.assertEqual(len(payload["policy"]["permission_ceiling"]), len(effective_permission_ceiling(config)))
        self.assertIn("never mix context between triggers", bundle["system_prompt"])
        self.assertIn("contains 2 independent triggers", bundle["system_prompt"])
        self.assertEqual(bundle["event_ids"], [t["event_id"] for t in payload["triggers"]])


class BaselineExperimentTests(unittest.TestCase):
    def test_gateway_bound_and_arrival_schedule(self):
        for cap in (1, 2):
            report = run_batching_wiring_experiment(event_count=8, concurrency_limit=cap,
                                                    baseline_ms=0, candidate_ms=5,
                                                    arrivals_ms=[0] * 7 + [80], reverse=True)
            self.assertEqual(report.naive_peak, cap)
            self.assertTrue(1 <= report.batched_peak <= cap)
            for trace in report.timelines.values():
                self.assertGreaterEqual(trace["events"][-1]["enqueue_ms"], 79)
                self.assertTrue(all(r["response_ms"] > r["dispatch_ms"] for r in trace["requests"]))
        for cap in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                run_batching_wiring_experiment(concurrency_limit=cap)

    def test_wired_experiment_reports_fewer_calls(self):
        report = run_batching_wiring_experiment(
            lambda: _config(repository="eval/replay", allowed_actors=("eval-user", "eval-user-2", "eval-ci")), event_count=8)
        self.assertEqual(report.naive_calls, 8)
        self.assertLess(report.batched_calls, 8)
        self.assertGreaterEqual(report.largest_batch, 2)
        self.assertEqual(report.calls_saved, report.naive_calls - report.batched_calls)
        self.assertEqual(set(report.to_dict()), set(report.__dataclass_fields__))


if __name__ == "__main__":
    unittest.main()
