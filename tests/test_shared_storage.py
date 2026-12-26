"""Shared volume failures, immutable publication and independent recovery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.domain.errors import UserError
from super_agent.runtime.output_store import OutputStore, archive_bytes
from super_agent.runtime.shared_storage import (
    check_volume, initialize_storage, publish_once, publish_report, read_report,
)
from super_agent.runtime.tool_artifacts import ToolArtifacts
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore


@contextmanager
def stale():
    raise RuntimeError("lost ownership")
    yield


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.head = "a" * 40
        self.identity = initialize_storage(self.root, self.artifacts, self.head)
        self.store = WorkspaceSnapshotStore(self.artifacts, storage_id=self.identity)
        self.out = OutputStore(self.root / "out", storage_id=self.identity)
        self.files = {"src/app.py": b"print(1)\n", "docs/readme.md": b""}
        self.export = ("demo", "1" * 32, 2, "2" * 32, "3" * 64, self.files)

    def save(self, assignment="A", files=None):
        return self.store.capture_bundle(
            self.files if files is None else files, {"old.txt"}, self.head,
            ticket="ticket", attempt=1, assignment=assignment, binding=None)

    def test_volume_identity_cannot_be_replaced_by_another_writable_directory(self):
        self.assertEqual(initialize_storage(self.root, self.artifacts, self.head), self.identity)
        with self.assertRaises(UserError):
            initialize_storage(self.root, self.artifacts, "b" * 40)
        original = self.artifacts.rename(self.root / "offline")
        with self.assertRaises((OSError, UserError)):
            self.save()
        self.assertFalse(self.artifacts.exists())
        self.artifacts.mkdir()
        with self.assertRaises((OSError, UserError)):
            self.save()
        self.assertFalse(list(self.artifacts.iterdir()))
        self.artifacts.rmdir()
        original.rename(self.artifacts)
        self.assertTrue(self.save())
        with self.assertRaises(UserError):
            check_volume(self.artifacts, "artifacts", "0" * 32)
        self.out.root.rename(self.root / "output-offline")
        self.out.root.mkdir()
        with self.assertRaises((OSError, UserError)):
            self.out.publish(*self.export)
        self.assertFalse(list(self.out.root.iterdir()))

    def test_concurrent_publish_and_cross_node_restore(self):
        with ThreadPoolExecutor(4) as threads:
            refs = list(threads.map(lambda _: self.save(), range(8)))
        self.assertTrue(all(item == refs[0] for item in refs))
        self.assertEqual(len(list(self.artifacts.glob("snap-*.json"))), 1)
        ref = refs[0]
        self.assertTrue(ref["uri"].startswith("snapshot:snap-v2-"))
        self.assertNotEqual(self.save("B")["snapshot_id"], ref["snapshot_id"])
        target = self.root / "node-b"
        target.mkdir()
        (target / "old.txt").write_bytes(b"old")
        store = WorkspaceSnapshotStore(self.artifacts, storage_id=self.identity)
        for kwargs in (dict(expected_ticket_id="other"), dict(expected_request_id="ticket:B"),
                       dict(expected_digest="1" * 64), dict(expected_head="b" * 40)):
            with self.assertRaises(UserError):
                store.restore(ref["snapshot_id"], target, **kwargs)
            self.assertEqual([p.name for p in target.iterdir()], ["old.txt"])
        store.restore(ref["snapshot_id"], target, expected_ticket_id="ticket",
                      expected_request_id="ticket:A", expected_digest=ref["sha256"], expected_head=self.head)
        self.assertFalse((target / "old.txt").exists())
        for name, content in self.files.items():
            self.assertEqual((target / name).read_bytes(), content)

    def test_interruption_and_late_writer_never_publish(self):
        with patch("super_agent.runtime.shared_storage.os.fsync", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.save()
        with patch("super_agent.infrastructure.execution_lease.publication", stale):
            with self.assertRaisesRegex(RuntimeError, "ownership"):
                self.save()
        self.assertFalse(list(self.artifacts.glob("snap-*.json")))
        self.assertFalse(list(self.artifacts.glob(".upload-*")))
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            self.out.publish(*self.export, guard=stale)
        self.assertFalse(list(self.out.root.glob("*/v*")))
        target = self.artifacts / "immutable"
        publish_once(target, b"winner")
        with self.assertRaises(UserError):
            publish_once(target, b"loser")
        self.assertEqual(target.read_bytes(), b"winner")

    def test_damaged_manifest_blocks_reads_restore_and_republish(self):
        item = self.save()
        path = self.artifacts / (item["snapshot_id"] + ".json")
        reader = ToolArtifacts(self.artifacts, None, storage_id=self.identity)
        args = ("ticket", item["snapshot_id"], item["sha256"])
        original = path.read_bytes()
        for attr, value in (("request_id", "ticket:B"), ("attempt", 3), ("scope", "delta"),
                            ("complete", False), ("head_sha", "c" * 40), ("file_sha256", {}), ("files", {})):
            changed = json.loads(original)
            changed[attr] = value
            path.write_bytes(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
            with self.assertRaises(ValueError):
                reader.load(*args)
        path.write_bytes(original[:20])
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(path.read_bytes(), original[:20])
        with self.assertRaises(ValueError):
            self.store.restore(item["snapshot_id"], self.root)
        self.assertFalse((self.root / "src").exists())
        path.write_bytes(original)
        self.assertEqual(reader.load(*args), self.files)

    def test_path_aliases_and_unsafe_names_block_publication(self):
        for name in ("../out", ".GIT/config", "a.py:extra", "a//b", "aux.txt", "x.", "a\\b", "docs"):
            with self.subTest(name=name), self.assertRaises(UserError):
                self.save(files={**self.files, name: b"bad"})
        with self.assertRaises(UserError):
            self.save(files={**self.files, "SRC/App.py": b"alias"})

    def test_shared_report_binds_uri_hash_and_ticket(self):
        content = b'{"task_id":"ticket"}'
        digest = hashlib.sha256(content).hexdigest()
        uri = publish_report(self.artifacts, self.identity, content, digest)
        args = self.artifacts, self.identity, uri, digest
        self.assertEqual(read_report(*args, "ticket")["task_id"], "ticket")
        with self.assertRaises(UserError):
            read_report(*args, "other")
        (self.artifacts / f"report-{digest}.json").write_bytes(b"{}")
        with self.assertRaises(UserError):
            read_report(*args, "ticket")
        with self.assertRaises(UserError):
            publish_report(self.artifacts, self.identity, content, digest)

    def test_local_edits_survive_but_local_archives_must_still_match(self):
        local = OutputStore(self.root / "single-node")
        version = local.publish(*self.export)
        path = version / "project/src/app.py"
        path.write_bytes(b"local edits")
        self.assertEqual(local.publish(*self.export), version)
        self.assertEqual(path.read_bytes(), b"local edits")
        (version / "delivery.zip").write_bytes(b"truncated")
        with self.assertRaises(UserError):
            local.publish(*self.export)
        self.assertEqual(path.read_bytes(), b"local edits")

    def test_retry_checks_every_file_archive_manifest_and_authority(self):
        version = self.out.publish(*self.export)
        self.assertEqual(archive_bytes(self.files), (version / "delivery.zip").read_bytes())
        for name in ("project/src/app.py", "delivery.zip", "manifest.json"):
            path = version / name
            content = path.read_bytes()
            path.write_bytes(b"?" * len(content))
            with self.assertRaises(UserError):
                self.out.publish(*self.export)
            self.assertEqual(path.read_bytes(), b"?" * len(content))
            path.write_bytes(content)
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            self.out.publish(*self.export, guard=stale)
        (version / "project/extra").touch()
        with self.assertRaises(UserError):
            self.out.publish(*self.export)
        (version / "project/extra").unlink()
        (version / "project/src/app.py").unlink()
        with self.assertRaises(UserError):
            self.out.publish(*self.export)
