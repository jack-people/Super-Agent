import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.backup.backup_sqlite import backup_sqlite


class SQLiteBackupTests(unittest.TestCase):
    def test_online_backup_contains_committed_wal_data_and_passes_integrity_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path = root / "source.sqlite"
            backup_path = root / "backups" / "snapshot.sqlite"

            source = sqlite3.connect(source_path)
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
            source.execute("INSERT INTO sample(value) VALUES ('committed-in-wal')")
            source.commit()

            manifest = backup_sqlite(source_path, backup_path)
            source.close()

            self.assertEqual(manifest["quick_check"], "ok")
            self.assertEqual(manifest["table_count"], 1)
            self.assertTrue(backup_path.with_suffix(".sqlite.manifest.json").is_file())
            backup = sqlite3.connect(backup_path)
            try:
                self.assertEqual(backup.execute("SELECT value FROM sample").fetchone()[0], "committed-in-wal")
                self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
            finally:
                backup.close()

    def test_backup_refuses_to_overwrite_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            destination = root / "backup.sqlite"
            db = sqlite3.connect(source)
            try:
                db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
            finally:
                db.close()
            destination.write_bytes(b"keep-me")
            with self.assertRaises(FileExistsError):
                backup_sqlite(source, destination)
            self.assertEqual(destination.read_bytes(), b"keep-me")

    def test_backup_refuses_corrupt_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "corrupt.sqlite"
            source.write_bytes(b"not a sqlite database")
            with self.assertRaises(sqlite3.DatabaseError):
                backup_sqlite(source, root / "backup.sqlite")


if __name__ == "__main__":
    unittest.main()
