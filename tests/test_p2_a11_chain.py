"""P2 A11: one continuous acceptance chain over HTTP, compression, supplement,
process interruption, restore and final delivery.

The HTTP submit, model-directed compression and user supplement happen in the
``pre`` subprocess; the child is killed at the round-34 checkpoint and a clean
``post`` subprocess restores from persisted state and delivers the result.  No
real service, model, database or notification channel is touched.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
from p1_test_paths import cleanup_temporary_directory, short_temporary_directory  # noqa: E402

WORKER = HERE / "p2_a11_chain_worker.py"


def _env() -> dict[str, str]:
    env = dict(__import__("os").environ)
    env["PYTHONUTF8"] = "1"
    for name in list(env):
        if "proxy" in name.lower():
            env.pop(name, None)
    return env


class A11ContinuousChainTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-p2-a11-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)

    def _spawn(self, mode: str):
        return subprocess.Popen(
            [sys.executable, "-B", str(WORKER), "--root", str(self.root), "--mode", mode],
            cwd=str(ROOT), env=_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace")

    def test_http_submit_compress_supplement_interrupt_restore_deliver(self):
        ready = self.root / "ready.json"
        proc = self._spawn("pre")
        waited = 0.0
        try:
            while not ready.exists() and proc.poll() is None and waited < 150:
                time.sleep(0.1)
                waited += 0.1
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                self.fail(f"pre child exited before checkpoint: {err[-2000:]}\n{out[-1000:]}")
            self.assertTrue(ready.exists(), "round-34 checkpoint signal missing")
            info = json.loads(ready.read_text(encoding="utf-8"))
            self.assertEqual(info["main_requests"], 34)
            self.assertGreater(info["review_calls"], 0, "compression must have run")
            self.assertEqual(info["supplement_result"],
                             {"status": 200, "decision": "continued"})
            proc.kill()
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        post = self._spawn("post")
        try:
            out, err = post.communicate(timeout=220)
        finally:
            for stream in (post.stdout, post.stderr):
                if stream is not None:
                    stream.close()
        self.assertEqual(post.returncode, 0, f"post failed: {err[-2500:]}\n{out[-1000:]}")
        report = json.loads((self.root / "post_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["task_status"], "ready_for_review",
                         report.get("task_error") or report.get("execute_error"))
        self.assertEqual(report["execute_error"], "")
        restore = report.get("restore") or {}
        self.assertTrue(restore.get("enabled"))
        self.assertEqual(restore.get("status"), "restored", restore)
        self.assertTrue(restore.get("restore_allowed"))
        self.assertEqual(report["main_requests"], 16)
        self.assertEqual(report["outbox_statuses"], ["ready_for_review"])
        self.assertEqual(report["worktree_app"], "def run():\n    return 'v2'\n")
        self.assertEqual(report["worktree_app_sha256"],
                         __import__("hashlib").sha256(
                             report["worktree_app"].encode("utf-8")).hexdigest())
        # The HTTP supplement reached the live worker and advanced the instruction cursor.
        self.assertGreaterEqual(report["instruction_version"], 2)
        # Compression ran in the pre phase; restore reused checkpoint decisions.
        self.assertGreater(report["review_calls"] + report["compress_calls"], 0)
        shadow = report.get("shadow") or {}
        self.assertEqual(shadow.get("diff"), 0, shadow)


if __name__ == "__main__":
    unittest.main()
