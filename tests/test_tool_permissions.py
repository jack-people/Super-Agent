"""Batch 03: permission checks at presentation, execution and recovery boundaries."""
from __future__ import annotations

import hashlib
import unittest
from datetime import datetime, timedelta, timezone

from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.domain.mandates import KNOWN_PERMISSIONS, clamp_permissions, default_ceiling_for_mode, verify_mandate
from super_agent.tools import create_tool_registry
from super_agent.tools.result import PERMISSION_DENIED
from tests.tool_test_support import context_for, setup_sandbox


class ToolPermissionTests(unittest.TestCase):
    def setUp(self):
        self.client, self.sid, self.baseline = setup_sandbox({"app.py": "def run():\n    return 'v1'\n"})
        self.addCleanup(self.client.close)
        self.registry = create_tool_registry()
        self.sha = hashlib.sha256(self.baseline["app.py"]).hexdigest()

    def test_readonly_task_does_not_see_or_execute_write_tools(self):
        ctx = context_for(self.client, self.sid, permissions=("workspace.read",), baseline=self.baseline)
        visible = [s["function"]["name"] for s in self.registry.get_tool_schemas(ctx)]
        self.assertEqual(visible, ["list_files", "read_file", "search_text", "get_diff", "read_artifact", "find_symbol", "list_symbols", "repo_map"])
        forged = [
            ("write_file", {"path": "app.py", "content": "pwned"}),
            ("edit_file", {"path": "app.py", "old_text": "v1", "new_text": "v2", "expected_sha256": self.sha}),
            ("run_command", {"argv": ["python3", "-c", "print('pwned')"]}),
        ]
        before_commands = len(self.client.commands_run)
        for name, args in forged:
            with self.subTest(tool=name):
                result = self.registry.execute(name, args, ctx)
                self.assertFalse(result.ok)
                self.assertEqual(result.code, PERMISSION_DENIED)
        self.assertEqual(len(self.client.commands_run), before_commands)
        self.assertEqual((self.client.root_of(self.sid) / "app.py").read_text(encoding="utf-8"), "def run():\n    return 'v1'\n")

    def test_write_only_and_edit_permission_split(self):
        write_only = context_for(self.client, self.sid, permissions=("workspace.write",), baseline=self.baseline)
        names = [s["function"]["name"] for s in self.registry.get_tool_schemas(write_only)]
        self.assertEqual(names, ["write_file"])
        self.assertEqual(
            self.registry.execute("edit_file", {"path": "app.py", "old_text": "v1", "new_text": "v2", "expected_sha256": self.sha}, write_only).code,
            PERMISSION_DENIED,
        )
        both = context_for(self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline)
        self.assertIn("edit_file", [s["function"]["name"] for s in self.registry.get_tool_schemas(both)])
        self.assertEqual(
            self.registry.execute("edit_file", {"path": "app.py", "old_text": "v1", "new_text": "v2", "expected_sha256": self.sha}, both).code,
            "OK",
        )

    def test_command_requires_commands_run_and_workspace_write(self):
        write_only = context_for(self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline)
        self.assertEqual(self.registry.execute("run_command", {"argv": ["python3", "-c", "print(1)"]}, write_only).code, PERMISSION_DENIED)
        read_command = context_for(self.client, self.sid, permissions=("workspace.read", "commands.run"), baseline=self.baseline)
        self.assertEqual(self.registry.execute("run_command", {"argv": ["python3", "-c", "print(1)"]}, read_command).code, PERMISSION_DENIED)
        full = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write", "commands.run"), baseline=self.baseline
        )
        self.assertTrue(self.registry.execute("run_command", {"argv": ["python3", "-c", "print(1)"]}, full).ok)

    def test_checks_run_alone_does_not_enable_arbitrary_commands(self):
        ctx = context_for(self.client, self.sid, permissions=("workspace.read", "checks.run"), baseline=self.baseline)
        names = [s["function"]["name"] for s in self.registry.get_tool_schemas(ctx)]
        self.assertNotIn("run_command", names)
        self.assertIn("run_check", names)
        self.assertEqual(self.registry.execute("run_command", {"argv": ["python3", "-c", "print(1)"]}, ctx).code, PERMISSION_DENIED)

    def test_permission_revocation_mid_task_is_enforced(self):
        state = {"valid": True, "perms": frozenset({"workspace.read", "workspace.write"})}

        def verifier():
            if state["valid"]:
                return True, "", state["perms"]
            return False, "authorization revoked", frozenset()

        ctx = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write"),
            baseline=self.baseline, permission_verifier=verifier,
        )
        first = self.registry.execute("write_file", {"path": "note.txt", "content": "one"}, ctx)
        self.assertTrue(first.ok)
        state["valid"] = False
        second = self.registry.execute("write_file", {"path": "note.txt", "content": "two"}, ctx)
        self.assertEqual(second.code, PERMISSION_DENIED)
        self.assertIn("revoked", second.message)
        self.assertEqual((self.client.root_of(self.sid) / "note.txt").read_text(encoding="utf-8"), "one")

        # A verifier can narrow permissions but never widen beyond the original grant.
        narrowed = context_for(
            self.client, self.sid, permissions=("workspace.read",),
            baseline=self.baseline,
            permission_verifier=lambda: (True, "", frozenset({"workspace.read", "workspace.write"})),
        )
        widened = self.registry.execute("write_file", {"path": "note.txt", "content": "two"}, narrowed)
        self.assertEqual(widened.code, PERMISSION_DENIED)

    def test_expired_and_missing_mandate_is_rejected(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="milliseconds")
        future = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(timespec="milliseconds")
        expired_ctx = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline,
            mandate={"scope": "example/demo", "permissions": ["workspace.read", "workspace.write"], "expires_at": past},
            repository="example/demo", executor_mode="direct_model",
        )
        res = self.registry.execute("write_file", {"path": "note.txt", "content": "x"}, expired_ctx)
        self.assertEqual(res.code, PERMISSION_DENIED)
        self.assertIn("expired", res.message)

        wrong_scope = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline,
            mandate={"scope": "other/repo", "permissions": ["workspace.read", "workspace.write"], "expires_at": future},
            repository="example/demo", executor_mode="direct_model",
        )
        self.assertEqual(self.registry.execute("write_file", {"path": "note.txt", "content": "x"}, wrong_scope).code, PERMISSION_DENIED)

        valid = context_for(
            self.client, self.sid, permissions=("workspace.read", "workspace.write"), baseline=self.baseline,
            mandate={"scope": "example/demo", "permissions": ["workspace.read", "workspace.write"], "expires_at": future},
            repository="example/demo", executor_mode="direct_model",
        )
        self.assertTrue(self.registry.execute("write_file", {"path": "note.txt", "content": "ok"}, valid).ok)

    def test_old_config_does_not_implicitly_gain_new_permissions(self):
        self.assertNotIn("commands.run", default_ceiling_for_mode("direct_model"))
        self.assertNotIn("workspace.delete", default_ceiling_for_mode("direct_model"))
        self.assertNotIn("mcp.access", default_ceiling_for_mode("direct_model"))
        self.assertNotIn("network.access", default_ceiling_for_mode("direct_model"))
        for perm in ("workspace.delete", "commands.run", "mcp.access", "network.access"):
            self.assertIn(perm, KNOWN_PERMISSIONS)

        old_config = Config(executor_mode="direct_model", workspace_root=".", evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="m")
        self.assertEqual(old_config.mandate_permissions, ())
        # Requesting commands.run under an old ceiling is clamped away, not granted.
        self.assertEqual(clamp_permissions(("workspace.read", "workspace.write", "commands.run"), old_config), ("workspace.read", "workspace.write"))
        # Explicit ceiling keeps the requested new permission.
        new_config = Config(
            executor_mode="direct_model", workspace_root=".", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="m", mandate_permissions=("workspace.read", "workspace.write", "commands.run"),
        )
        self.assertIn("commands.run", clamp_permissions(("workspace.read", "workspace.write", "commands.run"), new_config))

        old_mandate = {"scope": "example/demo", "permissions": ["workspace.read", "workspace.write"]}
        check = verify_mandate(old_mandate, repository="example/demo", executor_mode="direct_model")
        self.assertTrue(check.valid)
        self.assertEqual(set(check.permissions), {"workspace.read", "workspace.write"})
        with self.assertRaises(UserError):
            Config(mandate_permissions=("workspace.read", "admin.root"))

    def test_default_writable_schemas_drop_run_command(self):
        cfg = Config(executor_mode="direct_model", workspace_root=".", evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="m")
        from super_agent.domain.mandates import effective_permission_ceiling

        perms = effective_permission_ceiling(cfg)
        ctx = context_for(self.client, self.sid, permissions=perms, baseline=self.baseline)
        names = [s["function"]["name"] for s in self.registry.get_tool_schemas(ctx)]
        self.assertEqual(names, ["list_files", "read_file", "search_text", "write_file", "edit_file", "get_diff", "apply_patch", "run_check", "read_artifact", "find_symbol", "list_symbols", "repo_map"])
        self.assertNotIn("run_command", names)

        migrated = Config(
            executor_mode="direct_model", workspace_root=".", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="m", mandate_permissions=("workspace.read", "workspace.write", "checks.run", "commands.run"),
        )
        ctx2 = context_for(self.client, self.sid, permissions=effective_permission_ceiling(migrated), baseline=self.baseline)
        self.assertIn("run_command", [s["function"]["name"] for s in self.registry.get_tool_schemas(ctx2)])


if __name__ == "__main__":
    unittest.main()
