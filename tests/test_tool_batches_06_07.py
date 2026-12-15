"""Batch 06/07 regression tests using disposable local sandbox doubles."""
import hashlib
import unittest
from unittest.mock import patch

from super_agent.tools import create_tool_registry
from super_agent.tools.builtin.artifacts import close_artifacts
from tests.tool_test_support import setup_sandbox, context_for

READ = "workspace.read"
WRITE = "workspace.write"


class WorkerToolTests(unittest.TestCase):
    def setUp(self):
        self.client, self.sid, self.base = setup_sandbox({"a.py": "x = 1\r\n", "b.py": "y = 1\n"})
        self.addCleanup(self.client.close)
        self.root = self.client.root_of(self.sid)
        self.registry = create_tool_registry()
        self.ctx = context_for(self.client, self.sid, baseline=self.base,
                               permissions=(READ, WRITE, "commands.run", "checks.run"))
        self.addCleanup(close_artifacts, self.ctx)

    def invoke(self, name, **args):
        return self.registry.execute(name, args, self.ctx)

    def edit(self, path):
        return {"op": "edit", "path": path, "expected_sha256": hashlib.sha256(self.base[path]).hexdigest(),
                "edits": [{"old_text": "1", "new_text": "2"}]}

    def test_multi_patch_conflict_and_new_file(self):
        a, b = self.edit("a.py"), self.edit("b.py")
        result = self.invoke("apply_patch", changes=[a, dict(b, expected_sha256="wrong")])
        self.assertEqual(result.code, "VERSION_CONFLICT")
        self.assertEqual((self.root/"a.py").read_bytes(), self.base["a.py"])
        create = {"op": "create", "path": "src/c.py", "content": "c=1"}
        result = self.invoke("apply_patch", changes=[a, b, create])
        self.assertTrue(result.ok, result)
        self.assertEqual((self.root/"a.py").read_bytes(), b"x = 2\r\n")
        self.assertEqual((self.root/"src/c.py").read_text(), "c=1")

    def test_patch_rolls_back_if_later_target_cannot_be_created(self):
        blocked = {"op": "create", "path": "b.py/impossible.py", "content": "bad"}
        result = self.invoke("apply_patch", changes=[self.edit("a.py"), blocked])
        self.assertFalse(result.ok)
        self.assertEqual((self.root/"a.py").read_bytes(), self.base["a.py"])
        self.assertEqual(set(p.name for p in self.root.iterdir()), set(self.base))

    def test_patch_delete_permission_and_traversal(self):
        delete = {"op": "delete", "path": "a.py", "expected_sha256": self.edit("a.py")["expected_sha256"]}
        self.assertEqual(self.invoke("apply_patch", changes=[delete]).code, "PERMISSION_DENIED")
        self.assertFalse(self.invoke("apply_patch", changes=[dict(delete, path="../a.py")]).ok)
        ctx = context_for(self.client, self.sid, permissions=(READ, WRITE, "workspace.delete"))
        self.assertTrue(self.registry.execute("apply_patch", {"changes": [delete]}, ctx).ok)
        self.assertFalse((self.root/"a.py").exists())

    def test_disposable_check_and_evidence_invalidation(self):
        self.client.upload_files(self.sid, {"tests/test_ok.py": b"import unittest\nclass T(unittest.TestCase):\n"
                                 b" def test_ok(self):\n  open('scratch', 'w').close()\n"})
        with patch.object(self.client, "delete_sandbox") as cleanup:
            result = self.invoke("run_check", profile="python_unittest")
            cleanup.assert_called_once()
            self.assertNotEqual(cleanup.call_args.args[0], self.sid)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.data["test_count"], 1)
        self.assertFalse((self.root/"scratch").exists())
        self.assertEqual(len(self.ctx.extras["verification"]["snapshot_sha256"]), 64)
        self.invoke("write_file", path="a.py", content="x=3")
        self.assertNotIn("verification", self.ctx.extras)

    def test_profiles_and_zero_tests(self):
        self.assertFalse(self.invoke("run_check", profile="arbitrary").ok)
        self.client.upload_files(self.sid, {"tests/empty.py": b""})
        self.assertEqual(self.invoke("run_check", profile="python_unittest").code, "NOT_VERIFIED")
        self.assertTrue(self.invoke("run_check", profile="python_compile").ok)
        ctx = context_for(self.client, self.sid)
        self.assertEqual(self.registry.execute("run_check", {"profile":"python_compile"}, ctx).code, "PERMISSION_DENIED")

    def test_check_output_can_be_paged_but_not_with_revoked_permissions(self):
        self.client.upload_files(self.sid, {"tests/test_verbose.py":
            b"import unittest\nclass T(unittest.TestCase):\n def test_loud(self): print('X'*20000)\n"})
        check = self.invoke("run_check", profile="python_unittest")
        self.assertTrue(check.ok, check.message)
        self.assertTrue(check.truncated)
        self.assertTrue(check.artifact_id)
        self.assertIn("duration_ms", self.ctx.extras["verification"])
        args = dict(artifact_id=check.artifact_id, offset=8000, limit=7)
        self.assertEqual(self.invoke("read_artifact", **args).data["content"], "XXXXXXX")
        from dataclasses import replace
        narrowed = replace(self.ctx, permissions=frozenset({READ}))
        self.assertEqual(self.registry.execute("read_artifact", args, narrowed).code, "PERMISSION_DENIED")

    def test_output_retrieval_is_task_scoped(self):
        result = self.invoke("run_command", argv=["python3","-c","print('a'*5000+'CENTER'+'b'*6000)"])
        self.assertTrue(result.artifact_id)
        args = dict(artifact_id=result.artifact_id, offset=5000, limit=6)
        self.assertEqual(self.invoke("read_artifact", **args).data["content"], "CENTER")
        other = context_for(self.client, self.sid, task_id="other", permissions=self.ctx.permissions)
        self.assertFalse(self.registry.execute("read_artifact", args, other).ok)
        close_artifacts(self.ctx)
        self.assertFalse(self.invoke("read_artifact", **args).ok)

    def test_cache_reuse_external_change_and_write_invalidation(self):
        for name, args in [("read_file", {"path":"a.py"}), ("list_files", {}), ("search_text", {"query":"x"})]:
            tool = self.registry.get_tool(name)
            with patch.object(tool, "execute", wraps=tool.execute) as call:
                self.assertTrue(self.invoke(name, **args).ok)
                self.invoke(name, **args)
                self.assertEqual(call.call_count, 1, name)
                (self.root/"a.py").write_text("x = 123" + name)
                self.invoke(name, **args)
                self.assertEqual(call.call_count, 2)
                self.invoke("write_file", path="a.py", content="x = 1")
                self.invoke(name, **args)
                self.assertEqual(call.call_count, 3)
