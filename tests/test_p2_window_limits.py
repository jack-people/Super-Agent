"""P2-4: reduced-window soft limit, hard limit and failed compression.

Uses the real direct-model executor with a scripted model and reduced context
settings in isolated subprocesses. The hard-limit case must stop before any
model request; the failed-compression case must not archiving decisions from an
invalid review reply.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

WORKER = HERE / "p2_long_task_worker.py"


def _env() -> dict[str, str]:
    result = dict(os.environ)
    result["PYTHONUTF8"] = "1"
    for name in list(result):
        if "proxy" in name.lower():
            result.pop(name, None)
    return result


class ReducedWindowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = short_temporary_directory("sa-p2-window-")
        self.addCleanup(cleanup_temporary_directory, self._tmp)
        self.root = Path(self._tmp.name)

    def run_control(self, name: str, *flags: str) -> dict:
        root = self.root / name
        proc = subprocess.run(
            [sys.executable, "-B", str(WORKER), "--root", str(root),
             "--mode", "control", "--breakpoint", "long_round_35", *flags],
            cwd=str(ROOT), env=_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300)
        self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr[-2000:]}")
        report = json.loads((root / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["assembled_requests"], report["main_requests"])
        return report

    def test_soft_limit_compresses_and_reports_actual_rounds(self):
        report = self.run_control("soft", "--target", "3000")
        self.assertGreater(report["compress_calls"], 0)
        self.assertGreater(report["review_calls"], 0)
        self.assertGreater(report["compressed_turns"], 0)
        self.assertGreater(report["main_requests"], 0)
        self.assertGreater(report["peak_final_request_tokens"], 0)
        self.assertLessEqual(report["peak_final_request_tokens"], 3000)

    def test_hard_limit_stops_before_model_request(self):
        # The minimum accepted target is 1024; a window that cannot hold the
        # fixed protocol must stop with a specific reason and no model request.
        report = self.run_control("hard", "--target", "1024")
        self.assertEqual(report["main_requests"], 0)
        self.assertEqual(report["peak_final_request_tokens"], 0)
        self.assertGreater(report["peak_blocked_tokens"], 1024)
        self.assertEqual(report["task_status"], "blocked")
        self.assertIn("context_budget", report.get("task_error") or "")

    def test_invalid_compression_reply_changes_nothing(self):
        good = self.run_control("good", "--target", "3000")
        bad = self.run_control("bad", "--target", "3000", "--bad-review", "1")
        self.assertGreater(good["review_calls"], 0)
        self.assertGreater(bad["review_calls"], 0)
        self.assertEqual(bad["review_applied_turns"], 0,
                         "invalid review replies must not change working memory")
        self.assertEqual(bad["compressed_turns"], 0)
        self.assertLessEqual(bad["peak_final_request_tokens"], 3000)


if __name__ == "__main__":
    unittest.main()
