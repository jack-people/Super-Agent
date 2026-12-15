"""Batch 02/04: filesystem tools — pagination, empty/long/non-text files, path guards."""
from __future__ import annotations

import hashlib
import os
import unittest

from super_agent.tools import create_tool_registry
from super_agent.tools.result import FILE_NOT_FOUND, INVALID_ARGUMENTS, NOT_TEXT_FILE, PATH_NOT_ALLOWED
from tests.tool_test_support import context_for, setup_sandbox

READ_ONLY = ("workspace.read",)
WRITABLE = ("workspace.read", "workspace.write")


class FilesystemToolTests(unittest.TestCase):
    def _ctx(self, client, sid, baseline=None, permissions=READ_ONLY):
        return context_for(client, sid, permissions=permissions, baseline=baseline or {})

    def test_list_files_filters_dirs_and_reports_truncation(self):
        client, sid, baseline = setup_sandbox({
            "app.py": "x = 1\n",
            "src/a.py": "a = 1\n",
            "src/sub/b.py": "b = 2\n",
            "node_modules/pkg/index.js": "module.exports = 1\n",
            "__pycache__/app.pyc": b"\x00\x01",
            ".git/config": "[core]\n",
        })
        self.addCleanup(client.close)
        registry = create_tool_registry()
        ctx = self._ctx(client, sid, baseline)
        res = registry.execute("list_files", {}, ctx)
        self.assertTrue(res.ok)
        paths = [item["path"] for item in res.data["files"]]
        self.assertEqual(paths, ["app.py", "src/a.py", "src/sub/b.py"])
        self.assertFalse(res.data["truncated"])
        self.assertEqual(res.data["limit"], 300)
        scoped = registry.execute("list_files", {"path": "src"}, ctx)
        self.assertEqual([item["path"] for item in scoped.data["files"]], ["src/a.py", "src/sub/b.py"])

        escape = registry.execute("list_files", {"path": "../"}, ctx)
        self.assertEqual(escape.code, PATH_NOT_ALLOWED)
        git = registry.execute("list_files", {"path": ".git"}, ctx)
        self.assertEqual(git.code, PATH_NOT_ALLOWED)
        missing = registry.execute("list_files", {"path": "nope"}, ctx)
        self.assertEqual(missing.code, FILE_NOT_FOUND)

    def test_list_files_truncates_at_300(self):
        client, sid, baseline = setup_sandbox({f"f{i:03d}.txt": "x" for i in range(305)})
        self.addCleanup(client.close)
        res = create_tool_registry().execute("list_files", {}, self._ctx(client, sid, baseline))
        self.assertTrue(res.ok)
        self.assertEqual(len(res.data["files"]), 300)
        self.assertTrue(res.data["truncated"])
        self.assertEqual(res.data["count"], 300)
        self.assertTrue(res.truncated)

    def test_list_files_skips_symlinks_when_supported(self):
        client, sid, baseline = setup_sandbox({"real.txt": "ok\n"})
        self.addCleanup(client.close)
        root = client.root_of(sid)
        outside = client.base / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        try:
            os.symlink(outside, root / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not permitted on this platform")
        res = create_tool_registry().execute("list_files", {}, self._ctx(client, sid, baseline))
        paths = [item["path"] for item in res.data["files"]]
        self.assertEqual(paths, ["real.txt"])

    def test_read_file_pagination_line_numbers_and_whole_file_sha(self):
        text = "".join(f"line{i}\n" for i in range(1, 11))
        client, sid, baseline = setup_sandbox({"notes.txt": text})
        self.addCleanup(client.close)
        registry = create_tool_registry()
        ctx = self._ctx(client, sid, baseline)
        expected_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()

        first = registry.execute("read_file", {"path": "notes.txt", "offset": 0, "limit": 3}, ctx)
        self.assertTrue(first.ok)
        self.assertEqual(first.data["total_lines"], 10)
        self.assertEqual(first.data["start_line"], 1)
        self.assertEqual(first.data["end_line"], 3)
        self.assertEqual(first.data["sha256"], expected_sha)
        self.assertEqual(first.data["content"], "1: line1\n2: line2\n3: line3")
        self.assertTrue(first.data["has_more"])
        self.assertEqual(first.data["next_offset"], 3)

        second = registry.execute("read_file", {"path": "notes.txt", "offset": first.data["next_offset"], "limit": 3}, ctx)
        self.assertEqual(second.data["start_line"], 4)
        self.assertEqual(second.data["end_line"], 6)
        self.assertEqual(second.data["sha256"], expected_sha)
        self.assertTrue(second.data["has_more"])

        last = registry.execute("read_file", {"path": "notes.txt", "offset": 9, "limit": 3}, ctx)
        self.assertEqual(last.data["start_line"], 10)
        self.assertEqual(last.data["end_line"], 10)
        self.assertFalse(last.data["has_more"])
        self.assertIsNone(last.data["next_offset"])
        self.assertFalse(last.truncated)

        beyond = registry.execute("read_file", {"path": "notes.txt", "offset": 50, "limit": 3}, ctx)
        self.assertTrue(beyond.ok)
        self.assertEqual(beyond.data["content"], "")
        self.assertEqual(beyond.data["total_lines"], 10)
        self.assertFalse(beyond.data["has_more"])
        self.assertIn("beyond end of file", beyond.data.get("message", ""))

    def test_read_file_empty_long_line_and_budget(self):
        client, sid, baseline = setup_sandbox({
            "empty.txt": "",
            "long.txt": "a" * 3000 + "\nshort\n",
            "wide.txt": "".join("b" * 500 + "\n" for _ in range(400)),
        })
        self.addCleanup(client.close)
        registry = create_tool_registry()
        ctx = self._ctx(client, sid, baseline)

        empty = registry.execute("read_file", {"path": "empty.txt"}, ctx)
        self.assertTrue(empty.ok)
        self.assertEqual(empty.data["total_lines"], 0)
        self.assertEqual(empty.data["start_line"], 0)
        self.assertEqual(empty.data["end_line"], 0)
        self.assertEqual(empty.data["content"], "")
        self.assertFalse(empty.data["has_more"])
        self.assertEqual(empty.data["sha256"], hashlib.sha256(b"").hexdigest())

        long_line = registry.execute("read_file", {"path": "long.txt"}, ctx)
        self.assertTrue(long_line.ok)
        self.assertEqual(long_line.data["total_lines"], 2)
        self.assertIn("[line truncated]", long_line.data["content"])
        self.assertNotIn("a" * 2500, long_line.data["content"])
        self.assertIn("2: short", long_line.data["content"])

        wide = registry.execute("read_file", {"path": "wide.txt", "limit": 400}, ctx)
        self.assertTrue(wide.ok)
        self.assertTrue(wide.data["has_more"])
        self.assertLess(wide.data["end_line"], 400)
        self.assertEqual(wide.data["start_line"], 1)
        self.assertLessEqual(len(wide.data["content"]), 5_600)
        self.assertEqual(wide.data["next_offset"], wide.data["end_line"])

    def test_read_file_rejects_binary_non_utf8_and_bad_paths(self):
        client, sid, baseline = setup_sandbox({
            "bin.dat": b"abc\x00def",
            "latin1.txt": b"caf\xe9\n",
            "ok.txt": "ok\n",
        })
        self.addCleanup(client.close)
        registry = create_tool_registry()
        ctx = self._ctx(client, sid, baseline)
        binary = registry.execute("read_file", {"path": "bin.dat"}, ctx)
        self.assertEqual(binary.code, NOT_TEXT_FILE)
        non_utf8 = registry.execute("read_file", {"path": "latin1.txt"}, ctx)
        self.assertEqual(non_utf8.code, NOT_TEXT_FILE)
        self.assertEqual(registry.execute("read_file", {"path": "../x"}, ctx).code, PATH_NOT_ALLOWED)
        self.assertEqual(registry.execute("read_file", {"path": ".git/config"}, ctx).code, PATH_NOT_ALLOWED)
        self.assertEqual(registry.execute("read_file", {"path": "missing.txt"}, ctx).code, FILE_NOT_FOUND)
        self.assertEqual(registry.execute("read_file", {"path": "ok.txt", "limit": 0}, ctx).code, INVALID_ARGUMENTS)
        self.assertEqual(registry.execute("read_file", {"path": "ok.txt", "offset": -2}, ctx).code, INVALID_ARGUMENTS)

    def test_read_file_rejects_symlink_when_supported(self):
        client, sid, baseline = setup_sandbox({"real.txt": "ok\n"})
        self.addCleanup(client.close)
        root = client.root_of(sid)
        outside = client.base / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        try:
            os.symlink(outside, root / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not permitted on this platform")
        res = create_tool_registry().execute("read_file", {"path": "link.txt"}, self._ctx(client, sid, baseline))
        self.assertEqual(res.code, PATH_NOT_ALLOWED)

    def test_write_file_creates_overwrites_and_enforces_limits(self):
        client, sid, baseline = setup_sandbox({})
        self.addCleanup(client.close)
        registry = create_tool_registry()
        ctx = self._ctx(client, sid, baseline, WRITABLE)
        created = registry.execute("write_file", {"path": "pkg/new.txt", "content": "hello\n"}, ctx)
        self.assertTrue(created.ok)
        self.assertEqual(created.data["written"], "pkg/new.txt")
        self.assertEqual(created.data["bytes"], 6)
        self.assertEqual((client.root_of(sid) / "pkg" / "new.txt").read_text(encoding="utf-8"), "hello\n")
        overwritten = registry.execute("write_file", {"path": "pkg/new.txt", "content": "bye"}, ctx)
        self.assertTrue(overwritten.ok)
        self.assertEqual((client.root_of(sid) / "pkg" / "new.txt").read_text(encoding="utf-8"), "bye")

        too_large = registry.execute("write_file", {"path": "big.txt", "content": "x" * 400_001}, ctx)
        self.assertEqual(too_large.code, INVALID_ARGUMENTS)
        self.assertFalse((client.root_of(sid) / "big.txt").exists())
        self.assertEqual(registry.execute("write_file", {"path": "../escape.txt", "content": "x"}, ctx).code, PATH_NOT_ALLOWED)
        self.assertEqual(registry.execute("write_file", {"path": ".git/config", "content": "x"}, ctx).code, PATH_NOT_ALLOWED)
        self.assertEqual(registry.execute("write_file", {"path": "a.txt", "content": 123}, ctx).code, INVALID_ARGUMENTS)
        self.assertEqual(registry.execute("write_file", {"path": "a.txt"}, ctx).code, INVALID_ARGUMENTS)
        readonly = self._ctx(client, sid, baseline, READ_ONLY)
        self.assertEqual(registry.execute("write_file", {"path": "a.txt", "content": "x"}, readonly).code, "PERMISSION_DENIED")

    def test_write_file_rejects_symlink_target_when_supported(self):
        client, sid, baseline = setup_sandbox({"real.txt": "ok\n"})
        self.addCleanup(client.close)
        root = client.root_of(sid)
        outside = client.base / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        try:
            os.symlink(outside, root / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not permitted on this platform")
        ctx = self._ctx(client, sid, baseline, WRITABLE)
        res = create_tool_registry().execute("write_file", {"path": "link.txt", "content": "pwned"}, ctx)
        self.assertEqual(res.code, PATH_NOT_ALLOWED)
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret\n")


if __name__ == "__main__":
    unittest.main()
