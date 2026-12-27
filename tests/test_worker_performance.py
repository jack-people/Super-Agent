"""Worker concurrency, reduced read set, lease and Git baseline regressions."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure import execution_lease
from super_agent.runtime import worker_resources
from super_agent.runtime.executors import ConfiguredProcessExecutor
from super_agent.runtime.workspace_binding import WorkspaceBindingError, read_repo_head
from tests import test_worker_scaling as scaling
from tests.p1_test_paths import git_temporary_directory
from tests.test_workspace_binding import _init_repo


class WorkerPerformance(unittest.TestCase):
    def test_slots_respect_requested_cpu_and_db_budgets(self):
        cfg = Config(workers=8, postgres_pool_max_size=4, worker_pool_reserve=2, worker_cpus_per_slot=2)
        with patch.object(worker_resources, "cpu_count", return_value=6):
            self.assertEqual(worker_resources.capacity(cfg, "postgresql")["slots"], 2)
            self.assertEqual(worker_resources.capacity(cfg, "sqlite")["slots"], 3)
            self.assertEqual(worker_resources.capacity(Config(workers=8), "postgresql")["slots"], 8)
            self.assertEqual(worker_resources.capacity(replace(cfg, worker_cpus_per_slot=8), "sqlite")["slots"], 1)
        for value in (-1, True, 1.5, 2048):
            with self.assertRaises(UserError):
                Config(worker_cpus_per_slot=value)
            with self.assertRaises(UserError):
                Config(worker_pool_reserve=value)
        with self.assertRaises(UserError):
            Config(postgres_pool_max_size=2, worker_pool_reserve=2)

    def test_idle_slots_share_fallback_scans(self):
        probe = worker_resources.IdleProbe()
        with patch.object(worker_resources.time, "monotonic", side_effect=[1, 1, 1.2, 1.3]):
            self.assertEqual([probe.due() for _ in range(4)], [True, False, False, True])

    def test_bounded_metrics_release_slot_after_exception(self):
        stats = worker_resources.WorkerMetrics()
        with self.assertRaises(RuntimeError), stats.phase("worker"):
            self.assertEqual(stats.snapshot()["active"], 1)
            raise RuntimeError()
        for _ in range(300):
            stats.record("claim", time.perf_counter())
        snapshot = stats.snapshot()
        self.assertEqual((snapshot["active"], snapshot["peak"]), (0, 1))
        self.assertEqual(snapshot["phases_ms"]["claim"]["samples"], 256)

    def test_worker_does_not_fetch_full_log_bundle_on_critical_path(self):
        cfg = scaling.settings(workers=4, worker_cpus_per_slot=2)
        with TemporaryDirectory() as tmp, closing(Application(Path(tmp), cfg)) as app:
            ticket = scaling.submit(app)
            with (patch.object(app.store, "task", side_effect=AssertionError("full task read")) as heavy,
                  patch.object(worker_resources, "cpu_count", return_value=2)):
                app.workers.start()
                scaling.wait_for(lambda: app.workers.snapshot()["phases_ms"].get("finish"))
                heavy.assert_not_called()
            self.assertEqual(app.store.task(ticket)["task"]["status"], "ready_for_review")
            stats = app.monitor.snapshot()["workers"]
            self.assertEqual((stats["slots"], stats["live"], stats["peak"]), (1, 1, 1))
            self.assertIn("claim", stats["phases_ms"])
            self.assertIn("executor", stats["phases_ms"])

    def test_owned_state_is_fresh_and_rejects_cancellation_wrong_worker_and_expiry(self):
        with TemporaryDirectory() as tmp, closing(Application(Path(tmp), scaling.settings())) as app:
            task = scaling.submit(app)
            worker = app.workers.identity(1)
            lease = execution_lease.Execution(app.store, worker, 30, app.workers._pulse)
            with lease.lifetime():
                assignment = app.engine.claim(worker)["assignment_id"]
                with app.store.tx() as db:
                    def current(**kw):
                        return execution_lease.owned_state(db, app.store, task, assignment, **kw)

                    self.assertEqual(current()["status"], "running")
                    self.assertIsNone(current(worker="other"))
                    db.execute("UPDATE tasks SET cancel_requested=1 WHERE id=?", (task,))
                    self.assertIsNone(current(allow_cancel=False))
                    self.assertTrue(current()["cancel_requested"])
                    db.execute("UPDATE assignments SET lease_until_ms=0 WHERE id=?", (assignment,))
                    self.assertIsNone(current())

    def test_git_checkout_requires_fixed_commit_and_protects_existing_branch(self):
        with git_temporary_directory() as folder:
            root = Path(folder)
            repo = root / "origin"
            base = _init_repo(repo, "first")
            subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "newer"],
                           capture_output=True, check=True)
            runner = ConfiguredProcessExecutor(Config(workspace_root=str(repo), executor_command=("git",)))
            binding = dict(project_id="p", repo_root=str(repo), base_commit=base, binding_version=1)
            task = dict(id="a" * 32, attempt=1, project_id="p", workspace_binding=binding)
            with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
                tree, branch = runner._prepare_worktree(task, root / "one")
            self.assertEqual(calls.call_count, 2)
            self.assertIn("--no-checkout", calls.call_args_list[0].args[0])
            self.assertIn("checkout", calls.call_args_list[1].args[0])
            self.assertTrue((tree / "README.md").is_file())
            self.assertEqual(read_repo_head(tree), base)
            self.assertEqual(runner._prepare_worktree(
                dict(task, reuse_existing_workspace=True, previous_branch=branch), root / "one"), (tree, branch))
            collision = root / "collision"
            with patch("super_agent.runtime.executors.time.time", return_value=int(branch[-6:]) / 1000 + 0.0001):
                with self.assertRaisesRegex(RuntimeError, "checkout failed"):
                    runner._prepare_worktree(task, collision)
            self.assertFalse((collision / "repo").exists())
            self.assertEqual(subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", branch], text=True).strip(), base)
            self.assertTrue((tree / "README.md").is_file())
            blob = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD:README.md"],
                                           text=True).strip()
            for i, invalid in enumerate(("HEAD", "--invalid", "0" * 40, blob), 2):
                target = root / str(i)
                with self.assertRaises((WorkspaceBindingError, RuntimeError)):
                    runner._prepare_worktree(dict(task, attempt=i, workspace_binding=dict(binding, base_commit=invalid)),
                                             target)
                self.assertFalse((target / "repo").exists())
