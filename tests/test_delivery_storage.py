"""Project-local quota, immutable archive, recovery and retirement boundaries."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.infrastructure import execution_lease
from super_agent.runtime import delivery_storage as storage
from super_agent.runtime.shared_storage import initialize_storage
from super_agent.runtime.worker_resources import WorkerMetrics
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore
from super_agent.runtime.worktree_lifecycle import WorktreeMaintenance, git
from tests import test_worktree_lifecycle as fixtures


class Contents(unittest.TestCase):
    project = "a" * 32
    other = "b" * 32
    base = "c" * 40

    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.policies = {p: dict(quota_bytes=100000) for p in (self.project, self.other)}
        self.store = WorkspaceSnapshotStore(self.root, policies=self.policies)
        self.folder = storage.vault(self.root, self.project)

    def save(self, ticket="1", raw=b"content", project=None):
        from types import SimpleNamespace
        return self.store.capture_bundle({"a.txt": raw, "b.txt": raw}, ["old"], self.base,
            ticket=ticket, attempt=1, assignment="job", binding=SimpleNamespace(
                project_id=project or self.project, binding_version=1, base_commit=self.base))

    def test_bound_manifest_replay_project_isolation_and_full_restore(self):
        first = self.save()
        self.assertEqual(first, self.save())
        second = self.save("2")
        other = self.save(project=self.other)
        self.assertEqual(len(storage.inventory(self.folder)), 3)
        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertNotEqual(first["snapshot_id"], other["snapshot_id"])
        source = Path(first["uri"])
        self.assertNotIn("files", json.loads(source.read_bytes()))
        dst = self.root / "dest"
        dst.mkdir()
        (dst / "old").write_bytes(b"deleted")
        self.store.restore(first["snapshot_id"], dst, expected_ticket_id="1", expected_binding_version=1,
                           expected_request_id="1:job", expected_head=self.base, expected_digest=first["sha256"])
        self.assertFalse((dst / "old").exists())
        (dst / "b.txt").write_bytes(b"changed")
        for wrong in (dict(expected_project_id=self.other), dict(expected_binding_version=2),
                      dict(expected_request_id="2:job"), dict(expected_ticket_id="2"),
                      dict(expected_digest=second["sha256"])):
            with self.assertRaises(UserError):
                self.store.restore(first["snapshot_id"], dst, **wrong)
        blob = self.folder / hashlib.sha256(b"content").hexdigest()
        blob.write_bytes(b"corrupt")
        for item in (first, second):
            with self.assertRaises(UserError):
                self.store.restore(item["snapshot_id"], dst)
        with self.assertRaises(UserError):
            self.save("3")
        self.store.manifest(other["snapshot_id"])
        self.assertEqual((dst / "b.txt").read_bytes(), b"changed")

    def test_simultaneous_writers_cannot_exceed_one_version(self):
        self.policies[self.project]["quota_bytes"] = 12000
        def race(i):
            try:
                return self.save(str(i), bytes([i]) * 10000)
            except storage.StorageLimit as exc:
                self.assertIn("quota", str(exc))
        with ThreadPoolExecutor(max_workers=5) as pool:
            saved = [s for s in pool.map(race, range(5)) if s]
        self.assertEqual(len(saved), 1)
        self.assertLessEqual(sum(storage.inventory(self.folder).values()), 12000)
        self.assertEqual(len(storage.inventory(self.folder)), 2)
        self.store.manifest(saved[0]["snapshot_id"])

    def test_seed_pack_is_reused_by_modified_version_and_verified_on_every_read(self):
        from types import SimpleNamespace
        binding = SimpleNamespace(project_id=self.project, binding_version=1, base_commit=self.base)
        contents = {f"{i}.txt": str(i).encode() for i in range(64)}
        def save(ticket):
            return self.store.capture_bundle(contents, [], self.base, ticket=ticket,
                                             attempt=1, assignment="job", binding=binding)["snapshot_id"]
        a = save("1")
        contents["0.txt"] = b"new"
        b = save("2")
        self.assertEqual(len(storage.packed(self.folder)), 64)
        self.assertEqual(len(storage.inventory(self.folder)), 4)  # seed, one new object, two versions
        self.assertNotEqual(self.store.manifest(a)["files"]["0.txt"], self.store.manifest(b)["files"]["0.txt"])
        (self.folder / storage.PACK).write_bytes(b"damaged")
        for version in (a, b):
            with self.assertRaises(UserError):
                self.store.manifest(version)

    def test_out_of_space_and_interrupted_manifest_do_not_publish(self):
        with patch.object(storage, "available", return_value=1), self.assertRaises(storage.StorageLimit):
            self.save()
        self.assertEqual(storage.inventory(self.folder), {})
        with patch.object(storage, "publish_once", side_effect=OSError), self.assertRaises(OSError):
            self.save()
        self.assertEqual(list(storage.inventory(self.folder).values()), [7])
        ref = self.save()
        self.assertEqual(len(storage.inventory(self.folder)), 2)
        self.store.manifest(ref["snapshot_id"])

    def test_shared_storage_read_from_another_node_and_damaged_index(self):
        state = self.root / "state"
        state.mkdir()
        sid = initialize_storage(state, self.root, self.base)
        self.store = WorkspaceSnapshotStore(self.root, storage_id=sid, policies=self.policies)
        version = self.save()["snapshot_id"]
        reader = WorkspaceSnapshotStore(self.root, storage_id=sid)
        self.assertEqual(reader.manifest(version)["scope"], "full")
        path = storage.manifest_path(self.root, version)
        data = json.loads(path.read_bytes())
        data["file_sha256"]["a.txt"] = "../outside"
        path.write_text(json.dumps(data, separators=(",", ":"), sort_keys=True))
        with self.assertRaises(UserError):
            reader.manifest(version)

    def test_linked_objects_refused(self):
        self.save()
        src = self.folder / hashlib.sha256(b"content").hexdigest()
        os.link(src, self.root / "copy")
        with self.assertRaises(UserError):
            self.save("2")

    def test_policy_validation(self):
        for item in ({}, {"quota_bytes": True}, {"quota_bytes": 0}, {"quota_bytes": 1, "keep_latest": -1},
                     {"quota_bytes": 8, "retain_seconds": False}, {"quota_bytes": 8, "typo": 0}):
            with self.assertRaises(UserError):
                Config(delivery_storage={self.project: item})
        with self.assertRaises(UserError):
            Config(delivery_storage={"../": {"quota_bytes": 1}})
        with self.assertRaises(UserError):
            Config(delivery_storage=self.policies, runtime_role="worker")

    def test_pressure_recovery_and_usage(self):
        state = self.root / "state"
        ref = self.save()
        used = sum(storage.inventory(self.folder).values())
        self.policies[self.project]["quota_bytes"] = used
        cfg = Config(artifact_store_dir=str(self.root), delivery_storage=self.policies)
        app = Application(state, cfg)
        self.addCleanup(app.close)
        def alerts():
            app.monitor.refresh()
            return {item["code"] for item in app.monitor.alerts()["active"]}
        self.assertIn("delivery_quota_high", alerts())
        self.assertEqual(app.monitor.sample["delivery_storage"][self.project]["remaining_bytes"], 0)
        with patch.object(storage, "available", return_value=160*2**20):
            self.assertIn("storage_warning", alerts())
        with patch.object(storage, "available", return_value=0):
            self.assertIn("storage_low", alerts())
            self.assertFalse(app.traffic.writable)
        self.assertNotIn("storage_low", alerts())
        self.assertTrue(any(a["state"] == "resolved" and a["code"] == "storage_low"
                            for a in app.monitor.alerts()["history"]))
        self.store.manifest(ref["snapshot_id"])


class Retirement(unittest.TestCase):
    project = fixtures.TreeTests.project
    submit = fixtures.TreeTests.submit
    row = fixtures.TreeTests.row

    def setUp(self):
        fixtures.TreeTests.setUp(self)
        self.app.close()
        self.policy = dict(quota_bytes=2**20, retain_seconds=0, keep_latest=0)
        self.cfg = replace(self.cfg, delivery_storage={self.a["id"]: self.policy}, workspace_root=str(self.repo),
                           executor_mode="local_process", executor_command=("git",))
        self.app = Application(self.root / "state", self.cfg)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.gc = WorktreeMaintenance(self.store, self.cfg, self.directory, WorkerMetrics())

    def allocate(self, value=b"delivered"):
        self.task = self.submit(self.a)
        worker = self.app.workers.identity(1)
        owner = execution_lease.Execution(self.store, worker, 60, self.app.workers._pulse)
        owner.worktrees = self.gc
        with owner.lifetime():
            task = self.app.engine.claim(worker)
            self.claimed = dict(task)
            self.assignment = code = task["assignment_id"]
            directory = self.directory / code[:2] / code
            with self.store.tx() as db:
                db.execute("UPDATE tasks SET workspace=? WHERE id=?", (str(directory), self.task))
            runner = self.app.workers.executor
            self.tree, branch = runner._prepare_worktree(task, directory)
            (self.tree / "change.txt").write_bytes(value)
            (self.tree / ".hidden").write_bytes(b"not for export")
            result = runner._finalize_report(task, directory, self.tree, branch, 0, "", "",
                                             runner._collect_git_changes(self.tree))
            self.app.workers._verify_workspace(task, directory, result)
            self.meta = json.loads(result["result"])
            self.app.engine.finish(self.task, result["status"], result["result"], result["error"],
                                   str(directory), assignment_id=code)
        return result

    def restore(self):
        return Path(self.app.delivery.handle(self.task, dict(action="restore", digest=self.meta["snapshot_sha256"]))["path"])

    def test_retained_then_reclaimed_recover_and_revoke(self):
        self.allocate()
        self.assertEqual(self.row()["state"], "retained")
        self.assertNotIn("worktree", self.meta)
        self.policy["retain_seconds"] = 500
        self.assertEqual(self.gc.sweep(), 0)
        self.policy.update(retain_seconds=0, keep_latest=1)
        self.assertEqual(self.gc.sweep(), 0)
        original = self.task, self.meta, self.tree, self.assignment
        self.allocate(b"new version")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "retained")
        self.task, self.meta, self.tree, self.assignment = original
        self.assertEqual(self.row()["state"], "reclaimed", self.row()["reason"])
        self.assertFalse(self.tree.exists())
        first = self.restore()
        self.assertFalse((first / "project/.hidden").exists())
        (first / "project/change.txt").write_bytes(b"user")
        second = self.restore()
        self.assertNotEqual(first, second)
        self.assertEqual((second / "project/change.txt").read_bytes(), b"delivered")
        self.assertEqual((first / "project/change.txt").read_bytes(), b"user")
        with self.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=?", (self.a["id"],))
        with self.assertRaises(UserError):
            self.restore()

    def test_busy_project_defers_archived_removal_only_within_deadline_and_disk_margin(self):
        self.allocate()
        self.submit(self.a)
        with patch("super_agent.runtime.worktree_lifecycle.available", return_value=2**40):
            self.gc.sweep()
            self.assertEqual(self.row()["state"], "retained")
            with self.store.tx() as db:
                db.execute("UPDATE assignments SET ended_at=? WHERE id=?",
                           ("2000-01-01T00:00:00.000+00:00", self.assignment))
            self.gc.sweep()
            self.assertEqual(self.row()["state"], "reclaimed")

    def test_burst_gap_defers_only_recently_active_project_with_disk_margin(self):
        from datetime import datetime, timedelta, timezone
        self.allocate()
        self.gc.config = replace(self.cfg, worker_worktree_grace_seconds=5)
        earlier = (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat(timespec="milliseconds")
        with self.store.tx() as db:
            db.execute("UPDATE assignments SET ended_at=? WHERE id=?", (earlier, self.assignment))
            db.execute("UPDATE tasks SET updated_at=? WHERE id=?", (earlier, self.task))
        with patch("super_agent.runtime.worktree_lifecycle.available", return_value=2**40):
            self.assertEqual(self.gc.sweep(), 0)
            self.assertEqual(self.row()["state"], "retained")
            # Once the project has been quiet, there is no extra fixed 90s delay.
            with self.store.tx() as db:
                db.execute("UPDATE tasks SET updated_at=? WHERE id=?",
                           ("2000-01-01T00:00:00.000+00:00", self.task))
            self.gc.sweep()
            self.assertEqual(self.row()["state"], "reclaimed")

    def test_disk_pressure_does_not_defer_eligible_tree_for_busy_project(self):
        self.allocate()
        self.submit(self.a)
        with patch("super_agent.runtime.worktree_lifecycle.available", return_value=1):
            self.gc.sweep()
        self.assertEqual(self.row()["state"], "reclaimed")

    def test_changed_staged_and_extra_files_never_removed(self):
        for kind in ("changed", "staged", "extra", "locked"):
            with self.subTest(kind=kind):
                self.allocate()
                if kind == "changed":
                    (self.tree / "change.txt").write_bytes(b"user")
                elif kind == "staged":
                    git(self.tree, "add", "change.txt")
                elif kind == "extra":
                    (self.tree / "new").mkdir()
                else:
                    git(self.repo, "worktree", "lock", str(self.tree))
                self.gc.sweep()
                self.assertEqual(self.row()["state"], "protected")
                self.assertTrue(self.tree.exists())

    def test_legacy_full_version_can_restore_but_is_never_automatically_retired(self):
        self.cfg.delivery_storage.clear()
        self.allocate()
        self.assertNotIn("delivery_archive", self.meta)
        self.gc.sweep()
        self.assertTrue(self.tree.exists())
        self.assertEqual((self.restore() / "project/change.txt").read_bytes(), b"delivered")

    def test_fastapi_requires_credentials_digest_and_server_chosen_destination(self):
        from super_agent.server import make_server
        from tests.test_fastapi import WebTests
        import secrets
        self.allocate()
        self.gc.sweep()
        token = secrets.token_hex(16)
        server = make_server(self.app, 0, token, secrets.token_hex(16), backend="fastapi")
        self.addCleanup(server.server_close)
        server.start()
        url = f"/api/tasks/{self.task}/delivery"
        body = {"action": "restore", "digest": self.meta["snapshot_sha256"]}
        auth = {"X-Super-Agent-Token": token}
        self.assertEqual(WebTests.request(self, server, url, body)[0], 401)
        for denied in (dict(body, digest="0"*64), dict(body, path="other")):
            self.assertEqual(WebTests.request(self, server, url, denied, auth)[0], 400)
        status, data, _ = WebTests.request(self, server, url, body, auth)
        self.assertEqual(status, 200, data)
        self.assertTrue(Path(data["path"]).is_relative_to(self.app.outputs.root))
        self.assertGreater(data["excluded_files"], 0)
        self.assertNotIn(".hidden", str(data))

    def test_archived_changes_resume_in_new_checkout_after_retirement(self):
        self.allocate()
        self.gc.sweep()
        self.assertFalse(self.tree.exists())
        task = dict(self.claimed, previous_snapshot_id=self.meta["snapshot_id"], resume_required=True,
                    previous_snapshot_digest=self.meta["snapshot_sha256"], resume_source=self.task,
                    id="e" * 32, attempt=1, assignment_id="next")
        recovered, _ = self.app.workers.executor._prepare_worktree(task, self.root / "resume")
        self.assertEqual((recovered / "change.txt").read_bytes(), b"delivered")
        self.assertEqual((recovered / ".hidden").read_bytes(), b"not for export")

    def test_missing_archive_preserves_checkout(self):
        self.allocate()
        Path(self.meta["snapshot_uri"]).unlink()
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.exists())
        with self.assertRaises(UserError):
            self.restore()

    def test_lost_restore_ack_reopens_same_directory(self):
        self.allocate()
        published = self.app.outputs.publish
        copies = []
        def conflict(*args, **kwargs):
            copies.append(published(*args, **kwargs))
            if len(copies) == 1:
                import errno
                raise OSError(errno.EBUSY, "transient")
            return copies[-1]
        with patch.object(self.app.outputs, "publish", side_effect=conflict):
            restored = self.restore()
        self.assertEqual(copies, [restored, restored])
        self.assertEqual(self.app.traffic.events["restore_retries"], 1)

    def test_export_quota_includes_user_edits_but_does_not_block_download(self):
        self.policy["export_quota_bytes"] = 4096
        self.allocate()
        copy = self.restore()
        (copy / "project/change.txt").write_bytes(b"z" * 4096)
        with self.assertRaisesRegex(storage.StorageLimit, "export_quota"):
            self.restore()
        with self.assertRaisesRegex(storage.StorageLimit, "export_quota"):
            self.app.delivery.handle(self.task, dict(action="export", digest=self.meta["snapshot_sha256"]))
        data = self.app.delivery.handle(self.task, dict(action="zip", digest=self.meta["snapshot_sha256"]))
        self.assertEqual(hashlib.sha256(data).hexdigest(), self.meta["delivery_archive"]["sha256"])
        self.assertEqual((copy / "project/change.txt").read_bytes(), b"z" * 4096)
        self.app.monitor.refresh()
        self.assertIn("delivery_export_quota_high", {a["code"] for a in self.app.monitor.alerts()["active"]})

    def test_rename_conflict_reuses_verified_stage_and_rechecks_grant(self):
        self.allocate()
        original = Path.rename
        attempts = []
        def conflict(src, dst):
            attempts.append(src)
            if len(attempts) == 1:
                import errno
                raise OSError(errno.EBUSY, "busy")
            return original(src, dst)
        with patch.object(Path, "rename", conflict):
            self.assertTrue(self.restore().exists())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        attempts.clear()
        def revoke(_):
            with self.store.tx() as db:
                db.execute("DELETE FROM project_access WHERE project_id=?", (self.a["id"],))
        with patch.object(Path, "rename", conflict), patch("super_agent.runtime.output_store.time.sleep", revoke):
            with self.assertRaises(UserError):
                self.restore()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(list(self.app.outputs.root.rglob("restore-*"))), 1)

    def test_retry_leaves_a_quiet_interval_after_readback(self):
        self.allocate()
        outputs = self.app.outputs
        verify, rename = outputs._verify, Path.rename
        events = []

        def checked(*args, **kwargs):
            verify(*args, **kwargs)
            events.append("read")

        def move(src, dst):
            import errno
            events.append("rename")
            if events[-2] != "wait":
                raise OSError(errno.EBUSY, "open handle")
            return rename(src, dst)

        with patch.object(outputs, "_verify", checked), patch.object(Path, "rename", move), patch(
                "super_agent.runtime.output_store.time.sleep", lambda _: events.append("wait")):
            self.assertTrue(self.restore().exists())
        self.assertEqual(events, ["read", "rename", "read", "wait", "rename", "read"])

    def test_recovery_checks_report_artifacts_and_disk_space(self):
        self.allocate()
        with patch.object(storage, "available", return_value=0), self.assertRaises(storage.StorageLimit):
            self.restore()
        self.assertFalse(list(self.app.outputs.root.rglob("restore-*")))
        with self.store.tx() as db:
            db.execute("UPDATE artifacts SET sha256='changed' WHERE ticket_id=? AND kind='execution-report'",
                       (self.task,))
        with self.assertRaises(UserError):
            self.restore()
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertTrue(self.tree.exists())

    def test_archived_checkout_recovery_after_interruption(self):
        self.allocate()
        row = self.row()
        record = self.gc._record
        def interrupt(item, state, reason=""):
            if state == "ref_pending":
                raise InterruptedError("lost maintenance process")
            return record(item, state, reason)
        with patch.object(self.gc, "_record", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.gc.retire(row)
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.row()["state"], "removing")
        WorktreeMaintenance(self.store, self.cfg, self.directory, WorkerMetrics()).sweep()
        self.assertEqual(self.row()["state"], "reclaimed")
        self.assertEqual((self.restore() / "project/change.txt").read_bytes(), b"delivered")

    def test_quota_blocks_incomplete_delivery_and_preserves_edits(self):
        self.policy["quota_bytes"] = 2
        result = self.allocate()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["error"], "delivery_quota_exceeded")
        self.gc.sweep()
        self.assertEqual(self.row()["state"], "protected")
        self.assertEqual((self.tree / "change.txt").read_bytes(), b"delivered")
        self.assertNotIn("snapshot_id", self.meta)

    def test_full_project_blocks_next_write_before_executor(self):
        self.allocate()
        self.policy["quota_bytes"] = 1
        ticket = self.submit(self.a)
        workers = self.app.workers
        worker = workers.identity(1)
        owner = execution_lease.Execution(self.store, worker, 60, workers._pulse)
        with owner.lifetime(), patch.object(workers.executor, "execute") as run:
            task = self.app.engine.claim(worker)
            workers.execute(task)
            run.assert_not_called()
        with self.store.tx(write=False) as db:
            row = db.execute("SELECT status,error FROM tasks WHERE id=?", (ticket,)).fetchone()
            self.assertEqual((row["status"], row["error"]), ("blocked", "delivery_quota_exceeded"))
