"""Tests for Section 3.3 Context Organization: dynamic Token Budget, CI failure extraction, spillover, and semantic summaries."""
from __future__ import annotations

import http.server
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.adapters.models import HttpJsonModelGateway
from super_agent.application.context_builder import (
    BudgetSection,
    ContextBudget,
    ThreadContextBuilder,
    estimate_tokens,
    extract_event_excerpt,
)
from super_agent.config import Config
from super_agent.core import Application
from super_agent.ports.models import SlowPathDecision, SlowPathInput
from super_agent.runtime.executors import create_executor


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


class ContextOrganizationTests(unittest.TestCase):
    def test_ci_event_extraction_preserves_failure_traceback_and_tail_over_head_noise(self):
        boilerplate = "\n".join(f"Installing build dependency pkg-{i:03d} ... OK" for i in range(220))
        secret_line = "DEBUG ENV: GITHUB_TOKEN=ghp_1234567890abcdefghij1234567890"
        failure_tail = (
            "Traceback (most recent call last):\n"
            "  File \"super_agent/application/router.py\", line 88, in receive\n"
            "    assert decision == 'accepted'\n"
            "AssertionError: expected accepted got ignored\n"
            "FAILED tests/test_router_ci.py::test_export_edge - AssertionError\n"
            "=== 1 failed, 42 passed in 3.12s ==="
        )
        full_log = f"CI Job: unit-tests\n{boilerplate}\n{secret_line}\n{failure_tail}"
        self.assertGreater(len(full_log), 9000)

        excerpt = extract_event_excerpt(full_log, kind="ci", max_chars=950)
        self.assertTrue(excerpt["truncated"])
        self.assertEqual(excerpt["strategy"], "ci_failure_extract")
        self.assertLessEqual(len(excerpt["text"]), 950)
        self.assertIn("AssertionError", excerpt["text"])
        self.assertIn("FAILED tests/test_router_ci.py::test_export_edge", excerpt["text"])
        self.assertIn("1 failed, 42 passed", excerpt["text"])
        self.assertNotIn("ghp_1234567890", excerpt["redacted_full"])
        self.assertIn("[REDACTED]", excerpt["redacted_full"])
        self.assertTrue(any("tests/test_router_ci.py" in s or "router.py" in s for s in excerpt["signals"]))

    def test_dynamic_token_budget_redistributes_unused_sections_to_trigger(self):
        # ContextBudget unit behavior (total=1600 < trigger desire=2000, so empty sections free up extra budget)
        sparse = ContextBudget(total_tokens=1600).allocate([
            BudgetSection("trigger", priority=1, desired_tokens=2000, min_tokens=300, max_tokens=2200),
            BudgetSection("thread_context", priority=2, desired_tokens=0, min_tokens=200, max_tokens=1000),
            BudgetSection("project_memory", priority=3, desired_tokens=0, min_tokens=150, max_tokens=800),
        ])
        crowded = ContextBudget(total_tokens=1600).allocate([
            BudgetSection("trigger", priority=1, desired_tokens=2000, min_tokens=300, max_tokens=2200),
            BudgetSection("thread_context", priority=2, desired_tokens=900, min_tokens=200, max_tokens=1000),
            BudgetSection("project_memory", priority=3, desired_tokens=700, min_tokens=150, max_tokens=800),
        ])
        self.assertGreater(sparse["trigger"], crowded["trigger"])
        self.assertEqual(sparse["thread_context"], 0)
        self.assertEqual(sparse["project_memory"], 0)
        self.assertLessEqual(sum(crowded.values()), 1600)

        # Router prompt bundle respects router_context_token_budget
        long_issue = "@super-agent Please fix:\n" + ("Line of issue context explaining module behavior.\n" * 180)
        sparse_bundle = ThreadContextBuilder.build_router_prompt_bundle(
            SlowPathInput(
                event={
                    "source": "manual",
                    "kind": "issue",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "addressed": True,
                    "text": long_issue,
                },
                thread_context=None,
                permission_ceiling=("workspace.read", "workspace.write"),
                auto_accept=False,
                proactive_kinds=("issue",),
                project_memory=None,
            ),
            token_budget=1800,
        )
        crowded_bundle = ThreadContextBuilder.build_router_prompt_bundle(
            SlowPathInput(
                event={
                    "source": "manual",
                    "kind": "issue",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "addressed": True,
                    "text": long_issue,
                },
                thread_context={
                    "thread_id": "t1",
                    "title": "Prior thread",
                    "status": "ready_for_review",
                    "recent_events": [
                        {"seq": i, "kind": "comment", "actor": "local-user", "text": "Previous comment detail " * 15}
                        for i in range(1, 8)
                    ],
                },
                permission_ceiling=("workspace.read", "workspace.write"),
                auto_accept=False,
                proactive_kinds=("issue",),
                project_memory={
                    "markdown_excerpt": "# Conventions\n" + ("Always keep functions modular. " * 20),
                    "memories": [{"id": "m1", "kind": "lesson", "title": "Check path", "content": "Details " * 20}],
                    "related_tickets": [{"ticket_id": "tk1", "title": "Earlier fix", "summary": "Summary " * 15}],
                },
            ),
            token_budget=1800,
        )
        self.assertGreater(
            sparse_bundle["context_budget"]["allocated"]["trigger"],
            crowded_bundle["context_budget"]["allocated"]["trigger"],
        )
        self.assertLessEqual(sparse_bundle["context_budget"]["estimated_tokens"], 2000)
        self.assertLessEqual(crowded_bundle["context_budget"]["estimated_tokens"], 2000)

    def test_worker_prompt_spills_oversized_ci_payload_to_context_artifacts_without_dirtying_repo(self):
        with TemporaryDirectory(prefix="sa-spill-") as tmp:
            root = Path(tmp)
            repo = root / "repo_src"
            _init_git_repo(repo)
            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, "-c", "print('ok')"],
                workspace_root=str(repo),
                worker_context_token_budget=1600,
                context_spill_threshold_chars=500,
                mandate_permissions=["workspace.read", "workspace.write"],
            )
            executor = create_executor(cfg)
            ws = root / "worker_ws"
            repo_wt, _ = executor._prepare_worktree({"id": "t_spill", "attempt": 1}, ws)

            giant_ci = (
                "CI Pipeline started\n"
                + ("Setting up step cache & downloading wheels ...\n" * 400)
                + "api_key=super_secret_password_987654\n"
                + "FAILED tests/test_export.py::test_streaming - ValueError: chunk overflow\n"
                + "=== 1 failed in 1.0s ==="
            )
            task = {
                "id": "t_spill",
                "attempt": 1,
                "repository": "example/demo",
                "title": "Fix CI export failure",
                "text": giant_ci,
                "event_kind": "ci",
                "follow_up_events": [
                    {
                        "seq": 2,
                        "kind": "ci",
                        "payload": json.dumps({"text": giant_ci}),
                    }
                ],
                "mandate": {"scope": "example/demo", "permissions": ["workspace.read", "workspace.write"]},
            }

            prompt = executor._build_prompt(task, workspace=ws)
            task_artifact = ws / "context_artifacts" / "task_input.txt"
            fu_artifact = ws / "context_artifacts" / "followup_seq_2.txt"
            self.assertTrue(task_artifact.is_file())
            self.assertTrue(fu_artifact.is_file())
            self.assertIn(str(task_artifact), prompt)
            self.assertIn("FAILED tests/test_export.py::test_streaming", prompt)
            self.assertNotIn("super_secret_password_987654", prompt)
            self.assertNotIn("super_secret_password_987654", task_artifact.read_text(encoding="utf-8"))
            # Git worktree itself must stay completely clean (artifacts sit beside repo/)
            git_status = subprocess.run(
                ["git", "-C", str(repo_wt), "status", "--porcelain"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(git_status, "")
            self.assertLess(estimate_tokens(prompt), estimate_tokens(giant_ci) * 2)
            self.assertLessEqual(estimate_tokens(prompt), 1900)

    def test_rolling_thread_summary_deterministic_and_llm_assisted_with_fallback(self):
        class SummarizingGateway:
            model_name = "summary-test-llm"
            def __init__(self, *, fail_summary: bool = False):
                self.fail_summary = fail_summary
                self.summary_calls = 0

            def evaluate_trigger(self, prompt_bundle, slow_input):
                return SlowPathDecision(
                    decision="ignored" if not slow_input.event.get("addressed") else "accepted",
                    reason="mock decision",
                    model=self.model_name,
                    requested_permissions=slow_input.permission_ceiling,
                )

            def complete_text(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 384) -> str:
                self.summary_calls += 1
                if self.fail_summary:
                    raise RuntimeError("summarizer offline")
                return "Goal: Fix export overflow. Key file: super_agent/application/router.py. State: iterating on tests."

        # 1. LLM-assisted rolling summary persisted and passed into Dispatcher -> Worker prompt
        with TemporaryDirectory(prefix="sa-sum-llm-") as tmp:
            root = Path(tmp)
            gw = SummarizingGateway(fail_summary=False)
            cfg = Config(
                memory_thread_summary_threshold=4,
                evaluator_mode="model_gateway",
                semantic_thread_summary_enabled=True,
            )
            app = Application(root / "state", cfg, model_gateway=gw)
            try:
                app.engine.receive({
                    "source": "manual", "external_id": "s1", "repository": "example/demo",
                    "actor": "local-user", "kind": "issue", "thread_key": "case:sum",
                    "text": "@super-agent Fix export overflow in super_agent/application/router.py", "addressed": True,
                })
                # Simulate prior ticket completed
                claimed1 = app.engine.claim(worker_id="w1")
                app.engine.finish_managed(claimed1["id"], "ready_for_review", result=json.dumps({"summary": "Attempted chunk fix"}))

                for idx in range(2, 5):
                    app.engine.receive({
                        "source": "manual", "external_id": f"s{idx}", "repository": "example/demo",
                        "actor": "local-user", "kind": "comment", "thread_key": "case:sum",
                        "text": f"Follow-up check #{idx}", "addressed": idx == 4,
                    })

                self.assertGreaterEqual(gw.summary_calls, 1)
                thread_row = app.store.threads()[0]
                self.assertIn("Goal: Fix export overflow", thread_row["summary"])

                claimed2 = app.engine.claim(worker_id="w2")
                self.assertIn("Goal: Fix export overflow", claimed2["thread_summary"])
            finally:
                app.close()

        # 2. Fallback to deterministic structured rolling summary when complete_text fails
        with TemporaryDirectory(prefix="sa-sum-fb-") as tmp:
            root = Path(tmp)
            gw_fail = SummarizingGateway(fail_summary=True)
            cfg = Config(
                memory_thread_summary_threshold=4,
                evaluator_mode="model_gateway",
                semantic_thread_summary_enabled=True,
            )
            app = Application(root / "state", cfg, model_gateway=gw_fail)
            try:
                for idx in range(1, 5):
                    app.engine.receive({
                        "source": "manual", "external_id": f"fb{idx}", "repository": "example/demo",
                        "actor": "local-user", "kind": "ci" if idx == 3 else "issue", "thread_key": "case:fb",
                        "text": f"@super-agent Event #{idx} failing at tests/test_export.py:12 AssertionError",
                        "addressed": idx == 1,
                    })
                self.assertEqual(gw_fail.summary_calls, 1)
                summary = app.store.threads()[0]["summary"]
                self.assertIn("History (", summary)
                self.assertIn("Goal:", summary)
                self.assertIn("tests/test_export.py:12", summary)
            finally:
                app.close()

    def test_http_model_gateway_complete_text_works_across_vendors(self):
        captured: list[dict] = []

        class MockHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured.append(json.loads(self.rfile.read(length).decode("utf-8")))
                body = json.dumps({
                    "choices": [{"message": {"content": "<think>internal note</think>\nGoal: Clean context summary."}}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            cfg = Config(
                evaluator_mode="model_gateway",
                evaluator_provider="openai_compatible",
                evaluator_model="deepseek-chat",
                evaluator_endpoint=f"http://127.0.0.1:{server.server_port}/v1",
                evaluator_max_tokens=1024,
            )
            gateway = HttpJsonModelGateway(cfg)
            result = gateway.complete_text("Compress history.", "Event 1 -> Event 2", max_tokens=256)
            self.assertEqual(result, "Goal: Clean context summary.")
            self.assertEqual(captured[0]["max_tokens"], 256)
            self.assertNotIn("response_format", captured[0])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
