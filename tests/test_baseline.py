"""Phase 5 item 1: reproducible evaluation baseline tests."""
import json
import tempfile
import unittest
from pathlib import Path

from super_agent.config import Config
from super_agent.evaluation import (
    SYNTHETIC_CASES,
    BaselineReport,
    CaseResult,
    build_case,
    compare_reports,
    percentile_ms,
    run_baseline,
)
from super_agent.evaluation.baseline import CountingGateway
from super_agent.evaluation.batching_experiment import run_batching_experiment

REPO = "eval/replay"
ACTORS = ("eval-user", "eval-user-2", "eval-ci")


def _rules_config():
    return Config(
        repository=REPO, allowed_actors=ACTORS, workers=1, step_delay=0,
        executor_mode="simulation", evaluator_mode="rules",
        memory_enabled=False, auto_accept=False,
    )


def _model_config():
    return Config(
        repository=REPO, allowed_actors=ACTORS, workers=1, step_delay=0,
        executor_mode="simulation", evaluator_mode="model_gateway",
        evaluator_fallback_to_rules=True, memory_enabled=False, auto_accept=False,
    )


class SyntheticCorpusTests(unittest.TestCase):
    def test_scenario_coverage(self):
        scenarios = {c.scenario for c in SYNTHETIC_CASES}
        required = {
            "develop", "question", "progress", "inspect", "update",
            "conditional", "pause", "cancel", "github_ci", "model_fault",
            "authorization",
        }
        missing = required - scenarios
        self.assertFalse(missing, f"scenarios not covered: {sorted(missing)}")

    def test_multi_user_and_multi_thread_present(self):
        actors = {c.actor for c in SYNTHETIC_CASES}
        self.assertGreaterEqual(len(actors), 2)
        threads = {c.thread_key for c in SYNTHETIC_CASES if c.thread_key}
        self.assertGreaterEqual(len(threads), 4)

    def test_build_case_override(self):
        modified = build_case("dev-thread-a", text="修复一个缺陷", expected_intent="work")
        self.assertEqual(modified.text, "修复一个缺陷")
        self.assertEqual(modified.case_id, "dev-thread-a")
        self.assertEqual(modified.thread_key, "eval:thread-A")
        with self.assertRaises(KeyError):
            build_case("does-not-exist")

    def test_case_event_shape(self):
        event = SYNTHETIC_CASES[0].to_event(3)
        for key in ("source", "external_id", "repository", "actor", "kind", "text", "addressed"):
            self.assertIn(key, event)
        self.assertIn("eval-dev-thread-a-3", event["external_id"])


class MetricFunctionTests(unittest.TestCase):
    def test_percentile_ms(self):
        self.assertEqual(percentile_ms([], 95), 0.0)
        self.assertEqual(percentile_ms([5.0], 95), 5.0)
        values = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
        self.assertLessEqual(percentile_ms(values, 50), percentile_ms(values, 95))
        self.assertEqual(percentile_ms(values, 50), 5.0)
        self.assertEqual(percentile_ms(values, 95), 10.0)

    def test_case_result_flags(self):
        result = CaseResult(
            case_id="x", scenario="develop", expected_intent="work", actual_intent="work",
            expected_decision="accepted", actual_decision="accepted",
            expected_dispatch=True, actual_dispatch=True,
            expected_assoc=True, actual_assoc=True,
            decision_ms=1.0, receipt_ms=2.0, model_calls=0, tokens=0,
        )
        self.assertTrue(result.intent_correct)
        self.assertTrue(result.decision_correct)
        self.assertTrue(result.dispatch_correct)
        self.assertTrue(result.assoc_correct)
        # expected_decision=None is treated as always-correct.
        result.expected_decision = None
        result.actual_decision = "anything"
        self.assertTrue(result.decision_correct)
        # expected_assoc=False is treated as always-correct.
        result.expected_assoc = False
        result.actual_assoc = True
        self.assertTrue(result.assoc_correct)


