"""Tests for Section 5 Separation of Compute, State, and Environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from super_agent.config import Config
from super_agent.core import Application, UserError
from tests.p1_test_paths import git_temporary_directory


def _init_git_repo(repo_dir: Path) -> None:
    git = shutil.which("git")
    assert git, "git is required"
    subprocess.run([git, "init", str(repo_dir)], check=True, capture_output=True, text=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run([git, "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run([git, "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


class ComputeStateEnvSeparationTests(unittest.TestCase):
    def test_control_plane_and_detached_worker_role_execute_and_sync_realtime_events(self):
        with TemporaryDirectory(prefix="sa-sep-roles-") as tmp:
            state_dir = Path(tmp) / "shared_state"
            cp_cfg = Config(
                runtime_role="control-plane",
                step_delay=0.05,
                workers=1,
                watchdog_interval=60.0,
                cross_process_event_poll_interval=0.08,
            )
            wk_cfg = Config(
                runtime_role="worker",
                step_delay=0.05,
                workers=1,
                watchdog_interval=60.0,
            )
            control = Application(state_dir, cp_cfg)
            worker = Application(state_dir, wk_cfg)
            q = control.event_bus.subscribe("*")
            control.start()
            worker.start()
            try:
                # Control plane owns no worker compute threads
                self.assertEqual(len(control.workers.threads), 0)
                self.assertEqual(len(worker.workers.threads), 1)

                res = control.engine.receive({
                    "source": "manual",
                    "external_id": "sep-role-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "web:sep-1",
                    "text": "@super-agent Execute on detached worker pool",
                    "addressed": True,
                })
                task_id = res["task_id"]

                deadline = time.monotonic() + 8.0
                seen_remote_types: set[str] = set()
                while time.monotonic() < deadline:
                    while not q.empty():
                        item = q.get_nowait()
                        if isinstance(item, dict):
                            seen_remote_types.add(item["type"])
                    st = control.store.task(task_id)["task"]["status"]
                    if st == "ready_for_review" and "worker.progress" in seen_remote_types and "task.status" in seen_remote_types:
                        break
                    time.sleep(0.05)

                self.assertEqual(control.store.task(task_id)["task"]["status"], "ready_for_review")
                self.assertIn("worker.progress", seen_remote_types)
                self.assertIn("task.status", seen_remote_types)
            finally:
                control.event_bus.unsubscribe("*", q)
                worker.close()
                control.close()

    def test_portable_workspace_snapshot_restores_changes_when_previous_worktree_deleted(self):
        with git_temporary_directory(prefix="sa-sep-snap-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            artifact_dir = root / "shared_artifacts"

            iter_script = root / "iter_worker.py"
            iter_script.write_text(
                "import pathlib, sys\n"
                "prompt = sys.stdin.read()\n"
                "if 'ITER_TWO' in prompt:\n"
                "    assert pathlib.Path('app.py').read_text(encoding='utf-8') == 'VALUE = 2\\n'\n"
                "    assert pathlib.Path('STAGE1.txt').read_text(encoding='utf-8') == 'step1\\n'\n"
                "    pathlib.Path('STAGE2.txt').write_text('step2\\n', encoding='utf-8')\n"
                "else:\n"
                "    pathlib.Path('app.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
                "    pathlib.Path('STAGE1.txt').write_text('step1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            cfg = Config(
                executor_mode="local_process",
                executor_command=[sys.executable, str(iter_script)],
                workspace_root=str(repo),
                artifact_store_dir=str(artifact_dir),
                step_delay=0.05,
                workers=1,
                mandate_permissions=["workspace.read", "workspace.write"],
            )
            app = Application(root / "state", cfg)
            app.start()
            try:
                r1 = app.engine.receive({
                    "source": "manual",
                    "external_id": "snap-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "case:snap",
                    "text": "@super-agent Update VALUE and STAGE1 (ITER_ONE)",
                    "addressed": True,
                })
                t1 = r1["task_id"]
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if app.store.task(t1)["task"]["status"] == "ready_for_review":
                        break
                    time.sleep(0.05)

                b1 = app.store.task(t1)
                self.assertEqual(b1["task"]["status"], "ready_for_review")
                snap_id = b1["thread"]["last_snapshot_id"]
                self.assertTrue(snap_id)
                self.assertTrue(any(a["kind"] == "workspace-snapshot" for a in b1["artifacts"]))

                # Simulate Worker 1's local worktree disk disappearing completely
                prev_wt = Path(b1["thread"]["last_worktree"])
                self.assertTrue(prev_wt.exists())
                shutil.rmtree(prev_wt)
                self.assertFalse(prev_wt.exists())

                # Trigger iteration 2 — another stateless Worker must restore from snapshot_id
                r2 = app.engine.receive({
                    "source": "manual",
                    "external_id": "snap-2",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "comment",
                    "thread_key": "case:snap",
                    "text": "@super-agent Add STAGE2 and verify snapshot restore (ITER_TWO)",
                    "addressed": True,
                })
                self.assertEqual(r2["decision"], "reopened")
                t2 = r2["task_id"]

                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if app.store.task(t2)["task"]["status"] == "ready_for_review":
                        break
                    time.sleep(0.05)

                b2 = app.store.task(t2)
                self.assertEqual(b2["task"]["status"], "ready_for_review")
                wt2 = Path(b2["thread"]["last_worktree"])
                self.assertEqual((wt2 / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
                self.assertEqual((wt2 / "STAGE1.txt").read_text(encoding="utf-8"), "step1\n")
                self.assertEqual((wt2 / "STAGE2.txt").read_text(encoding="utf-8"), "step2\n")

                # Integrity tamper check: corrupted snapshot JSON must be rejected
                snap_file = artifact_dir / f"{snap_id}.json"
                raw = json.loads(snap_file.read_text(encoding="utf-8"))
                raw["deleted"].append("tampered.txt")
                snap_file.write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaises(UserError):
                    app.workers.executor.snapshot_store.restore(snap_id, wt2)
            finally:
                app.close()

    def test_background_jobs_persist_without_guessing_legacy_ownership(self):
        with TemporaryDirectory(prefix="sa-sep-jobs-") as tmp:
            state_dir = Path(tmp) / "state"
            app1 = Application(state_dir, Config(step_delay=0.05))
            try:
                created = app1.engine.receive({
                    "source": "manual",
                    "external_id": "pj-1",
                    "repository": "example/demo",
                    "actor": "local-user",
                    "kind": "issue",
                    "thread_key": "web:pj-1",
                    "text": "@super-agent Persist job across restart",
                    "addressed": True,
                })
                th_id = created["thread_id"]
                job = app1.jobs.start_job(th_id, label="persist-probe", simulated_steps=1, notify_thread=False)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if app1.jobs.get_job(job["id"])["status"] == "completed":
                        break
                    time.sleep(0.03)
                self.assertEqual(app1.jobs.get_job(job["id"])["status"], "completed")

                # Simulate an orphaned running job left behind by a crash
                app1.store.upsert_background_job({
                    "id": "orphaned-job-1",
                    "thread_id": th_id,
                    "task_id": created["task_id"],
                    "label": "crashed-job",
                    "mode": "simulation",
                    "command": [],
                    "cwd": str(state_dir),
                    "status": "running",
                    "started_at": "2026-12-09T00:00:00Z",
                    "output_lines": [],
                    "output_bytes": 0,
                })
            finally:
                app1.close()

            # Reopen Application in fresh process instance
            app2 = Application(state_dir, Config(runtime_role="control-plane"))
            app2.start()
            try:
                restored_done = app2.jobs.get_job(job["id"])
                self.assertEqual(restored_done["status"], "completed")
                restored_crash = app2.jobs.get_job("orphaned-job-1")
                self.assertEqual(restored_crash["status"], "running")
                self.assertTrue(restored_crash["recovery_required"])
                self.assertIsNone(restored_crash["owner_id"])
                self.assertEqual(len(app2.jobs.list_jobs(thread_id=th_id)), 2)
            finally:
                app2.close()

    def test_schema_v5_version_and_cli_worker_role_smoke(self):
        root = Path(__file__).resolve().parent.parent
        with TemporaryDirectory(prefix="sa-sep-cli-") as directory:
            state_dir = Path(directory) / "state"
            app = Application(state_dir, Config())
            try:
                version = app.store.db.execute("PRAGMA user_version").fetchone()[0]
                self.assertGreaterEqual(version, 5)
            finally:
                app.close()

            env = dict(os.environ, PYTHONUTF8="1", SUPER_AGENT_DATABASE_URL="")
            proc = subprocess.Popen(
                [sys.executable, "-u", "-B", "-m", "super_agent", "--role", "worker",
                 "--state-dir", str(state_dir), "--config", str(root / "config/default.example.json")],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            try:
                line1 = proc.stdout.readline()
                self.assertIn("WORKER", line1)
                self.assertIn("role=worker", line1)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
