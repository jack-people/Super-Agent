"""Real Git revisions in self-contained, non-executable fixtures."""
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.archive_history import git, read_tree, replay
from tests.capacity_drill import result_file
from tests.p1_test_paths import git_temporary_directory


class ArchiveHistory(unittest.TestCase):
    def test_failed_teardown_cannot_leave_a_passing_result(self):
        with git_temporary_directory() as folder:
            path = Path(folder) / "run.jsonl"
            with self.assertRaises(PermissionError):
                with result_file(path) as emit:
                    emit(dict(scenario="environment"))
                    emit(dict(scenario="passed"))
                    raise PermissionError("locked test directory")
            self.assertIn("environment", path.read_text())
            self.assertNotIn("passed", path.read_text())
            with self.assertRaises(FileExistsError), result_file(path):
                self.fail("must not replace existing evidence")

    def test_revisions_rename_change_delete_and_repeat(self):
        with git_temporary_directory() as folder:
            root = Path(folder)
            source = root / "src"
            source.mkdir()
            git(source, "init", "-q")
            git(source, "config", "core.autocrlf", "false")
            first, second = source / "a.py", source / "目录" / "b.py"
            first.write_bytes(b"raise AssertionError\n")
            for n in range(4):
                if n == 1:
                    second.parent.mkdir()
                    second.write_bytes(first.read_bytes())
                if n == 2:
                    first.unlink()
                    second.write_bytes(b"123")
                git(source, "add", "-A")
                git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-m", str(n))
            first.write_bytes(b"uncommitted")
            rows = []
            replay(source, root / "archive", 4, rows.append)
            self.assertEqual([item["files"] for item in rows[:-1]], [1, 2, 1, 1])
            self.assertEqual(rows[-1]["unique_files"], 2)
            self.assertEqual(rows[-1]["materialized"], 3)
            self.assertEqual(rows[-1]["versions"], 4)
            self.assertEqual(rows[3]["cumulative_unique_bytes"], len(b"raise AssertionError\n123"))
            self.assertEqual(first.read_bytes(), b"uncommitted")
            self.assertEqual((root / "archive/restore-3/目录/b.py").read_bytes(), b"123")
            with self.assertRaises(AssertionError):
                replay(source, root / "other", 5, rows.append)

    def test_rejects_unsafe_oversized_or_truncated_git_objects(self):
        oid = b"a" * 40
        for prefix, name in ((b"120000", b"x"), (b"100644", b"../escape"), (b"100644", b".git/config")):
            with patch("tests.archive_history.git", return_value=prefix+b" blob "+oid+b" 4\t"+name+b"\0"), \
                    self.assertRaises(AssertionError):
                read_tree(None, "rev", {})
        row = b"100644 blob "+oid+b" 4\tx\0"
        for responses in ([row.replace(b" 4\t", b" 10000001\t")], [row, oid+b" blob 4\nabc"]):
            with patch("tests.archive_history.git", side_effect=responses), self.assertRaises(AssertionError):
                read_tree(None, "rev", {})
