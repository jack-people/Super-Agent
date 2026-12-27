"""Tests for AgyCliExecutor and enhanced ConfiguredProcessExecutor."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unittest

from super_agent.config import Config
from super_agent.core import Application, UserError
from super_agent.runtime.executors import (
    AgyCliExecutor,
    ConfiguredProcessExecutor,
    create_executor,
    parse_agy_json_output,
)
from tests.p1_test_paths import git_temporary_directory


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required for executor tests"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    (repo_dir / "math_utils.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)


class AgyExecutorTests(unittest.TestCase):
    def test_config_validation_for_agy_cli(self):
        with self.assertRaises(UserError):
            Config(executor_mode="agy_cli")
        with self.assertRaises(UserError):
            Config(executor_mode="agy_cli", workspace_root=".", executor_effort="invalid")
        with self.assertRaises(UserError):
            Config(executor_mode="agy_cli", workspace_root=".", executor_sandbox="true")
        with self.assertRaises(UserError):
            Config(executor_mode="agy_cli", workspace_root=".", executor_env_passthrough=["BAD-NAME"])
        cfg = Config(
            executor_mode="agy_cli",
            workspace_root=".",
            executor_model="gemini-3-pro",
            executor_effort="medium",
            executor_sandbox=True,
            executor_env_passthrough=["CUSTOM_VAR"],
        )
        self.assertEqual(cfg.executor_mode, "agy_cli")
        self.assertEqual(cfg.executor_env_passthrough, ("CUSTOM_VAR",))

    def test_parse_agy_json_output(self):
        pure = '{"conversation_id":"c1","status":"SUCCESS","response":"Done"}'
        self.assertEqual(parse_agy_json_output(pure)["conversation_id"], "c1")

        with_preamble = 'some warning line\n{"conversation_id":"c2","status":"SUCCESS","response":"OK"}\n'
        self.assertEqual(parse_agy_json_output(with_preamble)["conversation_id"], "c2")

        self.assertIsNone(parse_agy_json_output("not json at all"))
        self.assertIsNone(parse_agy_json_output(""))

    def test_agy_cli_argv_construction(self):
        with git_temporary_directory(prefix="sa-agy-argv-") as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[sys.executable],
                workspace_root=str(repo),
                task_timeout=120,
                executor_model="test-model",
                executor_effort="high",
                executor_sandbox=True,
            )
            executor = create_executor(cfg)
            self.assertIsInstance(executor, AgyCliExecutor)
            argv, send_stdin = executor._build_argv({"id": "abc123"}, repo, "Fix bug")
            self.assertFalse(send_stdin)
            self.assertEqual(argv[0], sys.executable)
            self.assertIn("--output-format", argv)
            self.assertIn("json", argv)
            self.assertIn("--mode", argv)
            self.assertIn("accept-edits", argv)
            self.assertIn("--print-timeout", argv)
            self.assertIn("120s", argv)
            self.assertIn("--sandbox", argv)
            self.assertIn("--model", argv)
            self.assertIn("test-model", argv)
            self.assertIn("--effort", argv)
            self.assertIn("high", argv)
            self.assertEqual(argv[-2:], ["-p", "Fix bug"])

    def test_agy_cli_executes_in_isolated_worktree_and_parses_report(self):
        with git_temporary_directory(prefix="sa-agy-exec-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)

            fake_cli = root / "fake_agy.py"
            fake_cli.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "assert '--output-format' in args and 'json' in args\n"
                "assert '-p' in args\n"
                "pathlib.Path('math_utils.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "pathlib.Path('NOTES.txt').write_text('fixed\\n', encoding='utf-8')\n"
                "print(json.dumps({\n"
                "    'conversation_id': 'conv-test-001',\n"
                "    'status': 'SUCCESS',\n"
                "    'response': 'Fixed add() to use + instead of -.',\n"
                "    'duration_seconds': 1.25,\n"
                "    'num_turns': 2,\n"
                "    'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120},\n"
                "}))\n",
                encoding="utf-8",
            )

            state_dir = root / "state"
            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[sys.executable, str(fake_cli)],
                workspace_root=str(repo),
                task_timeout=60,
                step_delay=0,
                workers=1,
            )
            # Note: AgyCliExecutor appends extra flags before executor_command[1:],
            # so for Python we pass a small wrapper script as executor_command[0] via .cmd on Windows or test directly.
            # Here we test through a helper wrapper that ignores flags before the script path.
            wrapper = root / ("fake_agy_wrapper.cmd" if os.name == "nt" else "fake_agy_wrapper.sh")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_cli}" %*\n', encoding="utf-8")
            else:
                wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)

            cfg = Config(
                executor_mode="agy_cli",
                executor_command=[str(wrapper)],
                workspace_root=str(repo),
                task_timeout=60,
                step_delay=0,
                workers=1,
            )
            app = Application(state_dir, cfg)
            try:
                created = app.engine.receive({
                    "source": "manual",
                    "external_id": "agy-test-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "text": "Fix add() in math_utils.py",
                    "addressed": True,
                })
                claimed = app.engine.claim(worker_id="test-worker")
                app.workers.execute(claimed)

                details = app.store.task(created["task_id"])
                self.assertEqual(details["task"]["status"], "ready_for_review")
                result_meta = json.loads(details["task"]["result"])
                self.assertEqual(result_meta["mode"], "agy_cli")

                report = json.loads(Path(result_meta["artifact"]).read_text(encoding="utf-8"))
                self.assertEqual(report["conversation_id"], "conv-test-001")
                self.assertEqual(report["cli_status"], "SUCCESS")
                self.assertEqual(report["usage"]["total_tokens"], 120)
                self.assertIn("Fixed add()", report["agent_response"])
                self.assertTrue(any("math_utils.py" in f for f in report["changed_files"]))
                self.assertTrue(any("NOTES.txt" in f for f in report["changed_files"]))
                self.assertIn("return a + b", report["diff_preview"])

                # Main repository must remain untouched (all edits stay in the isolated worktree).
                self.assertIn("return a - b", (repo / "math_utils.py").read_text(encoding="utf-8"))
                self.assertFalse((repo / "NOTES.txt").exists())
            finally:
                app.close()

    def test_agy_cli_marks_failed_when_cli_reports_error_status(self):
        with git_temporary_directory(prefix="sa-agy-fail-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            fake_cli = root / "fail_agy.py"
            fake_cli.write_text(
                "import json; print(json.dumps({'conversation_id': 'c-err', 'status': 'ERROR', 'response': 'failed'}))\n",
                encoding="utf-8",
            )
            wrapper = root / ("fail_agy.cmd" if os.name == "nt" else "fail_agy.sh")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_cli}" %*\n', encoding="utf-8")
            else:
                wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)

            cfg = Config(executor_mode="agy_cli", executor_command=[str(wrapper)], workspace_root=str(repo), task_timeout=30)
            executor = create_executor(cfg)
            result = executor.execute(
                {"id": "task-fail-123456", "attempt": 1, "title": "Fail", "text": "Fail test"},
                root / "ws",
                heartbeat=lambda: None,
                cancelled=lambda: False,
                stopping=threading.Event(),
            )
            self.assertEqual(result["status"], "failed")
            self.assertIn("ERROR", result["error"])

    def test_local_process_prompt_placeholder_and_env_passthrough(self):
        with git_temporary_directory(prefix="sa-local-ph-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            script = root / "echo_env.py"
            script.write_text(
                "import os, sys\n"
                "print('PROMPT_ARG=' + sys.argv[1])\n"
                "print('CUSTOM_VAL=' + os.environ.get('SA_TEST_PASSTHROUGH', ''))\n",
                encoding="utf-8",
            )
            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, str(script), "{prompt}"],
                workspace_root=str(repo),
                executor_env_passthrough=["SA_TEST_PASSTHROUGH"],
                task_timeout=30,
            )
            executor = ConfiguredProcessExecutor(cfg)
            old_val = os.environ.get("SA_TEST_PASSTHROUGH")
            os.environ["SA_TEST_PASSTHROUGH"] = "ok-42"
            try:
                result = executor.execute(
                    {"id": "task-ph-123456", "attempt": 1, "title": "Placeholder", "text": "hello-world"},
                    root / "ws",
                    heartbeat=lambda: None,
                    cancelled=lambda: False,
                    stopping=threading.Event(),
                )
            finally:
                if old_val is None:
                    os.environ.pop("SA_TEST_PASSTHROUGH", None)
                else:
                    os.environ["SA_TEST_PASSTHROUGH"] = old_val

            self.assertEqual(result["status"], "ready_for_review")
            report = json.loads(Path(json.loads(result["result"])["artifact"]).read_text(encoding="utf-8"))
            self.assertIn("PROMPT_ARG=", report["stdout"])
            self.assertIn("hello-world", report["stdout"])
            self.assertIn("CUSTOM_VAL=ok-42", report["stdout"])


if __name__ == "__main__":
    unittest.main()