class BaselineRunTests(unittest.TestCase):
    def test_full_replay_all_expectations_met(self):
        report = run_baseline(config_factory=_rules_config)
        self.assertEqual(report.sample_count, len(SYNTHETIC_CASES))
        metrics = report.metrics
        self.assertEqual(metrics["intent_accuracy"], 1.0)
        self.assertEqual(metrics["decision_accuracy"], 1.0)
        self.assertEqual(metrics["assoc_accuracy"], 1.0)
        self.assertEqual(metrics["dispatch_mismatch_rate"], 0.0)
        self.assertGreater(metrics["decision_ms_p95"], 0.0)
        self.assertGreater(metrics["receipt_ms_p95"], 0.0)
        # Rules path never calls a model.
        self.assertEqual(metrics["model_calls"], 0)

    def test_latency_percentiles_monotonic(self):
        report = run_baseline(config_factory=_rules_config, repeat=2)
        m = report.metrics
        self.assertLessEqual(m["decision_ms_p50"], m["decision_ms_p95"])
        self.assertLessEqual(m["receipt_ms_p50"], m["receipt_ms_p95"])
        self.assertEqual(m["repeat"], 2)

    def test_model_path_counts_calls_tokens_and_cost(self):
        report = run_baseline(
            config_factory=_model_config,
            gateway_factory=lambda: CountingGateway(tokens_per_call=100),
            unit_price=0.002,
        )
        self.assertGreater(report.metrics["model_calls"], 0)
        self.assertEqual(report.metrics["tokens"], report.metrics["model_calls"] * 100)
        self.assertAlmostEqual(report.metrics["cost_units"], report.metrics["tokens"] * 0.002, places=6)
        # No real paid model: gateway is our mock, decisions may differ from rules
        # expectations, but the run must not raise.

    def test_model_fault_falls_back_without_crash(self):
        report = run_baseline(
            config_factory=_model_config,
            gateway_factory=lambda: CountingGateway(fail=True),
            case_filter=lambda c: c.case_id in ("dev-thread-a", "qa-simple"),
        )
        decisions = {c["case_id"]: c["actual_decision"] for c in report.cases}
        self.assertEqual(decisions["dev-thread-a"], "accepted")
        self.assertEqual(decisions["qa-simple"], "clarify")

    def test_unauthorized_event_skips_model(self):
        """Fast Path rejects unauthorized events before any Slow Path call."""
        report = run_baseline(
            config_factory=_model_config,
            gateway_factory=lambda: CountingGateway(),
            case_filter=lambda c: c.case_id == "unauthorized",
        )
        self.assertEqual(report.metrics["model_calls"], 0)
        self.assertEqual(report.cases[0]["actual_decision"], "rejected")

    def test_case_filter_reduces_samples(self):
        report = run_baseline(
            config_factory=_rules_config,
            case_filter=lambda c: c.scenario == "progress",
        )
        self.assertEqual(report.sample_count, 2)
        self.assertTrue(all(c["scenario"] == "progress" for c in report.cases))

    def test_repeat_validation(self):
        with self.assertRaises(ValueError):
            run_baseline(config_factory=_rules_config, repeat=0)


class ReportSerializationTests(unittest.TestCase):
    def test_json_round_trip(self):
        report = run_baseline(config_factory=_rules_config)
        raw = report.to_json()
        data = json.loads(raw)
        self.assertEqual(data["schema_version"], 1)
        self.assertIn("environment", data)
        self.assertIn("latency_notes", data)
        restored = BaselineReport.from_json(raw)
        self.assertEqual(restored.sample_count, report.sample_count)
        self.assertEqual(restored.metrics, report.metrics)

    def test_compare_reports(self):
        before = run_baseline(config_factory=_rules_config)
        after = run_baseline(config_factory=_rules_config, repeat=2)
        diff = compare_reports(before, after)
        self.assertIn("intent_accuracy", diff)
        self.assertIn("receipt_ms_p95", diff)
        self.assertIn("model_calls", diff)
        for key, values in diff.items():
            self.assertIn("delta", values)
            self.assertIn("direction", values)
            self.assertEqual(values["before"], before.metrics[key])
            self.assertEqual(values["after"], after.metrics[key])

    def test_environment_recorded(self):
        report = run_baseline(config_factory=_rules_config)
        self.assertIn("python", report.environment)
        self.assertIn("platform", report.environment)
        self.assertIn("executor_mode", report.config_snapshot)
        self.assertTrue(report.generated_at)


class BatchingExperimentTests(unittest.TestCase):
    def test_batch_saves_model_calls(self):
        exp = run_batching_experiment()
        self.assertGreater(exp.eligible_count, 0)
        self.assertEqual(exp.naive_calls, exp.eligible_count)
        self.assertLess(exp.batched_calls, exp.naive_calls)
        self.assertEqual(exp.calls_saved, exp.naive_calls - exp.batched_calls)
        self.assertEqual(exp.batch_count, exp.batched_calls)
        self.assertEqual(exp.degraded, 0)

    def test_experiment_serializable(self):
        exp = run_batching_experiment()
        data = exp.to_dict()
        self.assertIn("calls_saved", data)
        self.assertIn("note", data)
        self.assertEqual(data["sample_count"], len(SYNTHETIC_CASES))


class CliTests(unittest.TestCase):
    def test_cli_output_file_and_compare(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory(prefix="eval-cli-") as tmp:
            base = Path(tmp) / "base.json"
            proc = subprocess.run(
                [sys.executable, "scripts/eval_baseline.py", "--output", str(base)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(base.exists())
            data = json.loads(base.read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], 1)

            proc2 = subprocess.run(
                [sys.executable, "scripts/eval_baseline.py", "--compare", str(base)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIn("comparison", proc2.stdout)
            self.assertIn("receipt_ms_p95", proc2.stdout)


if __name__ == "__main__":
    unittest.main()
