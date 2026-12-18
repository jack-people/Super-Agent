"""Stage D tests: per-project workspace binding, fixed baseline and snapshot ownership (T18/T21/T22)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.application.projects import ProjectService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.runtime.executors import ConfiguredProcessExecutor
from super_agent.runtime.workspace_binding import (
    WorkspaceBindingError,
    binding_from_task,
    binding_workspace,
    read_repo_head,
    resolve_task_binding,
    verify_base_commit,
    verified_linked_worktree,
)
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore


def _init_repo(repo: Path, marker: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "README.md").write_text(marker, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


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


class WorkspaceBindingTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_t18_bound_task_pins_project_repo_and_fixed_commit(self):
        root = self._temp()
        cfg = _cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        svc = ProjectService(app.store, cfg, root / "state")
        # Registration validates the root exists; create it as a git repo first.
        repo_a = root / "repoA"
        _init_repo(repo_a, "PROJECT_A_MARKER")
        base_commit = read_repo_head(repo_a)
        proj = svc.register_project(
            project_id="projA", repository="example/demo", owner="u1", source="manual",
            display_name="A", root_ref=str(root / "repoA"),
        )

        task = {
            "id": "a" * 32, "project_id": proj["id"], "binding_version": proj["binding_version"],
            "base_commit": base_commit, "attempt": 1, "assignment_id": "asgA",
        }
        stamp = "2026-12-17T00:00:00.000+00:00"
        with app.store.tx() as db:
            db.execute(
                "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at,project_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("ev-a" * 8, "manual", "ev-a", "example/demo", "{}", "accepted", "test",
                 task["id"], stamp, proj["id"]),
            )
            db.execute(
                "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,project_id,binding_version,base_commit) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task["id"], "ev-a" * 8, "example/demo", "u1", "A", "build A", "claimed",
                 stamp, stamp, proj["id"], proj["binding_version"], base_commit),
            )
        binding = resolve_task_binding(task, app.store, cfg)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.repo_root, str(repo_a.resolve()))
        self.assertEqual(binding.base_commit, base_commit)
        self.assertNotEqual(binding.repo_root, str(cfg.workspace_root or ""))
        # binding_from_task round-trips and re-verifies.
        rebuilt = binding_from_task({"workspace_binding": binding.to_dict()})
        self.assertEqual(rebuilt, binding)

        # Moving HEAD / mutating global dir cannot change the bound baseline.
        (repo_a / "README.md").write_text("PROJECT_A_CHANGED", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_a), "commit", "-am", "change"], check=True, capture_output=True)
        self.assertNotEqual(read_repo_head(repo_a), base_commit)
        self.assertEqual(binding.base_commit, base_commit)
        verify_base_commit(binding.repo_root, binding.base_commit)

    def test_t18_baseline_unavailable_blocks_without_global_fallback(self):
        root = self._temp()
        cfg = _cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        svc = ProjectService(app.store, cfg, root / "state")
        repo_a = root / "repoA"
        _init_repo(repo_a, "A")
        proj = svc.register_project(
            project_id="projB", repository="example/demo", owner="u1", source="manual",
            display_name="B", root_ref=str(repo_a),
        )
        task = {
            "id": "b" * 32, "project_id": proj["id"], "binding_version": proj["binding_version"],
            "base_commit": "f" * 40, "attempt": 1, "assignment_id": "asgB",
        }
        with self.assertRaises(WorkspaceBindingError):
            resolve_task_binding(task, app.store, cfg)
        # Unbound tasks return None and keep legacy behaviour.
        self.assertIsNone(resolve_task_binding({"id": "c" * 32}, app.store, cfg))

    def test_t18_workspace_run_directory_is_task_and_assignment_scoped(self):
        root = self._temp()
        p1 = binding_workspace(root / "managed", "projA", "t" * 32, 2, "asg1")
        p2 = binding_workspace(root / "managed", "projB", "t" * 32, 2, "asg2")
        self.assertNotEqual(p1, p2)
        self.assertIn("projA", p1.parts)
        self.assertIn("2-asg1", p1.parts)

    def test_t21_snapshot_restores_add_delete_and_empty_files_with_ownership(self):
        root = self._temp()
        store = WorkspaceSnapshotStore(root / "snapshots")
        source = root / "repo"
        _init_repo(source, "A")
        (source / "del.txt").write_text("delete me", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(source), "commit", "-m", "add del"], check=True, capture_output=True)
        (source / "del.txt").unlink()  # tracked deletion
        (source / "empty.txt").write_text("", encoding="utf-8")  # new empty file
        snap = store.capture(
            source, "git", ticket_id="t" * 32, attempt=1,
            project_id="projA", binding_version=3, base_commit="a" * 40,
        )
        self.assertIsNotNone(snap)
        target = root / "newrepo"
        _init_repo(target, "B")
        (target / "del.txt").write_text("old", encoding="utf-8")
        applied = store.restore(
            snap["snapshot_id"], target,
            expected_project_id="projA", expected_base_commit="a" * 40, expected_ticket_id="t" * 32,
        )
        self.assertGreater(applied, 0)
        self.assertEqual((target / "empty.txt").read_text(encoding="utf-8"), "")
        self.assertFalse((target / "del.txt").exists())

    def test_t22_wrong_project_corrupt_and_unowned_snapshots_are_blocked(self):
        root = self._temp()
        store = WorkspaceSnapshotStore(root / "snapshots")
        source = root / "repo"
        _init_repo(source, "A")
        (source / "x.txt").write_text("x", encoding="utf-8")
        snap = store.capture(
            source, "git", ticket_id="t" * 32, attempt=1,
            project_id="projA", binding_version=1, base_commit="a" * 40,
        )
        target = root / "target"
        _init_repo(target, "B")

        with self.assertRaises(Exception):
            store.restore(snap["snapshot_id"], target, expected_project_id="projB")
        with self.assertRaises(Exception):
            store.restore(snap["snapshot_id"], target, expected_base_commit="b" * 40)
        with self.assertRaises(Exception):
            store.restore("snap-missing", target)

        # Corrupt the manifest; integrity check must block before writing.
        manifest = root / "snapshots" / f"{snap['snapshot_id']}.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        first_key = next(iter(data["files"]))
        data["files"][first_key] = "Y29ycnVwdGVk"  # "corrupted" base64
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(Exception):
            store.restore(
                snap["snapshot_id"], target, expected_project_id="projA",
                expected_base_commit="a" * 40, expected_ticket_id="t" * 32,
            )

    def test_t22_legacy_snapshot_without_owner_rejected_when_ownership_expected(self):
        root = self._temp()
        store = WorkspaceSnapshotStore(root / "snapshots")
        source = root / "repo"
        _init_repo(source, "A")
        (source / "x.txt").write_text("x", encoding="utf-8")
        snap = store.capture(source, "git", ticket_id="t" * 32, attempt=1)
        target = root / "target"
        _init_repo(target, "B")
        with self.assertRaises(Exception):
            store.restore(snap["snapshot_id"], target, expected_project_id="projA")
        # Legacy call (no expectations) still works.
        self.assertGreater(store.restore(snap["snapshot_id"], target), 0)

    def test_w3_approval_pins_base_commit_across_restart_and_head_move(self):
        from unittest.mock import patch
        import test_direct_model_executor as dm

        root = self._temp()
        repo = root / "repo"
        _init_repo(repo, "APPROVED_BASE")
        base = read_repo_head(repo)
        fixture = dm.DirectModelExecutorTests()
        cfg = fixture._config(
            repo, evaluator_mode="model_gateway", executor_review_enabled=True,
            workspace_mode="isolated", managed_workspace_root=str(root / "managed"),
            allowed_actors=("local-user",),
        )
        state = root / "state"
        app = Application(state, cfg)
        try:
            project = ProjectService(app.store, cfg, state).register_project(
                project_id="projA", repository="example/demo", owner="local-user", source="manual",
                display_name="A", root_ref=str(repo),
            )
            request = fixture.event(project_id=project["id"], thread_key="test:approved")
            with patch("super_agent.application.requirements.analyze", return_value=dm._draft()):
                proposal = app.engine.receive(request)
            self.assertEqual(proposal["decision"], "clarify")
            self.assertIsNone(proposal.get("task_id"))
            approval = proposal["clarification_prompt"].split("「")[-1].split("」")[0]
            created = app.engine.receive(dict(request, external_id="approval", text=approval))
            self.assertEqual(created["decision"], "accepted")
            task = app.store.task(created["task_id"])["task"]
            self.assertEqual(task["project_id"], project["id"])
            self.assertEqual(task["base_commit"], base)

            # Move HEAD, then replay the approval: the original baseline must survive both.
            dm._commit_file(repo, "after.py", "x = 3")
            moved = read_repo_head(repo)
            self.assertNotEqual(moved, base)
            duplicate = app.engine.receive(dict(request, external_id="approval", text=approval))
            self.assertTrue(duplicate.get("duplicate"))
            self.assertEqual(app.store.task(created["task_id"])["task"]["base_commit"], base)
        finally:
            app.close()

        reopened = Application(state, cfg)
        try:
            claimed = reopened.engine.claim(worker_id="w-approval")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["id"], created["task_id"])
            self.assertEqual(claimed["base_commit"], base)
            self.assertNotEqual(claimed["base_commit"], moved)
        finally:
            reopened.close()

    def test_w3_empty_base_commit_is_blocked_and_pinned_value_survives_head_move(self):
        root = self._temp()
        repo = root / "repo"
        base = _init_repo(repo, "BASE")
        cfg = _cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        project = ProjectService(app.store, cfg, root / "state").register_project(
            project_id="projW3", repository="example/demo", owner="u1", source="manual",
            display_name="W3", root_ref=str(repo),
        )
        task = {
            "id": "d" * 32, "project_id": project["id"], "binding_version": project["binding_version"],
            "attempt": 1, "assignment_id": "asgW3", "base_commit": base,
        }
        (repo / "README.md").write_text("moved", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "commit", "-am", "move"], check=True, capture_output=True)
        resolved = resolve_task_binding(task, app.store, cfg, persist=False)
        self.assertEqual(resolved.base_commit, base)

        with self.assertRaises(WorkspaceBindingError) as caught:
            resolve_task_binding(dict(task, base_commit=""), app.store, cfg, persist=False)
        self.assertIn("base_commit", str(caught.exception))
        with self.assertRaises(WorkspaceBindingError) as caught:
            resolve_task_binding(dict(task, base_commit="f" * 40), app.store, cfg, persist=False)
        self.assertIn("does not belong", str(caught.exception))

    def test_w1_w2_linked_worktree_reuse_inheritance_snapshot_and_rejections(self):
        root = self._temp()
        cfg = _cfg(root)
        repo = root / "source"
        base = _init_repo(repo, "approved")
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        project = ProjectService(app.store, cfg, root / "state").register_project(
            project_id="projW1", repository="example/demo", owner="u1", source="manual",
            display_name="W1", root_ref=str(repo),
        )
        task = {
            "id": "a" * 32, "project_id": "projW1", "binding_version": project["binding_version"],
            "attempt": 1, "assignment_id": "a1", "base_commit": base,
        }
        binding = resolve_task_binding(task, app.store, cfg, persist=False)
        task["workspace_binding"] = binding.to_dict()
        runner = object.__new__(ConfiguredProcessExecutor)
        runner.git = "git"
        runner.snapshot_store = WorkspaceSnapshotStore(root / "snap")
        tree, branch = runner._prepare_worktree(task, root / "one")
        self.assertEqual(branch[: len(f"sa/{task['id'][:12]}-1-")], f"sa/{task['id'][:12]}-1-")
        self.assertEqual(read_repo_head(tree), base)
        self.assertTrue(verified_linked_worktree(repo, tree, ticket_id=task["id"]) == branch)

        # Same-ticket reuse returns the same worktree and keeps uncommitted changes.
        (tree / "README.md").write_text("changed", encoding="utf-8")
        (tree / "empty.txt").write_text("", encoding="utf-8")
        reused, reused_branch = runner._prepare_worktree(dict(task, reuse_existing_workspace=True), root / "one")
        self.assertEqual(reused.resolve(), tree.resolve())
        self.assertEqual(reused_branch, branch)
        self.assertEqual((reused / "README.md").read_text(encoding="utf-8"), "changed")
        self.assertEqual((reused / "empty.txt").read_text(encoding="utf-8"), "")

        # Another ticket of the same repository cannot reuse this worktree.
        other_task = dict(task, id="b" * 32, attempt=1, assignment_id="b1")
        runner._prepare_worktree(other_task, root / "other")
        with self.assertRaises(WorkspaceBindingError) as caught:
            runner._prepare_worktree(dict(task, reuse_existing_workspace=True), root / "other")
        self.assertIn("another ticket", str(caught.exception))

        # Cross-round inheritance copies the authorized changes into a fresh worktree.
        inherited, inherit_branch = runner._prepare_worktree(
            dict(task, previous_worktree=str(tree), resume_required=True, resume_source=task["id"],
                 id="c" * 32, attempt=2, assignment_id="a2"),
            root / "inherit",
        )
        self.assertEqual(inherit_branch[: len(f"sa/{'c' * 12}-2-")], f"sa/{'c' * 12}-2-")
        self.assertEqual((inherited / "README.md").read_text(encoding="utf-8"), "changed")
        self.assertEqual((inherited / "empty.txt").read_text(encoding="utf-8"), "")

        # Snapshot recovery works for the same ticket and for an authorized source ticket.
        snap = runner.snapshot_store.capture(
            tree, "git", ticket_id=task["id"], attempt=1,
            project_id="projW1", binding_version=project["binding_version"], base_commit=base,
        )
        self.assertIsNotNone(snap)
        same_tree, _ = runner._prepare_worktree(
            dict(task, previous_snapshot_id=snap["snapshot_id"], resume_required=True, attempt=2),
            root / "two",
        )
        self.assertEqual((same_tree / "README.md").read_text(encoding="utf-8"), "changed")
        cross_task = dict(
            task, id="e" * 32, attempt=1, assignment_id="e1",
            previous_snapshot_id=snap["snapshot_id"], resume_required=True, resume_source=task["id"],
        )
        cross_tree, _ = runner._prepare_worktree(cross_task, root / "three")
        self.assertEqual((cross_tree / "README.md").read_text(encoding="utf-8"), "changed")
        with self.assertRaises(Exception):
            runner.snapshot_store.restore(
                snap["snapshot_id"], tree, expected_project_id="projOther",
                expected_ticket_id=task["id"], expected_base_commit=base,
            )

        # Wrong branch and external repository are rejected with distinct reasons.
        subprocess.run(["git", "-C", str(tree), "switch", "-c", "unexpected"], check=True, capture_output=True)
        with self.assertRaises(WorkspaceBindingError) as caught:
            runner._prepare_worktree(dict(task, reuse_existing_workspace=True), root / "one")
        self.assertIn("another ticket", str(caught.exception))
        foreign_ws = root / "foreign"
        _init_repo(foreign_ws / "repo", "foreign")
        with self.assertRaises(WorkspaceBindingError) as caught:
            runner._prepare_worktree(dict(task, reuse_existing_workspace=True), foreign_ws)
        self.assertIn("another repository", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
