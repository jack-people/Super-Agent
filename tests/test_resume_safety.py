"""Stage D tests: resume safety, fail-closed bindings, project memory and job isolation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.application.projects import ProjectService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.executors import (
    AgyCliExecutor,
    create_executor,
    is_safe_agy_session_failure,
)
from super_agent.runtime.workspace_binding import read_repo_head


def _init_repo(repo: Path, marker: str) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"],
                   check=True, capture_output=True)
    (repo / "README.md").write_text(marker, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _cfg(root: Path, **overrides) -> Config:
    base = dict(
        repository="example/demo", allowed_actors=("u1",), workers=1,
        workspace_mode="isolated", managed_workspace_root=str(root / "managed"),
        executor_mode="simulation",
        mandate_permissions=("simulation.execute",),
        artifact_store_dir=str(root / "artifacts"), step_delay=0,
    )
    base.update(overrides)
    return Config(**base)


class ResumeSafetyTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_t19_resume_fallback_gate_is_narrow(self):
        root = self._temp()
        repo = root / "repo"
        _init_repo(repo, "A")
        cfg = Config(
            executor_mode="agy_cli", executor_command=["python"],
            workspace_root=str(repo), executor_model="model-a",
        )
        executor = create_executor(cfg)
        self.assertIsInstance(executor, AgyCliExecutor)

        task = {
            "id": "resume-gate-1", "attempt": 1,
            "parent_conversation_id": "conv-old", "resume_model": "model-a",
        }
        self.assertTrue(executor._should_resume(task))
        self.assertTrue(is_safe_agy_session_failure("ERROR: conversation expired"))
        self.assertTrue(is_safe_agy_session_failure("session not found"))
        self.assertFalse(is_safe_agy_session_failure("budget exhausted"))
        self.assertFalse(is_safe_agy_session_failure("timeout"))

        session_failure = {"error": "agy_cli failed: conversation expired"}
        self.assertTrue(executor._resume_failure_is_safe(task, session_failure, changed_files=[]))
        self.assertFalse(executor._resume_failure_is_safe(
            task, {"error": "budget exhausted"}, changed_files=[]))
        self.assertFalse(executor._resume_failure_is_safe(
            task, session_failure, changed_files=["edited.py"]))
        self.assertFalse(executor._resume_failure_is_safe(
            {**task, "_resume_fallback_used": True}, session_failure, changed_files=[]))
        self.assertFalse(executor._resume_failure_is_safe(
            {**task, "resume_model": "model-b"}, session_failure, changed_files=[]))
        self.assertFalse(executor._should_resume({**task, "resume_model": "model-b"}))
        self.assertFalse(executor._should_resume({**task, "_disable_resume": True}))

    def test_t19_non_session_failure_does_not_replay(self):
        root = self._temp()
        repo = root / "repo"
        _init_repo(repo, "A")
        log = root / "invocations.jsonl"
        script = root / "fake_agy_budget.py"
        script.write_text(
            "import json, pathlib, sys\n"
            f"pathlib.Path(r'{log.as_posix()}').open('a', encoding='utf-8').write("
            "json.dumps(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps({'status': 'ERROR', 'response': 'budget exhausted'}))\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        wrapper = root / ("fake_agy_budget.cmd" if os.name == "nt"
                          else "fake_agy_budget.sh")
        if wrapper.suffix == ".cmd":
            wrapper.write_text(f'@"{sys.executable}" "{script.as_posix()}" %*\n', encoding="utf-8")
        else:
            wrapper.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{script.as_posix()}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
        cfg = Config(
            executor_mode="agy_cli", executor_command=[str(wrapper)],
            workspace_root=str(repo), executor_resume_session=True,
            step_delay=0, task_timeout=30,
        )
        executor = create_executor(cfg)
        res = executor.execute(
            {
                "id": "resume-no-replay", "attempt": 1, "title": "Follow up",
                "text": "Continue", "repository": "example/demo",
                "parent_conversation_id": "conv-expired-1",
            },
            root / "ws", heartbeat=lambda **_: None,
            cancelled=lambda: False, stopping=threading.Event(),
        )
        self.assertEqual(res["status"], "failed")
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("--resume", lines[0])

    def test_t20_project_task_without_binding_never_uses_global_repo(self):
        root = self._temp()
        global_repo = root / "global"
        project_repo = root / "projectA"
        _init_repo(global_repo, "GLOBAL")
        _init_repo(project_repo, "PROJECT_A")
        base = read_repo_head(project_repo)
        cfg = _cfg(
            root, executor_mode="local_process", workspace_root=str(global_repo),
            executor_command=["python"],
            mandate_permissions=("workspace.read", "workspace.write"),
        )
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        svc = ProjectService(app.store, cfg, root / "state")
        proj = svc.register_project(
            project_id="projA", repository="example/demo", owner="u1", source="manual",
            display_name="A", root_ref=str(project_repo),
        )
        task = {
            "id": "bound-without-enrichment", "project_id": proj["id"],
            "binding_version": proj["binding_version"], "base_commit": base,
            "attempt": 1, "assignment_id": "asg-1",
        }
        executor = create_executor(cfg, store=app.store)
        self.assertEqual(executor._repo_for(task), project_repo.resolve())
        self.assertNotEqual(executor._repo_for(task), global_repo.resolve())

        bare = create_executor(cfg)
        with self.assertRaises(RuntimeError):
            bare._repo_for(task)

        with app.store.tx() as db:
            db.execute("UPDATE projects SET status='blocked' WHERE id=?", (proj["id"],))
        with self.assertRaises(RuntimeError):
            executor._repo_for(task)

    def test_t24_bound_memory_recall_is_project_scoped_and_bounded(self):
        root = self._temp()
        global_ws = root / "global"
        global_ws.mkdir()
        (global_ws / "PROJECT_MEMORY.md").write_text("GLOBAL_ONLY_MARKER", encoding="utf-8")
        state_dir = root / "state"
        state_dir.mkdir(parents=True)
        (state_dir / "PROJECT_MEMORY.md").write_text("STATE_ONLY_MARKER", encoding="utf-8")
        project_md = state_dir / "projects" / "projA" / "PROJECT_MEMORY.md"
        project_md.parent.mkdir(parents=True)

        cfg = _cfg(
            root, workspace_root=str(global_ws), memory_enabled=True,
            memory_max_items=5, memory_markdown_max_chars=200,
            chain_recall_enabled=False,
        )
        app = Application(state_dir, cfg)
        self.addCleanup(app.close)
        memory = app.memory
        memory.propose(repository=cfg.repository, kind="convention", title="sharedtoken A",
                       content="PROJ_A_DB", approve=True, project_id="projA")
        memory.propose(repository=cfg.repository, kind="convention", title="sharedtoken B",
                       content="PROJ_B_DB", approve=True, project_id="projB")
        memory.propose(repository=cfg.repository, kind="convention", title="sharedtoken legacy",
                       content="UNOWNED_DB", approve=True)
        # Approved-entry sync owns this file; set the bounded Markdown excerpt last.
        project_md.write_text("PROJ_A_MARKER " + "x" * 1000, encoding="utf-8")

        recalled = memory.recall(cfg.repository, "sharedtoken", project_id="projA")
        self.assertIsNotNone(recalled)
        text = json.dumps(recalled, ensure_ascii=False)
        self.assertIn("PROJ_A_DB", text)
        self.assertNotIn("PROJ_B_DB", text)
        self.assertNotIn("UNOWNED_DB", text)
        self.assertNotIn("GLOBAL_ONLY_MARKER", text)
        self.assertIn("PROJ_A_MARKER", recalled["markdown_excerpt"])
        truncation_suffix = "...[truncated]"
        self.assertTrue(recalled["markdown_excerpt"].endswith(truncation_suffix))
        self.assertLessEqual(len(recalled["markdown_excerpt"]), 200 + len(truncation_suffix))

    def test_t28_bound_background_jobs_use_project_run_cwd(self):
        root = self._temp()
        state_dir = root / "state"
        cfg = _cfg(root)
        app = Application(state_dir, cfg)
        self.addCleanup(app.close)

        foreign = root / "foreign"
        foreign.mkdir()
        project_root = root / "projectA"
        project_root.mkdir()
        run_dir = Path(cfg.managed_workspace_root) / "runs" / "projA" / "job-task" / "1-asg1"
        run_dir.mkdir(parents=True)
        stamp = "2026-12-17T00:00:00.000+00:00"
        thread_id = "th-job-1"
        task_id = "job-task"
        with app.store.tx() as db:
            db.execute(
                "INSERT INTO threads(id,external_key,title,status,created_at,updated_at,last_worktree) "
                "VALUES(?,?,?,?,?,?,?)",
                (thread_id, "web:job-1", "jobs", "active", stamp, stamp, str(foreign)),
            )
            db.execute(
                "INSERT INTO projects(id,repository,owner,kind,display_name,root_ref,binding_version,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("projA", cfg.repository, "u1", "managed", "A", str(project_root), 1, "active", stamp, stamp),
            )
            db.execute(
                "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at,project_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("ev-job-1", "manual", "job-1", cfg.repository, "{}", "accepted", "test",
                 task_id, stamp, "projA"),
            )
            db.execute(
                "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,project_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (task_id, "ev-job-1", cfg.repository, "u1", "job", "run", "running",
                 stamp, stamp, "projA"),
            )
            db.execute(
                "INSERT INTO execution_bindings(task_id,assignment_id,attempt,project_id,binding_version,base_commit,workspace_ref,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (task_id, "asg1", 1, "projA", 1, "a" * 40, str(run_dir / "repo"), stamp),
            )

        job = app.jobs.start_job(thread_id, task_id=task_id, simulated_steps=1, notify_thread=False)
        self.assertEqual(Path(job["cwd"]).resolve(), run_dir.parent.resolve())
        self.assertNotEqual(Path(job["cwd"]).resolve(), foreign.resolve())

        with self.assertRaises(UserError):
            app.jobs.start_job(
                thread_id, task_id=task_id, cwd=str(foreign),
                simulated_steps=1, notify_thread=False,
            )


if __name__ == "__main__":
    unittest.main()
