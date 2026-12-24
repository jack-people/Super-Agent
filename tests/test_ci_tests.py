"""Exercise reporting without running another whole suite inside a test."""
import csv
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.ci_tests import load_suite, run_tests, summary


class TimingTests(unittest.TestCase):
    def test_outcomes_and_nested_failures_propagate(self):
        class Samples(unittest.TestCase):
            def test_ok(self):
                with self.subTest(item=1):
                    self.assertTrue(True)

            def test_failed(self):
                self.fail("expected test failure")

            def test_subtest(self):
                with self.subTest(item=2):
                    self.fail("failed subtest")

            @unittest.skip("demo")
            def test_skipped(self):
                pass

            def test_error(self):
                raise RuntimeError("expected error")

            @unittest.expectedFailure
            def test_expected(self):
                self.fail("known")

            @unittest.expectedFailure
            def test_unexpected(self):
                pass

        output = StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Samples)
        with patch("scripts.ci_tests.os.environ", {}):
            self.assertEqual(run_tests(suite, "related", output, StringIO()), 1)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(row["seconds"] >= 0 and row["suite"] == "related" for row in rows))
        self.assertEqual({row["test"].split(".")[-1]: row["status"] for row in rows}, {
            "test_ok": "passed", "test_failed": "failed", "test_subtest": "failed",
            "test_skipped": "skipped", "test_error": "error", "test_expected": "expected_failure",
            "test_unexpected": "unexpected_success",
        })

    def test_time_includes_teardown(self):
        class Sample(unittest.TestCase):
            def runTest(self):
                self.addCleanup(lambda: times.append(2.5))

        times = [1.0]
        output = StringIO()
        suite = unittest.TestSuite([Sample()])
        with patch("scripts.ci_tests.time.perf_counter", side_effect=lambda: times[-1]):
            self.assertEqual(run_tests(suite, "quick", output, StringIO()), 0)
        self.assertEqual(json.loads(output.getvalue())["seconds"], 1.5)

    def test_summary_reports_slowest_and_keeps_all_rows(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            rows = [dict(test=f"sample_{i}", status="passed", seconds=i / 10) for i in range(18)]
            (directory / "sa-quick.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            for suite in ("dashboard", "services"):
                (directory / f"sa-{suite}.jsonl").write_text(
                    json.dumps(dict(test="another_case", status="failed", seconds=2)), encoding="utf-8-sig")
            markdown = StringIO()
            summary(directory, markdown)
            self.assertIn("20 cases, 2 failed", markdown.getvalue())
            self.assertNotIn("sample_0 ", markdown.getvalue())
            with (directory / "test-times.csv").open(encoding="utf-8-sig", newline="") as f:
                actual = list(csv.DictReader(f))
            self.assertEqual(len(actual), 20)
            self.assertEqual(actual[0]["test"], "another_case")
            self.assertEqual(actual[-1]["test"], "sample_0")

    def test_invalid_selection_cannot_silently_pass(self):
        for modules in ([], ["../test_model_management"], ["test_missing_module"], "test_limits"):
            with self.assertRaises(ValueError):
                load_suite("related", modules)
        with self.assertRaises(ValueError):
            run_tests(unittest.TestSuite(), "quick", StringIO(), StringIO())
