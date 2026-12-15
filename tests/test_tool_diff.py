"""Batch 05: get_diff — no Git required, summary/unified diff, binary, pagination, incomplete listing."""
from __future__ import annotations

import unittest

from super_agent.tools import create_tool_registry, serialize_for_model
from super_agent.tools.result import FILE_NOT_FOUND, INVALID_ARGUMENTS, PATH_NOT_ALLOWED
from tests.tool_test_support import context_for, setup_sandbox


class GetDiffToolTests(unittest.TestCase):
    def _diff(self, ctx, **args):
        return create_tool_registry().execute("get_diff", args, ctx)

    def test_summary_reports_added_modified_deleted_without_git(self):
        baseline = {
            "a.txt": b"line1\nline2\nline3\n",
            "b.txt": b"old\n",
            "gone.txt": b"bye\n",
        }
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        root = client.root_of(sid)
        self.assertFalse((root / ".git").exists())
        (root / "a.txt").write_bytes(b"line1\nline2 changed\nline3\n")
        (root / "c.txt").write_bytes(b"new1\nnew2\n")
        (root / "gone.txt").unlink()
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        res = self._diff(ctx)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.data["complete"])
        self.assertIsNone(res.data["next_cursor"])
        self.assertFalse(res.data["truncated"])
        by_path = {item["path"]: item for item in res.data["files"]}
        self.assertEqual(sorted(by_path), ["a.txt", "c.txt", "gone.txt"])
        self.assertEqual(by_path["a.txt"]["change"], "modified")
        self.assertEqual((by_path["a.txt"]["added_lines"], by_path["a.txt"]["removed_lines"]), (1, 1))
        self.assertEqual(by_path["c.txt"]["change"], "added")
        self.assertEqual((by_path["c.txt"]["added_lines"], by_path["c.txt"]["removed_lines"]), (2, 0))
        self.assertEqual(by_path["gone.txt"]["change"], "deleted")
        self.assertEqual((by_path["gone.txt"]["added_lines"], by_path["gone.txt"]["removed_lines"]), (0, 1))
        self.assertEqual(res.data["total"], 3)
        # Viewing the diff must not sync sandbox content back to the host worktree.
        self.assertFalse((client.base / "a.txt").exists())

    def test_empty_diff_when_nothing_changed(self):
        baseline = {"a.txt": b"same\n"}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        res = self._diff(ctx)
        self.assertTrue(res.ok)
        self.assertEqual(res.data["files"], [])
        self.assertEqual(res.data["total"], 0)
        self.assertTrue(res.data["complete"])
        unchanged = self._diff(ctx, path="a.txt")
        self.assertEqual(unchanged.data["change"], "unchanged")
        self.assertEqual(unchanged.data["unified_diff"], "")
        self.assertEqual((unchanged.data["added_lines"], unchanged.data["removed_lines"]), (0, 0))

    def test_path_diff_for_modified_added_and_deleted(self):
        baseline = {"a.txt": b"line1\nline2\nline3\n", "gone.txt": b"bye\n"}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        root = client.root_of(sid)
        (root / "a.txt").write_bytes(b"line1\nline2 changed\nline3\n")
        (root / "new.txt").write_bytes(b"hello\nworld\n")
        (root / "gone.txt").unlink()
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)

        modified = self._diff(ctx, path="a.txt", context_lines=1)
        self.assertTrue(modified.ok)
        self.assertEqual(modified.data["change"], "modified")
        self.assertFalse(modified.data["binary"])
        self.assertIn("--- a/a.txt", modified.data["unified_diff"])
        self.assertIn("+++ b/a.txt", modified.data["unified_diff"])
        self.assertIn("-line2", modified.data["unified_diff"])
        self.assertIn("+line2 changed", modified.data["unified_diff"])
        self.assertEqual((modified.data["added_lines"], modified.data["removed_lines"]), (1, 1))
        self.assertFalse(modified.data["truncated"])
        self.assertIsNone(modified.data["next_cursor"])

        added = self._diff(ctx, path="new.txt")
        self.assertEqual(added.data["change"], "added")
        self.assertIn("+hello", added.data["unified_diff"])
        self.assertEqual((added.data["added_lines"], added.data["removed_lines"]), (2, 0))

        deleted = self._diff(ctx, path="gone.txt")
        self.assertEqual(deleted.data["change"], "deleted")
        self.assertIn("-bye", deleted.data["unified_diff"])
        self.assertEqual((deleted.data["added_lines"], deleted.data["removed_lines"]), (0, 1))

    def test_binary_files_report_type_and_size_only(self):
        baseline = {"b.bin": b"\x00\x01old", "text.txt": b"v1\n"}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        root = client.root_of(sid)
        (root / "b.bin").write_bytes(b"\x00\x01\x02new-bytes")
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        summary = self._diff(ctx)
        entry = [item for item in summary.data["files"] if item["path"] == "b.bin"][0]
        self.assertTrue(entry["binary"])
        self.assertEqual(entry["change"], "modified")
        self.assertIsNone(entry["added_lines"])
        self.assertIsNone(entry["removed_lines"])
        self.assertEqual(entry["old_size"], 5)
        self.assertEqual(entry["new_size"], 12)
        detail = self._diff(ctx, path="b.bin")
        self.assertTrue(detail.ok)
        self.assertTrue(detail.data["binary"])
        self.assertIsNone(detail.data["unified_diff"])
        self.assertEqual(detail.data["change"], "modified")

    def test_summary_pagination(self):
        baseline = {f"f{i:02d}.txt": b"old\n" for i in range(5)}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        for i in range(5):
            (client.root_of(sid) / f"f{i:02d}.txt").write_bytes(b"new\n")
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        page1 = self._diff(ctx, limit=2)
        self.assertEqual([f["path"] for f in page1.data["files"]], ["f00.txt", "f01.txt"])
        self.assertEqual(page1.data["next_cursor"], "2")
        self.assertTrue(page1.truncated)
        page2 = self._diff(ctx, limit=2, cursor="2")
        page3 = self._diff(ctx, limit=2, cursor=page2.data["next_cursor"])
        paths = [f["path"] for page in (page1, page2, page3) for f in page.data["files"]]
        self.assertEqual(paths, [f"f{i:02d}.txt" for i in range(5)])
        self.assertIsNone(page3.data["next_cursor"])
        self.assertFalse(page3.truncated)

    def test_long_unified_diff_is_paginated_without_losing_lines(self):
        old_lines = "".join(f"old line {i:03d} " + "x" * 30 + "\n" for i in range(200))
        new_lines = "".join(f"new line {i:03d} " + "x" * 30 + "\n" for i in range(200))
        baseline = {"big.txt": old_lines.encode("utf-8")}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        (client.root_of(sid) / "big.txt").write_bytes(new_lines.encode("utf-8"))
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        cursor = None
        chunks = []
        pages = 0
        while True:
            args = {"path": "big.txt"}
            if cursor:
                args["cursor"] = cursor
            res = self._diff(ctx, **args)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(res.data["added_lines"], 200)
            self.assertEqual(res.data["removed_lines"], 200)
            self.assertLessEqual(len(serialize_for_model(res)), 8_000)
            chunks.append(res.data["unified_diff"])
            pages += 1
            cursor = res.data["next_cursor"]
            if not cursor:
                break
            self.assertLess(pages, 40)
        full = "\n".join(chunk for chunk in chunks if chunk)
        self.assertGreater(pages, 1)
        for i in range(200):
            self.assertIn(f"+new line {i:03d}", full)
            self.assertIn(f"-old line {i:03d}", full)

    def test_incomplete_listing_never_reports_deletions(self):
        baseline = {"a.txt": b"1\n", "b.txt": b"2\n", "c.txt": b"3\n"}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        root = client.root_of(sid)
        (root / "b.txt").unlink()
        ctx = context_for(
            client, sid, permissions=("workspace.read",), baseline=baseline, extras={"diff_scan_max_files": 1}
        )
        res = self._diff(ctx)
        self.assertTrue(res.ok, res.message)
        self.assertFalse(res.data["complete"])
        self.assertEqual(res.data["incomplete_reason"], "file_limit")
        self.assertEqual(res.data["files"], [])
        self.assertGreaterEqual(res.data["unverified_missing"], 1)

    def test_invalid_paths_and_arguments(self):
        baseline = {"a.txt": b"1\n"}
        client, sid, _ = setup_sandbox(baseline)
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        self.assertEqual(self._diff(ctx, path="missing.txt").code, FILE_NOT_FOUND)
        self.assertEqual(self._diff(ctx, path="../escape").code, PATH_NOT_ALLOWED)
        self.assertEqual(self._diff(ctx, path=".git/config").code, PATH_NOT_ALLOWED)
        self.assertEqual(self._diff(ctx, cursor="nope").code, INVALID_ARGUMENTS)
        self.assertEqual(self._diff(ctx, context_lines=99).code, INVALID_ARGUMENTS)
        self.assertEqual(self._diff(ctx, limit=0).code, INVALID_ARGUMENTS)


if __name__ == "__main__":
    unittest.main()
