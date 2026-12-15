"""Local log migration and immutable per-round output with no live service dependency."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from super_agent.bootstrap.storage import prepare_storage
from super_agent.domain.errors import UserError
from super_agent.infrastructure.process_lock import StateLock
from super_agent.runtime.output_store import OutputStore


class StorageLayoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        cwd = patch.object(Path, "cwd", return_value=self.root)
        cwd.start()
        self.addCleanup(cwd.stop)

    def test_startup_preserves_legacy_and_never_overwrites_new_state(self):
        old, state = self.root / "data", self.root / "log"
        (old / "snapshots").mkdir(parents=True)
        (old / "snapshots/snap-demo.json").write_text(json.dumps({"test": 1}))
        (old / "executor-mode").write_text("opensandbox")
        db = sqlite3.connect(old / "feishu-inbox.sqlite")
        db.execute("CREATE TABLE seen (id INTEGER)")
        db.execute("INSERT INTO seen VALUES(42)")
        db.commit()
        db.close()
        lock = StateLock(old)
        try:
            with self.assertRaises(UserError):
                prepare_storage(state)
            self.assertFalse((state / ".legacy-imported").exists())
        finally:
            lock.close()
        self.assertEqual(prepare_storage(state), self.root / "out")
        db = sqlite3.connect(state / "feishu-inbox.sqlite")
        try:
            self.assertEqual(db.execute("SELECT id FROM seen").fetchone()[0], 42)
        finally:
            db.close()
        self.assertTrue((state / "snapshots/snap-demo.json").exists())
        self.assertEqual((state / "executor-mode").read_text(), "opensandbox")
        (state / "executor-mode").write_text("simulation")
        prepare_storage(state)
        self.assertEqual((state / "executor-mode").read_text(), "simulation")
        self.assertEqual((old / "executor-mode").read_text(), "opensandbox")
        custom = self.root / "custom"
        self.assertEqual(prepare_storage(custom), custom / "out")
        self.assertFalse((custom / "executor-mode").exists())

    def test_versions_are_independent_and_repeated_export_preserves_edits(self):
        store = OutputStore(self.root / "out")
        args = ("../example:project", "a"*32, 1, "b"*32, "c"*64, {"src/demo.py": b"original"})
        first = store.publish(*args)
        self.assertEqual(first.parent.parent, self.root / "out")
        file = first / "project/src/demo.py"
        self.assertEqual(file.read_bytes(), b"original")
        file.write_bytes(b"user edit")
        self.assertEqual(first, store.publish(*args))
        second = store.publish(*args[:2], 2, "d"*32, "e"*64, {"src/demo.py": b"new"})
        self.assertEqual(first.parent, second.parent)
        self.assertNotEqual(first, second)
        self.assertEqual(file.read_bytes(), b"user edit")
        with zipfile.ZipFile(first / "delivery.zip") as archive:
            self.assertEqual(archive.read("src/demo.py"), b"original")
        for bad in ("../escape.py", "CON.py", "C:/secret.py"):
            with self.assertRaises(UserError):
                store.publish(*args[:2], 3, "f"*32, "0"*64, {bad: b"bad"})
        self.assertEqual(len(list(first.parent.iterdir())), 2)
