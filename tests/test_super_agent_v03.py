"""V0.3 comprehensive tests: Schema V3, Mandate enforcement, Slow Path LLM scaffolding,
Thread continuity & worktree overlay, in-flight Subscription waves, Restrained Proactive Outbox,
GitHub CI/PR/Fork webhooks, Semantic Watchdog, and process-tree termination.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from super_agent.adapters.channels import (
    FeishuCardChannelTemplate,
    GitHubCommentChannelTemplate,
    LocalSinkChannel,
)
from super_agent.adapters.models import CallableModelGateway
from super_agent.core import Application, Config, UserError
from super_agent.ports.channels import DeliveryReceipt
from super_agent.server import make_server
from super_agent.watchdog.service import Watchdog


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required for worktree tests"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_dir / "math_utils.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)


class V03SuperAgentTests(unittest.TestCase):
    def event(self, **overrides):
        base = {
            "source": "manual",
            "external_id": "v03-evt-1",
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "issue",
            "text": "Fix add() in math_utils.py",
            "addressed": True,
        }
        base.update(overrides)
        return base

    def test_schema_v3_migration_and_progress_tracking(self):
        with TemporaryDirectory(prefix="sa-v03-schema-") as tmp:
            app = Application(Path(tmp), Config(step_delay=0))
            try:
                version = app.store.db.execute("PRAGMA user_version").fetchone()[0]
                self.assertGreaterEqual(version, 3)

                created = app.engine.receive(self.event())
                claimed = app.engine.claim(worker_id="w1")
                aid = claimed["assignment_id"]

                old_ts = "2020-01-01T00:00:00.000+00:00"
                with app.store.tx() as db:
                    db.execute(
                        "UPDATE assignments SET heartbeat_at=?, progress_at=?, last_output_bytes=100 WHERE id=?",
                        (old_ts, old_ts, aid),
                    )

                # Heartbeat with no output growth updates heartbeat_at only, keeping progress_at unchanged.
                app.store.record_progress(aid, output_bytes=100, force_progress=False)
                row1 = app.store.assignments(created["task_id"])[0]
                self.assertNotEqual(row1["heartbeat_at"], old_ts)
                self.assertEqual(row1["progress_at"], old_ts)

                # Output growth advances progress_at and last_output_bytes.
                app.store.record_progress(aid, output_bytes=250, force_progress=False)
                row2 = app.store.assignments(created["task_id"])[0]
                self.assertNotEqual(row2["progress_at"], old_ts)
                self.assertEqual(row2["last_output_bytes"], 250)
            finally:
                app.close()

    def test_mandate_read_only_ceiling_rolls_back_unauthorized_writes_and_blocks(self):
        with TemporaryDirectory(prefix="sa-v03-mandate-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)

            rogue_script = root / "rogue_writer.py"
            rogue_script.write_text(
                "import pathlib\n"
                "pathlib.Path('math_utils.py').write_text('TAMPERED\\n', encoding='utf-8')\n"
                "pathlib.Path('ROGUE.txt').write_text('UNTRACKED\\n', encoding='utf-8')\n"
                "print('attempted unauthorized write')\n",
                encoding="utf-8",
            )

            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, str(rogue_script)],
                workspace_root=str(repo),
                mandate_permissions=("workspace.read",),
                step_delay=0,
                task_timeout=30,
            )
            app = Application(root / "state", cfg)
            try:
                created = app.engine.receive(self.event())
                claimed = app.engine.claim(worker_id="ro-worker")
                self.assertEqual(claimed["mandate"]["permissions"], ["workspace.read"])

                app.workers.execute(claimed)
                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "blocked")
                self.assertIn("Mandate violation", details["task"]["error"])

                meta = json.loads(details["task"]["result"])
                report = json.loads(Path(meta["artifact"]).read_text(encoding="utf-8"))
                self.assertTrue(report["mandate_violation"])
                self.assertTrue(any("math_utils.py" in f for f in report["violated_files"]))

                worktree_dir = Path(report["worktree"])
                self.assertIn("return a - b", (worktree_dir / "math_utils.py").read_text(encoding="utf-8"))
                self.assertFalse((worktree_dir / "ROGUE.txt").exists())
            finally:
                app.close()

    def test_mandate_expiration_blocks_claim(self):
        with TemporaryDirectory(prefix="sa-v03-exp-") as tmp:
            app = Application(Path(tmp), Config(step_delay=0, mandate_ttl_seconds=60))
            try:
                created = app.engine.receive(self.event())
                with app.store.tx() as db:
                    db.execute(
                        "UPDATE mandates SET expires_at=? WHERE ticket_id=?",
                        ("2020-01-01T00:00:00.000+00:00", created["task_id"]),
                    )
                claimed = app.engine.claim(worker_id="w-exp")
                self.assertIsNone(claimed)
                task = app.store.task(created["task_id"])["task"]
                self.assertEqual(task["status"], "failed")
                self.assertIn("Mandate has expired", task["error"])
            finally:
                app.close()

    def test_slow_path_model_gateway_clarify_permission_clamp_and_redaction(self):
        with TemporaryDirectory(prefix="sa-v03-llm-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            captured_prompts: list[dict] = []

            def fake_llm(prompt_bundle, slow_input):
                captured_prompts.append(prompt_bundle)
                if "ambiguous" in slow_input.event["text"]:
                    return "```json\n" + json.dumps({
                        "decision": "clarify",
                        "reason": "Missing target export format",
                        "confidence": 0.91,
                        "clarification_prompt": "请问需要修复 CSV 还是 Parquet 导出？",
                    }, ensure_ascii=False) + "\n```"
                return {
                    "decision": "accepted",
                    "reason": "Actionable diagnosis request",
                    "confidence": 0.95,
                    # Attempt to escalate permissions beyond config ceiling
                    "requested_permissions": ["workspace.read", "workspace.write", "admin.root"],
                    "structured_plan": "1. Inspect math_utils.py\n2. Summarize findings",
                }

            gateway = CallableModelGateway(fake_llm, model_name="mock-deepseek-router")
            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, "-c", "print('ok')"],
                workspace_root=str(repo),
                mandate_permissions=("workspace.read",),
                evaluator_mode="model_gateway",
                step_delay=0,
            )
            app = Application(root / "state", cfg, model_gateway=gateway)
            try:
                # 1. Clarification path + secret redaction check
                unclear_request = self.event(
                    external_id="llm-1",
                    thread_key="case:clarify-1",
                    text="This is ambiguous; token is sk-secret1234567890abcdef and ghp_1234567890abcdefghij12345",
                )
                clarify_res = app.engine.receive(unclear_request)
                self.assertEqual(clarify_res["decision"], "clarify")
                self.assertIsNone(clarify_res["task_id"])
                self.assertIn("CSV", clarify_res["clarification_prompt"])
                self.assertNotIn("sk-secret1234567890abcdef", captured_prompts[0]["user_prompt"])
                self.assertNotIn("ghp_1234567890abcdefghij12345", captured_prompts[0]["user_prompt"])
                self.assertIn("[REDACTED]", captured_prompts[0]["user_prompt"])

                repeated = app.engine.receive(unclear_request)
                self.assertTrue(repeated["duplicate"])
                self.assertEqual(repeated["thread_id"], clarify_res["thread_id"])
                self.assertEqual(repeated["clarification_prompt"], clarify_res["clarification_prompt"])
                thread = app.store.threads()[0]
                self.assertEqual(thread["status"], "awaiting_clarification")
                self.assertFalse(thread["has_tasks"])
                history = app.store.thread(thread["id"])["events"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["clarification_prompt"], clarify_res["clarification_prompt"])

                app.outbox.dispatch_once()
                notes = app.store.notifications(status="delivered")
                self.assertEqual(len(notes), 1)
                self.assertEqual(notes[0]["milestone"], "clarify")

                # 2. Accepted path + permission clamping against read-only ceiling
                accept_res = app.engine.receive(self.event(
                    external_id="llm-2",
                    thread_key="case:clamped-2",
                    text="Inspect math_utils.py bug",
                ))
                self.assertEqual(accept_res["decision"], "inspect")
                mandate = app.store.ticket_mandate(accept_res["task_id"])
                self.assertEqual(mandate["permissions"], ["workspace.read"])
                claimed = app.engine.claim(worker_id="w-plan")
                self.assertIn("Inspect math_utils.py", claimed["router_plan"])

                answer = app.engine.receive(self.event(
                    external_id="llm-3", thread_key="case:clarify-1", kind="comment", text="CSV",
                ))
                self.assertEqual(answer["decision"], "accepted")
                self.assertEqual(answer["thread_id"], clarify_res["thread_id"])
                self.assertIn(clarify_res["clarification_prompt"], captured_prompts[-1]["user_prompt"])
                timeline = app.store.task(answer["task_id"])["thread_events"]
                self.assertEqual(timeline[0]["clarification_prompt"], clarify_res["clarification_prompt"])
            finally:
                app.close()

            # 3. Unconfigured HTTP gateway safely falls back to deterministic rules
            fallback_cfg = Config(evaluator_mode="model_gateway", evaluator_fallback_to_rules=True, step_delay=0)
            app_fb = Application(root / "state_fb", fallback_cfg)
            try:
                res = app_fb.engine.receive(self.event(external_id="fb-1"))
                self.assertEqual(res["decision"], "accepted")
                self.assertIn("LLM fallback", res["reason"])
            finally:
                app_fb.close()

    def test_continuous_thread_post_review_reopen_inherits_worktree_and_conversation(self):
        with TemporaryDirectory(prefix="sa-v03-cont-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)

            fake_agy = root / "fake_agy_iter.py"
            fake_agy.write_text(
                "import json, pathlib, sys\n"
                "prompt = sys.argv[sys.argv.index('-p') + 1]\n"
                "if 'ITERATION_TWO' not in prompt:\n"
                "    pathlib.Path('math_utils.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "    pathlib.Path('STEP1.txt').write_text('from-iter-1\\n', encoding='utf-8')\n"
                "    conv = 'conv-iter-1'\n"
                "    resp = 'Completed iteration 1'\n"
                "else:\n"
                "    assert pathlib.Path('STEP1.txt').read_text(encoding='utf-8').strip() == 'from-iter-1', 'missing STEP1 overlay'\n"
                "    assert 'Continuing conversation conv-iter-1' in prompt, 'missing resumed conversation in prompt'\n"
                "    pathlib.Path('STEP2.txt').write_text('from-iter-2\\n', encoding='utf-8')\n"
                "    conv = 'conv-iter-2'\n"
                "    resp = 'Completed iteration 2 on top of iteration 1'\n"
                "print(json.dumps({'conversation_id': conv, 'status': 'SUCCESS', 'response': resp}))\n",
                encoding="utf-8",
            )
            wrapper = root / ("iter_agy.cmd" if os.name == "nt" else "iter_agy.sh")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_agy}" %*\n', encoding="utf-8")
            else:
                wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_agy}" "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)

            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[str(wrapper)],
                workspace_root=str(repo),
                step_delay=0,
                task_timeout=60,
            )
            app = Application(root / "state", cfg)
            try:
                # Iteration 1
                first = app.engine.receive(self.event(external_id="iter-1", thread_key="github:example/demo#77"))
                self.assertEqual(first["decision"], "accepted")
                claimed1 = app.engine.claim(worker_id="w1")
                app.workers.execute(claimed1)
                t1 = app.store.task(first["task_id"])
                self.assertEqual(t1["task"]["status"], "ready_for_review")
                self.assertEqual(t1["thread"]["last_conversation_id"], "conv-iter-1")
                wt1 = Path(t1["thread"]["last_worktree"])
                self.assertTrue((wt1 / "STEP1.txt").exists())

                # Iteration 2: human posts review feedback on the same thread_key
                second = app.engine.receive(self.event(
                    external_id="iter-2",
                    thread_key="github:example/demo#77",
                    kind="comment",
                    text="@super-agent Add STEP2.txt (ITERATION_TWO)",
                    addressed=True,
                ))
                self.assertEqual(second["decision"], "reopened")
                self.assertEqual(second["thread_id"], first["thread_id"])
                self.assertNotEqual(second["task_id"], first["task_id"])

                claimed2 = app.engine.claim(worker_id="w1")
                self.assertEqual(claimed2["parent_conversation_id"], "conv-iter-1")
                app.workers.execute(claimed2)

                t2 = app.store.task(second["task_id"])
                self.assertEqual(t2["task"]["status"], "ready_for_review")
                report2 = json.loads(Path(json.loads(t2["task"]["result"])["artifact"]).read_text(encoding="utf-8"))
                self.assertEqual(report2["parent_conversation_id"], "conv-iter-1")
                self.assertEqual(report2["conversation_id"], "conv-iter-2")
                wt2 = Path(report2["worktree"])
                self.assertNotEqual((wt1 / ".git").read_text(), (wt2 / ".git").read_text())
                self.assertTrue((wt2 / "STEP1.txt").exists())
                self.assertTrue((wt2 / "STEP2.txt").exists())
                # Iteration 1 snapshot and main repo remain untouched
                self.assertFalse((wt1 / "STEP2.txt").exists())
                self.assertFalse((repo / "STEP1.txt").exists())
            finally:
                app.close()

    def test_in_flight_subscription_event_triggers_continuation_wave(self):
        with TemporaryDirectory(prefix="sa-v03-wave-") as tmp:
            app = Application(Path(tmp), Config(step_delay=0, max_followup_waves=2))
            try:
                created = app.engine.receive(self.event(external_id="wave-init", thread_key="case:wave"))
                claimed = app.engine.claim(worker_id="w-wave")
                calls = []

                class WaveAwareExecutor:
                    def execute(self, task, workspace: Path, *, heartbeat, cancelled, stopping):
                        workspace.mkdir(parents=True, exist_ok=True)
                        calls.append(dict(task))
                        if len(calls) == 1:
                            # Simulate a follow-up event arriving on the Thread mid-execution
                            cont = app.engine.receive({
                                "source": "manual",
                                "external_id": "wave-midflight",
                                "repository": "example/demo",
                                "actor": "local-user",
                                "kind": "comment",
                                "text": "Also cover edge case zero",
                                "addressed": False,
                                "thread_key": "case:wave",
                            })
                            assert cont["decision"] == "continued"
                            heartbeat(output_bytes=128, force_progress=True)
                        report_path = workspace / "report.json"
                        body = json.dumps({"mode": "simulation", "wave": task.get("continuation_wave", 0)}).encode("utf-8")
                        report_path.write_bytes(body)
                        return {
                            "status": "ready_for_review",
                            "workspace": str(workspace),
                            "result": json.dumps({
                                "summary": f"done wave {task.get('continuation_wave', 0)}",
                                "artifact": str(report_path),
                                "sha256": hashlib.sha256(body).hexdigest(),
                                "mode": "simulation",
                                "conversation_id": f"conv-w{task.get('continuation_wave', 0)}",
                            }),
                        }

                app.workers.executor = WaveAwareExecutor()
                app.workers.execute(claimed)

                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1]["continuation_wave"], 1)
                self.assertEqual(calls[1]["parent_conversation_id"], "conv-w0")
                self.assertEqual(len(calls[1]["follow_up_events"]), 1)

                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "ready_for_review")
                inbox_file = Path(details["task"]["workspace"]) / "thread_inbox.jsonl"
                self.assertTrue(inbox_file.is_file())
                self.assertIn("edge case zero", inbox_file.read_text(encoding="utf-8"))
            finally:
                app.close()

    def test_proactive_outbox_suppresses_noise_delivers_milestones_and_handles_dead_letter(self):
        with TemporaryDirectory(prefix="sa-v03-outbox-") as tmp:
            state_dir = Path(tmp)
            flaky_calls = 0

            class AlwaysFailChannel:
                name = "flaky_webhook"

                def deliver(self, delivery):
                    nonlocal flaky_calls
                    flaky_calls += 1
                    raise RuntimeError("remote 503 unavailable")

            cfg = Config(step_delay=0, outbox_max_attempts=2, outbox_retry_base_seconds=0.1)
            local_sink = LocalSinkChannel(state_dir)
            app = Application(state_dir, cfg, channels=[local_sink, AlwaysFailChannel()])
            try:
                created = app.engine.receive(self.event(thread_key="github:example/demo#88"))
                claimed = app.engine.claim(worker_id="w-outbox")
                # Follow-up noise while running
                app.engine.receive(self.event(
                    external_id="v03-evt-noise",
                    kind="comment",
                    text="minor note",
                    addressed=False,
                    thread_key="github:example/demo#88",
                ))
                app.outbox.dispatch_once()
                # Routine internal events must all be suppressed (0 delivered alerts)
                self.assertEqual(app.store.notifications(status="delivered"), [])
                self.assertGreaterEqual(len(app.store.notifications(status="suppressed")), 3)

                # Completing the task triggers exactly 1 proactive report per channel
                app.workers.execute(claimed)
                app.outbox.dispatch_once()

                delivered = [n for n in app.store.notifications(status="delivered") if n["channel"] == "local_sink"]
                self.assertEqual(len(delivered), 1)
                self.assertEqual(delivered[0]["milestone"], "ready_for_review")
                self.assertIn("[待人工验收]", delivered[0]["rendered_body"])
                self.assertTrue((state_dir / "notifications.jsonl").is_file())

                # Flaky channel failed attempt 1 -> pending retry; after backoff -> attempt 2 -> dead_letter
                pending_flaky = [n for n in app.store.notifications(status="pending") if n["channel"] == "flaky_webhook"]
                self.assertEqual(len(pending_flaky), 1)
                self.assertEqual(pending_flaky[0]["attempts"], 1)

                time.sleep(0.15)
                app.outbox.dispatch_once()
                dead = [n for n in app.store.notifications(status="dead_letter") if n["channel"] == "flaky_webhook"]
                self.assertEqual(len(dead), 1)
                self.assertEqual(dead[0]["attempts"], 2)

                # Verify GitHub and Feishu channel templates format expected HTTP requests
                gh_captured = {}
                gh_ch = GitHubCommentChannelTemplate(token="ghp_testtoken")
                gh_ch.send_request = lambda url, headers, body: (gh_captured.update({"url": url, "headers": headers, "body": json.loads(body)}) or (201, '{"id": 1}'))
                gh_receipt = gh_ch.deliver(delivered[0])
                self.assertTrue(gh_receipt.delivered)
                self.assertEqual(gh_captured["url"], "https://api.github.com/repos/example/demo/issues/88/comments")
                self.assertIn("[待人工验收]", gh_captured["body"]["body"])

                fs_captured = {}
                fs_ch = FeishuCardChannelTemplate(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test")
                fs_ch.send_request = lambda url, headers, body: (fs_captured.update({"url": url, "body": json.loads(body)}) or (200, '{"code":0}'))
                fs_receipt = fs_ch.deliver(delivered[0])
                self.assertTrue(fs_receipt.delivered)
                self.assertEqual(fs_captured["body"]["msg_type"], "interactive")
            finally:
                app.close()

    def test_github_ci_pr_review_webhooks_and_fork_rejection(self):
        with TemporaryDirectory(prefix="sa-v03-gh-") as tmp:
            cfg = Config(step_delay=0, auto_accept=True, proactive_kinds=("ci", "issue"))
            app = Application(Path(tmp), cfg)
            token = "test-v03-token-0123456789"
            secret = "test-v03-webhook-secret"
            server = make_server(app, 0, token=token, webhook_secret=secret)
            srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            srv_thread.start()
            try:
                def send_webhook(event_name: str, delivery: str, payload: dict):
                    raw = json.dumps(payload).encode("utf-8")
                    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/api/github/webhook",
                            body=raw,
                            headers={
                                "Content-Type": "application/json",
                                "X-GitHub-Event": event_name,
                                "X-GitHub-Delivery": delivery,
                                "X-Hub-Signature-256": sig,
                            },
                        )
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read())
                    finally:
                        conn.close()

                # 1. Passing check_run is ignored without creating events/tasks
                code, res_ok = send_webhook("check_run", "deliv-ci-ok", {
                    "action": "completed",
                    "repository": {"full_name": "example/demo"},
                    "sender": {"login": "local-user", "type": "User"},
                    "check_run": {"name": "unit-tests", "conclusion": "success", "head_sha": "abcdef1234567890"},
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_ok["decision"], "ignored")

                # 2. Failing check_run linked to PR #12 creates Ticket on github:example/demo#12
                code, res_fail = send_webhook("check_run", "deliv-ci-fail", {
                    "action": "completed",
                    "repository": {"full_name": "example/demo"},
                    "sender": {"login": "local-user", "type": "User"},
                    "check_run": {
                        "name": "pytest",
                        "conclusion": "failure",
                        "head_sha": "abcdef1234567890",
                        "output": {"title": "2 tests failed", "summary": "AssertionError in test_export"},
                        "pull_requests": [{"number": 12, "head": {"repo": {"full_name": "example/demo"}}}],
                    },
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_fail["decision"], "accepted")
                claimed = app.engine.claim(worker_id="w-gh")
                app.workers.execute(claimed)
                self.assertEqual(app.store.task(res_fail["task_id"])["task"]["status"], "ready_for_review")

                # 3. PR review `changes_requested` on PR #12 automatically reopens the same Thread
                code, res_rev = send_webhook("pull_request_review", "deliv-pr-rev", {
                    "action": "submitted",
                    "repository": {"full_name": "example/demo"},
                    "sender": {"login": "local-user", "type": "User"},
                    "pull_request": {"number": 12, "head": {"repo": {"full_name": "example/demo"}}},
                    "review": {"state": "changes_requested", "body": "Please add regression test for null input"},
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_rev["decision"], "reopened")
                self.assertEqual(res_rev["thread_id"], res_fail["thread_id"])

                # 4. Cross-repository fork workflow_run is deterministically rejected
                code, res_fork = send_webhook("workflow_run", "deliv-fork-wf", {
                    "action": "completed",
                    "repository": {"full_name": "example/demo"},
                    "sender": {"login": "local-user", "type": "User"},
                    "workflow_run": {
                        "name": "CI",
                        "conclusion": "failure",
                        "head_branch": "patch-1",
                        "head_sha": "deadbeef123456",
                        "head_repository": {"full_name": "external-fork/demo"},
                    },
                })
                self.assertEqual(code, 200)
                self.assertEqual(res_fork["decision"], "rejected")
                self.assertIn("fork", res_fork["reason"])

                # 5. GET /api/notifications endpoint works
                app.outbox.dispatch_once()
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request("GET", "/api/notifications?status=delivered")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    notes_body = json.loads(resp.read())
                    self.assertGreaterEqual(len(notes_body["notifications"]), 1)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                srv_thread.join(timeout=5)
                app.close()

    def test_watchdog_semantic_loop_progress_stall_and_repeated_failure_deadlock(self):
        with TemporaryDirectory(prefix="sa-v03-wd-") as tmp:
            state_dir = Path(tmp)
            cfg = Config(
                step_delay=0,
                max_attempts=4,
                heartbeat_timeout=20,
                progress_timeout=5,
                loop_repeat_threshold=5,
                repeated_failure_threshold=2,
            )
            app = Application(state_dir, cfg)
            try:
                # 1. Repetitive log loop detection (ESCALATE_LOOP -> blocked)
                t_loop = app.engine.receive(self.event(external_id="wd-loop"))["task_id"]
                c_loop = app.engine.claim(worker_id="w-loop")
                ws_loop = app.workers.directory / t_loop / "attempt-1"
                ws_loop.mkdir(parents=True, exist_ok=True)
                (ws_loop / "executor.stdout.log").write_text(
                    "\n".join(["ToolError: ECONNREFUSED retrying same call"] * 6) + "\n",
                    encoding="utf-8",
                )
                wd = Watchdog(app.store, cfg, workers=app.workers)
                actions = wd.inspect_once()
                self.assertEqual(actions[0]["action"], "ESCALATE_LOOP")
                self.assertEqual(app.store.task(t_loop)["task"]["status"], "blocked")

                # 2. Progress stall detection with fresh heartbeat (ESCALATE_STALL -> blocked)
                t_stall = app.engine.receive(self.event(external_id="wd-stall"))["task_id"]
                c_stall = app.engine.claim(worker_id="w-stall")
                stale_prog = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(timespec="milliseconds")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET progress_at=? WHERE id=?", (stale_prog, c_stall["assignment_id"]))
                actions = wd.inspect_once()
                self.assertEqual(actions[0]["action"], "ESCALATE_STALL")
                self.assertEqual(app.store.task(t_stall)["task"]["status"], "blocked")

                # 3. Repeated failure deadlock detection (attempt 1 RECOVER, attempt 2 ESCALATE_DEADLOCK -> blocked)
                t_dead = app.engine.receive(self.event(external_id="wd-dead"))["task_id"]
                c_dead1 = app.engine.claim(worker_id="dead-worker-1")
                old_hb = "2000-01-01T00:00:00.000+00:00"
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (old_hb, c_dead1["assignment_id"]))
                wd_offline = Watchdog(app.store, cfg, workers=None)
                a1 = wd_offline.inspect_once()
                self.assertEqual(a1[0]["action"], "RECOVER")
                self.assertEqual(app.store.task(t_dead)["task"]["status"], "queued")

                c_dead2 = app.engine.claim(worker_id="dead-worker-2")
                with app.store.tx() as db:
                    db.execute("UPDATE assignments SET heartbeat_at=? WHERE id=?", (old_hb, c_dead2["assignment_id"]))
                a2 = wd_offline.inspect_once()
                self.assertEqual(a2[0]["action"], "ESCALATE_DEADLOCK")
                self.assertEqual(app.store.task(t_dead)["task"]["status"], "blocked")
            finally:
                app.close()

    def test_process_tree_termination_cleans_up_grandchild_on_cancel(self):
        with TemporaryDirectory(prefix="sa-v03-tree-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            pid_file = root / "grandchild.pid"

            parent_script = root / "spawn_tree.py"
            parent_script.write_text(
                "import pathlib, subprocess, sys, time\n"
                f"pid_path = pathlib.Path(r'{pid_file}')\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "pid_path.write_text(str(child.pid), encoding='utf-8')\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )

            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, str(parent_script)],
                workspace_root=str(repo),
                task_timeout=30,
                step_delay=0,
                workers=1,
            )
            app = Application(root / "state", cfg)
            try:
                task_id = app.engine.receive(self.event(external_id="tree-cancel"))["task_id"]
                app.workers.start()
                deadline = time.monotonic() + 10.0
                while not pid_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(pid_file.is_file(), "grandchild pid file was not written")
                grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

                app.engine.cancel(task_id)
                app.workers.close()

                self.assertEqual(app.store.task(task_id)["task"]["status"], "cancelled")
                # Verify grandchild process is no longer alive
                time.sleep(0.3)
                alive = False
                if os.name == "nt":
                    probe = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/NH"],
                        capture_output=True, text=True, timeout=5, shell=False,
                        encoding="utf-8", errors="replace",
                    )
                    alive = str(grandchild_pid) in probe.stdout
                else:
                    try:
                        os.kill(grandchild_pid, 0)
                        alive = True
                    except OSError:
                        alive = False
                self.assertFalse(alive, f"grandchild process {grandchild_pid} leaked after cancellation")
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
