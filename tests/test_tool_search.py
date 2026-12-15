"""Batch 04: search_text — filters, context, stable pagination, skips and output limits."""
from __future__ import annotations

import os
import unittest

from super_agent.tools import create_tool_registry, serialize_for_model
from super_agent.tools.result import FILE_NOT_FOUND, INVALID_ARGUMENTS, PATH_NOT_ALLOWED
from tests.tool_test_support import context_for, setup_sandbox


class SearchTextToolTests(unittest.TestCase):
    def _search(self, ctx, **args):
        return create_tool_registry().execute("search_text", args, ctx)

    def _ctx(self, files):
        client, sid, baseline = setup_sandbox(files)
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        return client, sid, ctx

    def test_path_pattern_and_case_filters(self):
        files = {
            "src/a.py": "Needle here\nsecond line\n",
            "src/b.txt": "needle in text\n",
            "docs/c.py": "needle in docs\n",
            "src/sub/d.py": "nothing\n",
        }
        _, _, ctx = self._ctx(files)
        all_hits = self._search(ctx, query="needle")
        self.assertTrue(all_hits.ok)
        self.assertEqual(
            [(m["path"], m["line"]) for m in all_hits.data["matches"]],
            [("docs/c.py", 1), ("src/a.py", 1), ("src/b.txt", 1)],
        )
        self.assertFalse(all_hits.data["truncated"])
        self.assertIsNone(all_hits.data["next_cursor"])

        sensitive = self._search(ctx, query="needle", case_sensitive=True)
        self.assertEqual([(m["path"], m["line"]) for m in sensitive.data["matches"]], [("docs/c.py", 1), ("src/b.txt", 1)])

        py_only = self._search(ctx, query="needle", file_pattern="*.py")
        self.assertEqual([m["path"] for m in py_only.data["matches"]], ["docs/c.py", "src/a.py"])

        scoped = self._search(ctx, query="needle", path="src", file_pattern="*.py")
        self.assertEqual([m["path"] for m in scoped.data["matches"]], ["src/a.py"])

    def test_match_line_numbers_and_context_lines(self):
        text = "def outer():\n    # before\n    target = 1\n    # after\n    return target\n"
        _, _, ctx = self._ctx({"app.py": text})
        res = self._search(ctx, query="target = 1", context_lines=1)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.data["matches"]), 1)
        match = res.data["matches"][0]
        self.assertEqual(match["path"], "app.py")
        self.assertEqual(match["line"], 3)
        self.assertEqual(match["content"], "    target = 1")
        self.assertEqual(match["before"], ["    # before"])
        self.assertEqual(match["after"], ["    # after"])

    def test_stable_cursor_pagination(self):
        lines = "".join(f"needle line {i:02d}\n" for i in range(1, 26))
        _, _, ctx = self._ctx({"many.txt": lines})
        first = self._search(ctx, query="needle", max_results=10)
        self.assertEqual(len(first.data["matches"]), 10)
        self.assertEqual(first.data["next_cursor"], "10")
        self.assertTrue(first.truncated)
        second = self._search(ctx, query="needle", max_results=10, cursor=first.data["next_cursor"])
        self.assertEqual(len(second.data["matches"]), 10)
        self.assertEqual(second.data["next_cursor"], "20")
        third = self._search(ctx, query="needle", max_results=10, cursor=second.data["next_cursor"])
        self.assertEqual(len(third.data["matches"]), 5)
        self.assertIsNone(third.data["next_cursor"])
        self.assertFalse(third.truncated)
        lines_seen = [m["line"] for page in (first, second, third) for m in page.data["matches"]]
        self.assertEqual(lines_seen, list(range(1, 26)))
        # Repeating the same query returns the same first page (stable sort).
        again = self._search(ctx, query="needle", max_results=10)
        self.assertEqual(again.data["matches"], first.data["matches"])

    def test_skips_binary_symlinks_vcs_deps_and_large_files(self):
        files = {
            "good.txt": "needle visible\n",
            ".git/objects/blob": "needle hidden\n",
            "node_modules/pkg/index.js": "needle hidden\n",
            "__pycache__/x.py": "needle hidden\n",
            "bin.dat": b"needle\x00binary",
            "latin1.txt": b"needle caf\xe9\n",
            "huge.txt": ("needle " + "x" * 1_000_000).encode("utf-8"),
        }
        client, sid, ctx = self._ctx(files)
        res = self._search(ctx, query="needle")
        self.assertTrue(res.ok)
        self.assertEqual([m["path"] for m in res.data["matches"]], ["good.txt"])
        skipped = res.data["skipped"]
        self.assertGreaterEqual(skipped["binary"], 1)
        self.assertGreaterEqual(skipped["non_text"], 1)
        self.assertGreaterEqual(skipped["large"], 1)

        try:
            os.symlink(client.root_of(sid) / "good.txt", client.root_of(sid) / "link.txt")
        except (OSError, NotImplementedError):
            pass
        else:
            res2 = self._search(ctx, query="needle")
            self.assertEqual([m["path"] for m in res2.data["matches"]], ["good.txt"])
            self.assertGreaterEqual(res2.data["skipped"]["symlink"], 1)

    def test_output_limit_and_cursor_cover_all_results(self):
        lines = "".join(f"needle {i:02d} " + "z" * 400 + "\n" for i in range(40))
        _, _, ctx = self._ctx({"long.txt": lines})
        cursor = None
        seen: list[int] = []
        pages = 0
        while True:
            args = {"query": "needle", "max_results": 20}
            if cursor:
                args["cursor"] = cursor
            res = self._search(ctx, **args)
            self.assertTrue(res.ok, res.message)
            self.assertLessEqual(len(serialize_for_model(res)), 8_000)
            self.assertLess(len(res.data["matches"]), 20, "page should be reduced to fit the output budget")
            if res.data["next_cursor"]:
                self.assertTrue(res.truncated)
            seen.extend(m["line"] for m in res.data["matches"])
            pages += 1
            cursor = res.data["next_cursor"]
            if not cursor:
                break
            self.assertLess(pages, 60)
        self.assertEqual(seen, list(range(1, 41)))

    def test_invalid_arguments_and_paths(self):
        _, _, ctx = self._ctx({"a.txt": "needle\n"})
        self.assertEqual(self._search(ctx, query="").code, INVALID_ARGUMENTS)
        self.assertEqual(self._search(ctx, query="needle", cursor="abc").code, INVALID_ARGUMENTS)
        self.assertEqual(self._search(ctx, query="needle", max_results=0).code, INVALID_ARGUMENTS)
        self.assertEqual(self._search(ctx, query="needle", context_lines=99).code, INVALID_ARGUMENTS)
        self.assertEqual(self._search(ctx, query="needle", path="../").code, PATH_NOT_ALLOWED)
        self.assertEqual(self._search(ctx, query="needle", path="missing").code, FILE_NOT_FOUND)
        self.assertEqual(self._search(ctx, query="needle", path=".git").code, PATH_NOT_ALLOWED)


if __name__ == "__main__":
    unittest.main()
