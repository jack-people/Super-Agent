"""Batch 05: edit_file — unique match, version checks, newline/permission preservation, rollback."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
import stat
import unittest

from super_agent.tools import create_tool_registry
from super_agent.tools.result import (
    CONTENT_MISMATCH,
    FILE_NOT_FOUND,
    INVALID_ARGUMENTS,
    MULTIPLE_MATCHES,
    NOT_TEXT_FILE,
    PATH_NOT_ALLOWED,
    VERSION_CONFLICT,
)
from tests.tool_test_support import context_for, setup_sandbox

WRITABLE = ("workspace.read", "workspace.write")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class EditFileToolTests(unittest.TestCase):
    def _edit(self, ctx, **args):
        return create_tool_registry().execute("edit_file", args, ctx)

    def test_unique_match_returns_new_hash_lines_and_diff(self):
        client, sid, baseline = setup_sandbox({"config.py": "workers = 1\nmode = 'dev'\n"})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        old_sha = sha(baseline["config.py"])
        res = self._edit(
            ctx, path="config.py", old_text="workers = 1", new_text="workers = 3", expected_sha256=old_sha
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.data["path"], "config.py")
        self.assertEqual(res.data["old_sha256"], old_sha)
        self.assertEqual(res.data["line_start"], 1)
        self.assertEqual(res.data["line_end"], 1)
        updated = (client.root_of(sid) / "config.py").read_bytes()
        self.assertEqual(updated, b"workers = 3\nmode = 'dev'\n")
        self.assertEqual(res.data["sha256"], sha(updated))
        self.assertIn("-workers = 1", res.data["diff"])
        self.assertIn("+workers = 3", res.data["diff"])
        self.assertIn("generation", ctx.cache)

    def test_zero_match_is_rejected_and_file_unchanged(self):
        client, sid, baseline = setup_sandbox({"app.py": "value = 1\n"})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        res = self._edit(
            ctx, path="app.py", old_text="value = 2", new_text="value = 3", expected_sha256=sha(baseline["app.py"])
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.code, CONTENT_MISMATCH)
        self.assertEqual((client.root_of(sid) / "app.py").read_bytes(), baseline["app.py"])
        self.assertEqual([p.name for p in client.root_of(sid).rglob("*")], ["app.py"])

    def test_multiple_matches_are_rejected_and_file_unchanged(self):
        original = b"def first():\n    value = 1\n\ndef second():\n    value = 1\n"
        client, sid, baseline = setup_sandbox({"app.py": original})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        res = self._edit(
            ctx, path="app.py", old_text="value = 1", new_text="value = 2", expected_sha256=sha(original)
        )
        self.assertEqual(res.code, MULTIPLE_MATCHES)
        self.assertEqual((client.root_of(sid) / "app.py").read_bytes(), original)
        # More context makes the target unique.
        ok = self._edit(
            ctx, path="app.py", old_text="def first():\n    value = 1", new_text="def first():\n    value = 2",
            expected_sha256=sha(original),
        )
        self.assertTrue(ok.ok)
        self.assertEqual(
            (client.root_of(sid) / "app.py").read_bytes(),
            b"def first():\n    value = 2\n\ndef second():\n    value = 1\n",
        )

    def test_version_conflict_rejects_stale_hash(self):
        original = b"x = 1\n"
        client, sid, baseline = setup_sandbox({"app.py": original})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        first = self._edit(ctx, path="app.py", old_text="x = 1", new_text="x = 2", expected_sha256=sha(original))
        self.assertTrue(first.ok)
        stale = self._edit(ctx, path="app.py", old_text="x = 2", new_text="x = 3", expected_sha256=sha(original))
        self.assertEqual(stale.code, VERSION_CONFLICT)
        self.assertEqual(stale.data["current_sha256"], first.data["sha256"])
        self.assertEqual((client.root_of(sid) / "app.py").read_bytes(), b"x = 2\n")

    def test_external_modification_after_read_is_detected(self):
        original = b"x = 1\n"
        client, sid, baseline = setup_sandbox({"app.py": original})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        read = create_tool_registry().execute("read_file", {"path": "app.py"}, ctx)
        (client.root_of(sid) / "app.py").write_bytes(b"x = 99\n")
        res = self._edit(
            ctx, path="app.py", old_text="x = 1", new_text="x = 2", expected_sha256=read.data["sha256"]
        )
        self.assertEqual(res.code, VERSION_CONFLICT)
        self.assertEqual((client.root_of(sid) / "app.py").read_bytes(), b"x = 99\n")

    def test_crlf_newline_style_is_preserved(self):
        original = b"def f():\r\n    return 1\r\n"
        client, sid, baseline = setup_sandbox({"win.py": original})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        res = self._edit(
            ctx, path="win.py", old_text="def f():\n    return 1", new_text="def f():\n    return 2",
            expected_sha256=sha(original),
        )
        self.assertTrue(res.ok, res.message)
        updated = (client.root_of(sid) / "win.py").read_bytes()
        self.assertEqual(updated, b"def f():\r\n    return 2\r\n")
        self.assertNotIn(b"\n", updated.replace(b"\r\n", b""))
        self.assertEqual(res.data["line_start"], 1)
        self.assertEqual(res.data["line_end"], 2)

    def test_file_permissions_are_preserved(self):
        original = b"x = 1\n"
        client, sid, baseline = setup_sandbox({"app.py": original})
        self.addCleanup(client.close)
        target = client.root_of(sid) / "app.py"
        desired = 0o640 if os.name != "nt" else stat.S_IMODE(target.stat().st_mode)
        os.chmod(target, desired)
        before = stat.S_IMODE(target.stat().st_mode)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        res = self._edit(ctx, path="app.py", old_text="x = 1", new_text="x = 2", expected_sha256=sha(original))
        self.assertTrue(res.ok, res.message)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), before)

    def test_oversized_result_rolls_back_and_cleans_temp_files(self):
        original = b"x = 1\n"
        client, sid, baseline = setup_sandbox({"app.py": original})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        res = self._edit(
            ctx, path="app.py", old_text="x = 1", new_text="y" * 400_001, expected_sha256=sha(original)
        )
        self.assertEqual(res.code, INVALID_ARGUMENTS)
        root = client.root_of(sid)
        self.assertEqual((root / "app.py").read_bytes(), original)
        self.assertEqual(sorted(p.name for p in root.rglob("*")), ["app.py"])

    def test_invalid_arguments_and_paths(self):
        client, sid, baseline = setup_sandbox({"app.py": "x = 1\n", "bin.dat": b"a\x00b"})
        self.addCleanup(client.close)
        ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline)
        good_sha = sha(baseline["app.py"])
        self.assertEqual(self._edit(ctx, path="app.py", old_text="", new_text="y", expected_sha256=good_sha).code, INVALID_ARGUMENTS)
        self.assertEqual(self._edit(ctx, path="app.py", old_text="x", new_text="y", expected_sha256="abc").code, INVALID_ARGUMENTS)
        self.assertEqual(self._edit(ctx, path="missing.py", old_text="x", new_text="y", expected_sha256=good_sha).code, FILE_NOT_FOUND)
        self.assertEqual(self._edit(ctx, path="../x.py", old_text="x", new_text="y", expected_sha256=good_sha).code, PATH_NOT_ALLOWED)
        self.assertEqual(self._edit(ctx, path=".git/config", old_text="x", new_text="y", expected_sha256=good_sha).code, PATH_NOT_ALLOWED)
        self.assertEqual(
            self._edit(ctx, path="bin.dat", old_text="a", new_text="y", expected_sha256=sha(baseline["bin.dat"])).code,
            NOT_TEXT_FILE,
        )
        readonly = context_for(client, sid, permissions=("workspace.read",), baseline=baseline)
        self.assertEqual(
            self._edit(readonly, path="app.py", old_text="x = 1", new_text="x = 2", expected_sha256=good_sha).code,
            "PERMISSION_DENIED",
        )

    def test_concurrent_edits_on_separate_files_are_isolated(self):
        files = {"a.py": "a = 1\n", "b.py": "b = 1\n"}
        client, sid, baseline = setup_sandbox(files)
        self.addCleanup(client.close)

        def edit(path: str, old: str, new: str):
            ctx = context_for(client, sid, permissions=WRITABLE, baseline=baseline, task_id="task-" + path)
            return self._edit(ctx, path=path, old_text=old, new_text=new, expected_sha256=sha(baseline[path]))

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda item: edit(*item), [("a.py", "a = 1", "a = 2"), ("b.py", "b = 1", "b = 2")]))
        self.assertTrue(all(r.ok for r in results), [r.message for r in results])
        root = client.root_of(sid)
        self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "a = 2\n")
        self.assertEqual((root / "b.py").read_text(encoding="utf-8"), "b = 2\n")
        self.assertEqual(sorted(p.name for p in root.rglob("*")), ["a.py", "b.py"])


if __name__ == "__main__":
    unittest.main()
