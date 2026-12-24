"""Run unittest selections and combine per-case timings into an Actions report."""
import argparse
import csv
from io import StringIO
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.ci_changes import QUICK


class TimedResult(unittest.TextTestResult):
    """Measure a unittest test method including setup, subtests, teardown and cleanups."""
    def __init__(self, *args, output, suite, **kwargs):
        super().__init__(*args, **kwargs)
        self.output = output
        self.suite = suite

    def startTest(self, test):
        super().startTest(test)
        self.current_id = test.id()
        self.started = time.perf_counter()
        self.status = "passed"

    def addError(self, test, err):
        self.status = "error"
        super().addError(test, err)

    def addFailure(self, test, err):
        self.status = "failed"
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.status = "failed"
        super().addSubTest(test, subtest, err)

    def addSkip(self, test, reason):
        if test.id() == getattr(self, "current_id", None):
            self.status = "skipped"
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self.status = "expected_failure"
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self.status = "unexpected_success"
        super().addUnexpectedSuccess(test)

    def stopTest(self, test):
        elapsed = time.perf_counter() - self.started
        row = dict(suite=self.suite, test=test.id(), status=self.status, seconds=round(elapsed, 6))
        print(json.dumps(row), file=self.output, flush=True)
        super().stopTest(test)


def load_suite(scope, modules):
    loader = unittest.TestLoader()
    directory = ROOT / "tests"
    if scope == "full":
        return loader.discover(str(directory))
    if not isinstance(modules, list) or not modules:
        raise ValueError("Missing test selection")
    sys.path.insert(0, str(directory))
    suite = unittest.TestSuite()
    for name in sorted(set(modules)):
        if not name.isidentifier() or not name.startswith("test") or not (directory / (name + ".py")).is_file():
            raise ValueError("Invalid test module")
        suite.addTests(loader.loadTestsFromName(name))
    return suite


def run_tests(suite, scope, output, stream=None):
    if not suite.countTestCases():
        raise ValueError("No tests collected")

    def result_factory(*args, **kwargs):
        return TimedResult(*args, output=output, suite=scope, **kwargs)

    result = unittest.TextTestRunner(resultclass=result_factory, stream=stream).run(suite)
    for test, _ in result.failures + result.errors:
        if os.environ.get("GITHUB_ACTIONS"):
            print("::error::Test failed: " + clean_name(test.id()))
    return 0 if result.wasSuccessful() else 1


def clean_name(value):
    return re.sub(r"[^\w.: -]", "_", value).strip(" -")[:300]


def summary(directory, stream):
    rows = []
    for suite in ("quick", "related", "full", "dashboard", "services"):
        path = directory / f"sa-{suite}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            row = json.loads(line)
            rows.append((suite, clean_name(row["test"]), clean_name(row["status"]), float(row["seconds"])))
    if not rows:
        print("No test timings recorded.", file=stream)
        return
    rows.sort(key=lambda item: item[3], reverse=True)
    with (directory / "test-times.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["suite", "test", "status", "seconds"])
        writer.writerows(rows)
    failures = [row for row in rows if row[2] in {"failed", "error", "unexpected_success"}]
    skipped = sum(row[2] == "skipped" for row in rows)
    print(f"## Test times\n\n{len(rows)} cases, {len(failures)} failed, {skipped} skipped. "
          "Download test-times.csv for all cases.\n", file=stream)
    print("### Slowest cases\n\n| Suite | Test | Result | Seconds |\n|---|---|---|---:|", file=stream)
    for scope, name, status, seconds in rows[:15]:
        print(f"| {scope} | {name} | {status} | {seconds:.4f} |", file=stream)
    if failures:
        print("\n### Failures\n", file=stream)
        for scope, name, status, _ in failures[:40]:
            print(f"- {scope} / {name} ({status})", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", choices=["quick", "related", "full", "summary"])
    scope = parser.parse_args().scope
    directory = Path(os.environ.get("RUNNER_TEMP") or ROOT / "out" / "ci-timings")
    directory.mkdir(parents=True, exist_ok=True)
    if scope == "summary":
        report = StringIO()
        summary(directory, report)
        print(report.getvalue())
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
                output.write(report.getvalue())
        return 0
    modules = list(QUICK)
    if scope == "related":
        modules = json.loads(os.environ["SA_RELATED_TESTS"])
    print("Running", scope, "tests:", "all modules" if scope == "full" else modules, flush=True)
    suite = load_suite(scope, modules)
    with (directory / f"sa-{scope}.jsonl").open("w", encoding="utf-8") as output:
        return run_tests(suite, scope, output)


if __name__ == "__main__":
    sys.exit(main())
