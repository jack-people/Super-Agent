"""Capacity report contracts. These checks never launch the optional live lab."""
import unittest
from unittest.mock import patch

from tests.capacity_drill import duration, postgres_env, summarize, verify
from tests.capacity_report import table


def fixture(number):
    return dict(receipt_id=str(number), status="completed", task_id=f"task{number}", event_id=f"event{number}",
                state="ready_for_review", assignment="succeeded", artifact="a", owner="a",
                notification="delivered", charge="settled", tokens=21, disputed=False,
                nano_usd=25000, reconciliation="matched", created_at="2026-01-01T00:00:00.000+00:00",
                completed_at="2026-01-01T00:00:00.050+00:00", queued="2026-01-01T00:00:00.040+00:00",
                started_at="2026-01-01T00:00:00.140+00:00", ended_at="2026-01-01T00:00:00.390+00:00",
                ordering_key="topic", sequence=number)


class Capacity(unittest.TestCase):
    def test_only_test_postgres_environment_is_used_and_restored_on_error(self):
        env = {"PGSERVICE": "other", "EMPTY": ""}
        with patch("tests.capacity_drill.os.environ", env):
            with self.assertRaises(RuntimeError), postgres_env({"PGCONNECT_TIMEOUT": "3", "EMPTY": "changed"}):
                self.assertEqual(env, {"EMPTY": "", "PGCONNECT_TIMEOUT": "3"})
                raise RuntimeError()
        self.assertEqual(env, {"PGSERVICE": "other", "EMPTY": ""})

    def test_report_requires_finished_run_and_ignores_warmup(self):
        rounds = [dict(scenario="hot", apis=1, workers=2, delay_ms=100, clients=8, iteration=i,
                       successes=7, status={"200": 7, "429": 1}, success_per_s=40,
                       latency_ms={"p50": 1, "p95": value, "p99": 5000})
                  for i, value in enumerate([999, 52, 43, 20])]
        inputs = [dict(scenario="environment"), *rounds, dict(scenario="passed")]
        self.assertIn("8 21 24 3 1 43 5000 40", list(table(inputs))[1])
        for incomplete in (inputs[:-1], inputs[:3] + inputs[-1:], inputs[:1] + inputs[-1:]):
            with self.assertRaises(ValueError):
                list(table(incomplete))

    def test_rate_report_does_not_include_earlier_tasks(self):
        inputs = [dict(scenario="environment")]
        for workers, rate in ((1, 1), (2, 1), (2, 2), (4, 1), (4, 2)):
            inputs.append(dict(scenario="paced", workers=workers, rate=rate, status={"202": 12 * rate},
                               completed_at_cutoff=10, depth=[dict(queued=3, ready=50), dict(queued=1, ready=60)],
                               peak_reservations=1, latency_ms={"p95": 45}, queue_ms={"p95": 316}, drain_s=1.5))
        inputs.append(dict(scenario="passed"))
        self.assertEqual(list(table(inputs))[-1], "4 2 24 10 3 1 1 45 316 1.5")

    def test_rejections_never_improve_success_latency(self):
        samples = [(202, {}, i, 0) for i in range(1, 101)] + [(429, {}, 0, 0)] * 100 + [(503, {}, 1, 0)]
        report = summarize(samples, 202)
        self.assertEqual(report["latency_ms"], {"p50": 50, "p95": 95, "p99": 99})
        self.assertEqual(report["status"], {202: 100, 429: 100, 503: 1})
        for bad in ([], [(429, {}, 0, 0)], samples + [(500, {}, 1, 0)]):
            with self.assertRaises(AssertionError):
                summarize(bad, 202)

    def test_distinguishes_routing_queue_and_execution(self):
        stats = verify([fixture(1), fixture(2)], ["1", "2"], True)
        self.assertEqual([stats[k]["p95"] for k in ("route_ms", "queue_ms", "execution_ms", "completion_ms")],
                         [50, 100, 250, 390])
        self.assertEqual((stats["tokens"], stats["nano_usd"]), (42, 50000))
        with self.assertRaises(AssertionError):
            duration([fixture(1)], "ended_at", "started_at")

    def test_stop_on_missing_duplicate_delivery_or_cost_drift(self):
        for bad in (dict(task_id="task1"), dict(receipt_id="1"), dict(state="failed"), dict(artifact="old"),
                    dict(notification="pending"), dict(reconciliation="unknown"), dict(disputed=True),
                    dict(charge="pending"), dict(tokens=22), dict(nano_usd=0)):
            with self.subTest(change=bad), self.assertRaises(AssertionError):
                verify([fixture(1), dict(fixture(2), **bad)], ["1", "2"], True)
        with self.assertRaises(AssertionError):
            verify([fixture(1)], ["1", "2"], True)

    def test_question_order_is_persisted_sequence_not_client_order(self):
        rows = [dict(fixture(n), task_id=None) for n in (2, 1)]
        verify(rows, ["1", "2"], False)
        for bad in (dict(sequence=3), dict(ordering_key="other"), dict(task_id="unexpected"),
                    dict(completed_at="2026-01-01T00:00:00.010+00:00")):
            with self.subTest(change=bad), self.assertRaises(AssertionError):
                verify([dict(rows[0], **bad), rows[1]], ["1", "2"], False)
