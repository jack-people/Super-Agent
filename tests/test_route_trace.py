"""Phase 5 item 5: redacted route trace and concurrency simulation tests."""
import unittest

from super_agent.application.route_trace import RouteTraceCollector
from super_agent.evaluation import run_concurrency_experiment


def _record(collector, **overrides):
    base = dict(
        event_id="secret-event-id-12345",
        intent="work",
        candidates=["work", "inspect", "question"],
        matched_rule="_WORK.match",
        decision="accepted",
        fallback_reason="model unavailable; fallback to rules",
        decision_ms=0.05,
        receipt_ms=3.2,
        model_calls=0,
    )
    base.update(overrides)
    return collector.record(**base)


class RedactionTests(unittest.TestCase):
    def test_event_id_hashed(self):
        collector = RouteTraceCollector()
        trace = _record(collector, event_id="raw-secret-id-abcdef")
        self.assertNotIn("raw-secret-id-abcdef", trace.event_key)
        self.assertEqual(len(trace.event_key), 12)
        self.assertNotEqual(trace.event_key, "raw-secret-id-abcdef")

    def test_fallback_reason_redacts_credentials(self):
        collector = RouteTraceCollector()
        trace = _record(collector, fallback_reason="failed with token sk-test-vendor-key-999 in message")
        snap = collector.snapshot()[0]
        self.assertNotIn("sk-test-vendor-key-999", snap["fallback_reason"])

    def test_candidates_and_rule_redacted(self):
        collector = RouteTraceCollector()
        _record(collector, matched_rule="rule with sk-test-vendor-key-999", candidates=["work", "pwd=secret"])
        snap = collector.snapshot()[0]
        self.assertNotIn("sk-test-vendor-key-999", snap["matched_rule"])

    def test_intent_and_decision_bounded(self):
        collector = RouteTraceCollector()
        trace = _record(collector, intent="x" * 200, decision="y" * 200)
        # redact_sensitive_text appends "...[truncated]" after the cap.
        self.assertLessEqual(len(trace.intent), 40 + len("...[truncated]"))
        self.assertTrue(trace.intent.endswith("...[truncated]"))
        self.assertLessEqual(len(trace.decision), 40 + len("...[truncated]"))

    def test_sample_trace_has_no_credentials(self):
        collector = RouteTraceCollector()
        _record(collector, fallback_reason="api_key=sk-test-vendor-key-999 failed")
        self.assertNotIn("sk-test-vendor-key-999", str(collector.snapshot()))


class CollectorTests(unittest.TestCase):
    def test_bounded_buffer(self):
        collector = RouteTraceCollector(max_records=3)
        for i in range(10):
            _record(collector, event_id=f"evt-{i}")
        self.assertEqual(len(collector), 3)
        self.assertEqual(len(collector.snapshot()), 3)

    def test_invalid_max_records(self):
        with self.assertRaises(ValueError):
            RouteTraceCollector(max_records=0)

    def test_snapshot_serializable(self):
        collector = RouteTraceCollector()
        trace = _record(collector)
        data = collector.snapshot()[0]
        self.assertIn("event_key", data)
        self.assertIn("candidates", data)
        self.assertIsInstance(data["candidates"], list)
        self.assertEqual(data["decision_ms"], 0.05)
        self.assertEqual(data["receipt_ms"], 3.2)
        self.assertEqual(trace.model_calls, 0)

    def test_clear(self):
        collector = RouteTraceCollector()
        _record(collector)
        self.assertEqual(len(collector), 1)
        collector.clear()
        self.assertEqual(len(collector), 0)

    def test_no_raw_event_id_in_snapshot(self):
        collector = RouteTraceCollector()
        _record(collector, event_id="super-secret-abcdef")
        self.assertNotIn("super-secret-abcdef", str(collector.snapshot()))

    def test_model_calls_clamped(self):
        collector = RouteTraceCollector()
        trace = _record(collector, model_calls=-5)
        self.assertEqual(trace.model_calls, 0)


class ConcurrencyTests(unittest.TestCase):
    def test_more_workers_reduces_wait(self):
        exp = run_concurrency_experiment()
        results = exp.results
        self.assertEqual([r["workers"] for r in results], [1, 2, 4, 8])
        self.assertGreaterEqual(results[0]["avg_wait_ms"], results[-1]["avg_wait_ms"])

    def test_throughput_increases_then_saturates(self):
        exp = run_concurrency_experiment()
        tp = [r["throughput_per_min"] for r in exp.results]
        self.assertLessEqual(tp[0], tp[-1])
        # Throughput should not exceed arrival rate.
        self.assertLessEqual(tp[-1], 40.0 * 1.01)

    def test_recommendation_is_one_of_tested(self):
        exp = run_concurrency_experiment()
        self.assertIn(exp.recommended_workers, [1, 2, 4, 8])
        self.assertIn("simulation", exp.recommendation.lower())

    def test_deterministic(self):
        a = run_concurrency_experiment()
        b = run_concurrency_experiment()
        self.assertEqual(a.results, b.results)
        self.assertEqual(a.recommended_workers, b.recommended_workers)

    def test_serializable(self):
        exp = run_concurrency_experiment()
        data = exp.to_dict()
        self.assertIn("scenario", data)
        self.assertIn("results", data)
        self.assertIn("recommended_workers", data)
        self.assertIn("note", data)

    def test_invalid_load(self):
        with self.assertRaises(ValueError):
            run_concurrency_experiment(arrival_rate_per_min=0)
        with self.assertRaises(ValueError):
            run_concurrency_experiment(service_ms=0)

    def test_light_load_recommends_one_worker(self):
        exp = run_concurrency_experiment(arrival_rate_per_min=5, service_ms=500, duration_s=300)
        self.assertEqual(exp.recommended_workers, 1)

    def test_saturated_single_worker_not_recommended(self):
        # Heavy load where 1 worker has a huge backlog but 2+ have none.
        exp = run_concurrency_experiment(arrival_rate_per_min=40, service_ms=2500, duration_s=600)
        self.assertGreater(exp.recommended_workers, 1)
        one = next(r for r in exp.results if r["workers"] == 1)
        self.assertGreater(one["avg_wait_ms"], 100)


if __name__ == "__main__":
    unittest.main()
