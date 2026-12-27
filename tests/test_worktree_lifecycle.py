"""Verify repository admission and the exact boundaries of worker-owned cleanup."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure import execution_lease
from super_agent.runtime.executors import (ConfiguredProcessExecutor, SimulatedExecutor,
                                           WorktreeLockTimeout, _worktree_git_lock)
from super_agent.runtime.worktree_lifecycle import WorktreeMaintenance, Preserve, git, release_branches
from super_agent.runtime.worker_resources import WorkerMetrics
from tests.p1_test_paths import cleanup_temporary_directory, short_temporary_directory


class TreeTests(unittest.TestCase):
    def setUp(self):
        tmp = short_temporary_directory("sa-tree-")
        self.addCleanup(cleanup_temporary_directory, tmp)
        self.root = Path(tmp.name)
        self.cfg = Config(managed_workspace_root=str(self.root / "managed"), worker_repo_limit=1,
                          worker_worktree_grace_seconds=0, step_delay=0, workers=1)
        self.app = Application(self.root / "state", self.cfg)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.a = self.project()
        self.repo = Path(self.a["root_ref"])
        self.directory = self.app.workers.directory
        self.gc = WorktreeMaintenance(self.store, self.cfg, self.directory, WorkerMetrics())

    def project(self):
        return self.app.projects.create_managed_project(
            repository=self.cfg.repository, owner="local-user", source="manual", display_name=uuid4().hex)

    def submit(self, project):
        key = uuid4().hex
        return self.app.engine.receive(dict(
            source="manual", external_id=key, kind="issue", project_id=project["id"],
            repository=self.cfg.repository, actor="local-user", addressed=True, thread_key="web:" + key,
            text="Implement a counter and verify it"))["task_id"]

    def test_saturated_project_leaves_another_project_runnable(self):
        first = self.submit(self.a)
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (first,))
        second = self.submit(self.a)
        other = self.submit(self.project())
        with self.store.tx() as db:
            def pick(limit=1):
                return self.store.next_queued_task(db, repository=self.cfg.repository, repo_limit=limit)
            self.assertEqual(pick()["id"], other)
            db.execute("UPDATE tasks SET status='pausing' WHERE id=?", (first,))
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (other,))
            self.assertIsNone(pick())
            self.assertEqual(pick(0)["id"], second)
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (first,))
            self.assertEqual(pick()["id"], second)

    def test_idle_project_preference_yields_to_old_work(self):
        first = self.submit(self.a)
        older = self.submit(self.a)
        idle = self.submit(self.project())
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET status='running' WHERE id=?", (first,))
            db.execute("UPDATE tasks SET created_at='2099-01-01' WHERE id=?", (older,))
            db.execute("UPDATE tasks SET created_at='2099-01-02' WHERE id=?", (idle,))
            def pick():
                return self.store.next_queued_task(db, repository=self.cfg.repository, repo_limit=2)["id"]
            self.assertEqual(pick(), idle)
            db.execute("UPDATE tasks SET created_at='2000-01-01' WHERE id=?", (older,))
            self.assertEqual(pick(), older)

    def allocate(self, *, publish=False):
        task_id = self.submit(self.a)
        worker = self.app.workers.identity(1)
        owner = execution_lease.Execution(self.store, worker, 60, self.app.workers._pulse)
        owner.worktrees = self.gc
        with owner.lifetime():
            task = self.app.engine.claim(worker)
            self.assertEqual(task["id"], task_id)
            code = task["assignment_id"]
            directory = self.directory / code[:2] / code
            with self.store.tx() as db:
                db.execute("UPDATE tasks SET workspace=? WHERE id=?", (str(directory), task_id))
            runner = ConfiguredProcessExecutor(replace(self.cfg, workspace_root=str(self.repo), executor_command=("git",)))
            self.tree, self.branch = runner._prepare_worktree(task, directory)
            self.assertTrue(task["_temporary_tree"])
            self.assertEqual(self.gc.sweep(), 0)
            self.assertTrue(self.tree.exists())
            meta = dict(worktree=str(self.tree), branch=self.branch) if publish else {}
            report = SimulatedExecutor._write_report(directory, task, dict(mode="simulation"), "review", meta)
            self.app.engine.finish(task_id, report["status"], workspace=report["workspace"],
                                   result=report["result"], assignment_id=code)
        self.task = task_id
        self.assignment = code

    def row(self):
        with self.store.tx(write=False) as db:
            return dict(db.execute("SELECT * FROM worker_worktrees WHERE assignment_id=?",
                                   (self.assignment,)).fetchone())

    def seed(self):
        (self.repo / "src").mkdir()
        (self.repo / "src" / "tracked").write_bytes(b"baseline")
        git(self.repo, "add", "src/tracked")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-m", "baseline")

    def test_staged_changes_are_preserved(self):
        self.seed()
        self.allocate()
        path = self.tree / "src" / "tracked"
        path.write_bytes(b"edited")
        git(self.tree, "add", "src/tracked")
        path.write_bytes(b"baseline")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertEqual(git(self.tree, "show", ":src/tracked"), b"edited")

    def test_cleans_only_the_registered_tree_retains_report_and_handles_replay(self):
        self.seed()
        self.allocate()
        self.assertEqual((self.tree / "src" / "tracked").read_bytes(), b"baseline")
        old = self.row()
        report = self.tree.parent / "report.json"
        before = report.read_bytes()
        self.assertGreater(self.gc.sweep(), 0)
        self.assertEqual(self.row()["state"], "reclaimed", self.row()["reason"])
        self.assertEqual(report.read_bytes(), before)
        self.assertFalse(self.tree.exists())
        self.assertEqual((self.repo / "src" / "tracked").read_bytes(), b"baseline")
        self.assertFalse(git(self.repo, "branch", "--list", self.branch))
        self.assertEqual(self.gc.sweep(), 0)
        self.tree.mkdir()
        (self.tree / "new").write_text("replacement")
        with self.assertRaises((Preserve, OSError)):
            self.gc.retire(old)
        self.assertTrue((self.tree / "new").is_file())

    def test_preserves_published_clean_tree(self):
        self.allocate(publish=True)
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.is_dir())

    def test_keeps_ignored_and_untracked_files(self):
        self.allocate()
        (self.repo / ".git/info/exclude").write_text("*.local\n")
        file = self.tree / "important.local"
        file.write_text("preserve me")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertEqual(file.read_text(), "preserve me")

    def test_missing_or_corrupt_report_keeps_tree(self):
        self.allocate()
        (self.tree.parent / "report.json").write_text("{}")
        self.gc.sweep()
        self.assertEqual(self.row()["reason"], "report_unverified")
        self.assertTrue(self.tree.is_dir())

    def test_rechecks_changed_workspace_before_removal(self):
        self.allocate()
        reserve = self.gc._reserve
        def change(*args):
            ok = reserve(*args)
            (self.tree / "late").write_text("late")
            return ok
        with patch.object(self.gc, "_reserve", change):
            self.gc.sweep()
        self.assertEqual(self.row()["reason"], "changed")
        self.assertTrue((self.tree / "late").exists())

    def test_other_node_and_grace_period_cannot_reap(self):
        self.allocate()
        for root, grace in ((self.root / "another", 0), (self.directory, 60)):
            gc = WorktreeMaintenance(self.store, replace(self.cfg, worker_worktree_grace_seconds=grace),
                                     root, WorkerMetrics())
            self.assertEqual(gc.sweep(), 0)
        self.assertTrue(self.tree.exists())

    def test_lease_replacement_or_changed_binding_stops_removal(self):
        self.allocate()
        with self.store.tx() as db:
            db.execute("UPDATE execution_bindings SET assignment_id='different' WHERE task_id=?", (self.task,))
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.is_dir())

    def test_checkpoint_keeps_tree(self):
        self.allocate()
        with self.store.tx() as db:
            db.execute("INSERT INTO ctx_checkpoints(task_id,revision,created_at) VALUES(?,1,'test')", (self.task,))
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.is_dir())

    def test_interrupted_after_git_remove_can_finish_reference_cleanup(self):
        self.allocate()
        row = self.row()
        self.assertTrue(self.gc._reserve(row, self.repo, self.tree))
        git(self.repo, "worktree", "remove", str(self.tree))
        restarted = WorktreeMaintenance(self.store, self.cfg, self.directory, WorkerMetrics())
        restarted.sweep()
        self.assertEqual(self.row()["state"], "reclaimed")
        self.assertFalse(git(self.repo, "branch", "--list", self.branch))

    def test_foreign_admin_and_moved_branch_are_not_removed(self):
        self.allocate()
        with self.store.tx() as db:
            db.execute("UPDATE worker_worktrees SET admin_id='../forbidden'")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.is_dir())

    def test_locked_tree_retained(self):
        self.allocate()
        git(self.repo, "worktree", "lock", str(self.tree))
        self.gc.sweep()
        self.assertEqual(self.row()["reason"], "locked")
        self.assertTrue(self.tree.is_dir())

    def test_empty_residual_root_only_after_git_deregistration(self):
        self.allocate()
        def partial(repo, *args, **kwargs):
            value = git(repo, *args, **kwargs)
            if args[:2] == ("worktree", "remove"):
                self.tree.mkdir()
                raise Preserve("git_rejected")
            return value
        with patch("super_agent.runtime.worktree_lifecycle.git", side_effect=partial):
            self.gc.sweep()
        self.assertEqual(self.row()["state"], "reclaimed")
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.gc.snapshot()["empty_root_recovered"], 1)

    def test_new_files_stop_residual_root_cleanup(self):
        self.allocate()
        def partial(repo, *args, **kwargs):
            value = git(repo, *args, **kwargs)
            if args[:2] == ("worktree", "remove"):
                self.tree.mkdir()
                (self.tree / "new").write_bytes(b"keep")
                raise Preserve("git_rejected")
            return value
        with patch("super_agent.runtime.worktree_lifecycle.git", side_effect=partial):
            self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertEqual((self.tree / "new").read_bytes(), b"keep")

    def test_busy_project_does_not_block_retirement_in_other_project(self):
        self.allocate()
        first, first_repo = self.tree, self.repo
        self.a = self.project()
        self.repo = Path(self.a["root_ref"])
        with patch.object(self.gc, "sweep", return_value=0):
            self.allocate()

        def lock(repo, **kw):
            if repo == first_repo:
                raise WorktreeLockTimeout()
            return _worktree_git_lock(repo, **kw)

        with patch("super_agent.runtime.worktree_lifecycle._worktree_git_lock", side_effect=lock):
            self.assertGreater(self.gc.sweep(), 0)
        self.assertTrue(first.exists())
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.gc.snapshot()["busy_batches"], 1)
        self.gc.sweep()
        self.assertFalse(first.exists())
        self.assertEqual(self.gc.snapshot()["reclaimed"], 2)

    def test_ref_timeout_leaves_retryable_progress(self):
        self.allocate()
        with patch("super_agent.runtime.worktree_lifecycle.release_branches", side_effect=WorktreeLockTimeout):
            self.gc.sweep()
        self.assertEqual(self.row()["state"], "ref_pending")
        self.assertEqual(self.row()["reason"], "repo_busy")
        self.assertTrue(git(self.repo, "branch", "--list", self.branch))
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "reclaimed")
        self.assertEqual(self.row()["reason"], "")
        self.assertFalse(git(self.repo, "branch", "--list", self.branch))

    def test_batch_keeps_checked_out_and_moved_refs(self):
        self.allocate()
        base = self.row()["base_commit"]
        git(self.repo, "branch", "sa/to-release", base)
        git(self.repo, "branch", "sa/moved", base)
        blocked = release_branches(self.repo, {self.branch: base, "sa/to-release": base, "sa/moved": "0" * 40})
        self.assertEqual(blocked, {self.branch, "sa/moved"})
        self.assertTrue(git(self.repo, "branch", "--list", "sa/moved"))
        self.assertFalse(git(self.repo, "branch", "--list", "sa/to-release"))
        self.assertTrue(self.tree.exists())

    def test_failed_preparation_never_recursively_deletes_modified_tree(self):
        self.allocate()
        new = self.tree / "late"
        new.write_text("keep")
        runner = ConfiguredProcessExecutor(replace(self.cfg, workspace_root=str(self.repo), executor_command=("git",)))
        runner._discard_worktree(self.repo, self.tree, self.branch, self.row()["base_commit"])
        self.assertEqual(new.read_text(), "keep")
        self.assertTrue(git(self.repo, "branch", "--list", self.branch))

    def test_job_and_future_job_fence(self):
        self.allocate()
        with self.store.tx(write=False) as db:
            thread_id = db.execute("SELECT thread_id FROM tickets WHERE id=?", (self.task,)).fetchone()["thread_id"]
        self.app.jobs.start_job(thread_id, cwd=str(self.tree), simulated_steps=20)
        self.gc.sweep()
        self.assertEqual(self.row()["reason"], "job")
        self.assertTrue(self.tree.exists())
        with self.store.tx() as db:
            db.execute("UPDATE worker_worktrees SET state='removing'")
        with self.assertRaisesRegex(UserError, "retired"):
            self.app.jobs.start_job(thread_id, cwd=str(self.tree))

    def test_moved_head_retained(self):
        self.allocate()
        git(self.tree, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "moved")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.exists())

    def test_temporary_readonly_result_never_promises_a_removed_path(self):
        for inspection, files, keep in ((False, [], True), (True, ["edit"], True), (True, [], False)):
            task = {"_temporary_tree": True, "_inspection": inspection, "base_commit": "b" * 40}
            report = dict(branch="test", worktree="test", changed_files=files)
            meta = report.copy()
            ConfiguredProcessExecutor._inspection_report(task, report, meta)
            for data in (report, meta):
                self.assertIs("branch" in data, keep)
                self.assertIs("worktree" in data, keep)
                if not keep:
                    self.assertEqual(data["base_commit"], task["base_commit"])


@unittest.skipUnless(os.getenv("SUPER_AGENT_TEST_WORKTREE_DSN"), "dedicated empty PostgreSQL database required")
class PostgresAdmission(unittest.TestCase):
    def test_racing_transactions_respect_each_project_limit(self):
        import psycopg
        from super_agent.infrastructure.postgres_store import PostgresStore
        dsn = os.environ["SUPER_AGENT_TEST_WORKTREE_DSN"]
        with psycopg.connect(dsn) as db:
            if (not db.info.dbname.endswith("_test") or db.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema='public' LIMIT 1").fetchone()):
                raise RuntimeError("refusing non-test or non-empty database")
        store = PostgresStore(dsn)
        self.addCleanup(store.close)
        with store.tx() as db:
            for i in range(12):
                key = uuid4().hex
                project = "first" if i < 8 else "second"
                db.execute("INSERT INTO events(id,source,external_id,repository,payload,decision,reason,created_at) "
                           "VALUES(?,'manual',?,'test','{}','accepted','test','2026-01-01')", (key, key))
                db.execute("INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,"
                           "project_id) VALUES(?,?,'test','u','t','x','queued',?,'2026-01-01',?)",
                           (key, key, f"2026-01-01T00:00:{i:02}", project))
        barrier = threading.Barrier(6)

        def race(_):
            barrier.wait(timeout=10)
            with store.tx() as db:
                row = store.next_queued_task(db, repository="test", repo_limit=1)
                if row:
                    db.execute("UPDATE tasks SET status='running' WHERE id=?", (row["id"],))
                    return row["project_id"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(race, range(6)))
        self.assertCountEqual([p for p in claimed if p], ["first", "second"])
        with store.tx() as db:
            self.assertIsNone(store.next_queued_task(db, repository="test", repo_limit=1))
            db.execute("UPDATE tasks SET status='paused' WHERE status='running' AND project_id='first'")
            self.assertEqual(store.next_queued_task(db, repository="test", repo_limit=1)["project_id"], "first")


class Limits(unittest.TestCase):
    def test_bad_settings(self):
        for fields in (dict(worker_repo_limit=-1), dict(worker_repo_limit=True), dict(worker_worktree_gc=1),
                       dict(worker_worktree_grace_seconds=-1), dict(worker_worktree_grace_seconds=0.2)):
            with self.assertRaises(UserError):
                Config(**fields)
