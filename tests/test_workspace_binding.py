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


if __name__ == "__main__":
    unittest.main()
