"""Stage B tests for project scope, principal isolation, managed repo creation, and path safety (T08-T11)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from super_agent.application.projects import ProjectService, validate_registered_root, validate_safe_path
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError


class ProjectScopeTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def _cfg(self, root: Path, **overrides) -> Config:
        base = dict(
            repository="example/demo",
            allowed_actors=("u1", "u2"),
            workers=1,
            workspace_mode="isolated",
            managed_workspace_root=str(root / "managed"),
            executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
        )
        base.update(overrides)
        return Config(**base)

    def test_t08_principal_u2_cannot_access_u1_thread_task_or_receipt(self):
        root = self._temp()
        cfg = self._cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        svc = ProjectService(app.store, cfg, root / "state")
        p1 = svc.create_managed_project(
            repository="example/demo", owner="u1", source="manual", display_name="U1 Secret Project", request_id="req-u1",
        )
        r1 = app.engine.receive({
            "source": "manual", "external_id": "u1-msg-1", "repository": "example/demo",
            "actor": "u1", "kind": "comment", "text": "实现保密功能 SECRET_TITLE_U1",
            "addressed": True, "thread_key": "web:u1-secret", "project_id": p1["id"],
        })
        self.assertEqual(r1["decision"], "accepted")
        tid = r1["task_id"]
        thread_id = r1["thread_id"]

        # U2 tries U1's thread_key, thread:<id>, task_id, project_id, and receipt.
        with patch.object(app.engine.router.evaluator, "evaluate") as evaluate:
            by_key = app.engine.receive({
                "source": "manual", "external_id": "u2-1", "repository": "example/demo",
                "actor": "u2", "kind": "comment", "text": "继续", "addressed": True,
                "thread_key": "web:u1-secret",
            })
            by_tid = app.engine.receive({
                "source": "manual", "external_id": "u2-2", "repository": "example/demo",
                "actor": "u2", "kind": "comment", "text": "继续", "addressed": True,
                "thread_key": f"thread:{thread_id}",
            })
            by_task = app.engine.receive({
                "source": "manual", "external_id": "u2-3", "repository": "example/demo",
                "actor": "u2", "kind": "comment", "text": f"继续 {tid}", "addressed": True,
                "thread_key": "web:u2-own",
            })
            by_proj = app.engine.receive({
                "source": "manual", "external_id": "u2-4", "repository": "example/demo",
                "actor": "u2", "kind": "comment", "text": "开发新功能", "addressed": True,
                "thread_key": "web:u2-own-2", "project_id": p1["id"],
            })
        evaluate.assert_not_called()
        for res in (by_key, by_tid, by_task, by_proj):
            self.assertEqual(res["decision"], "clarify", res)
            self.assertIsNone(res["task_id"])
            self.assertNotIn("SECRET_TITLE_U1", res.get("clarification_prompt", ""))
            self.assertNotIn(tid, res.get("clarification_prompt", ""))

        self.assertIsNone(app.engine.router.receipt("manual", "u1-msg-1", actor="u2"))
        self.assertIsNotNone(app.engine.router.receipt("manual", "u1-msg-1", actor="u1"))
        self.assertIsNone(svc.get_project(p1["id"], "u2", source="manual"))
        self.assertEqual(svc.list_projects("u2", source="manual"), [])

    def test_t09_same_actor_same_repo_different_projects_isolated(self):
        root = self._temp()
        cfg = self._cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        svc = ProjectService(app.store, cfg, root / "state")
        pa = svc.create_managed_project(
            repository="example/demo", owner="u1", source="manual", display_name="Proj A", request_id="pa",
        )
        pb = svc.create_managed_project(
            repository="example/demo", owner="u1", source="manual", display_name="Proj B", request_id="pb",
        )
        ra = app.engine.receive({
            "source": "manual", "external_id": "a-1", "repository": "example/demo",
            "actor": "u1", "kind": "comment", "text": "开发模块A",
            "addressed": True, "thread_key": "web:proj-a", "project_id": pa["id"],
        })
        rb = app.engine.receive({
            "source": "manual", "external_id": "b-1", "repository": "example/demo",
            "actor": "u1", "kind": "comment", "text": "开发模块B",
            "addressed": True, "thread_key": "web:proj-b", "project_id": pb["id"],
        })
        self.assertEqual(ra["decision"], "accepted")
        self.assertEqual(rb["decision"], "accepted")

        # Trying to merge A into B or resume A's task inside B must be rejected.
        merge_res = app.engine.receive({
            "source": "manual", "external_id": "b-merge", "repository": "example/demo",
            "actor": "u1", "kind": "comment",
            "text": f"确认合并任务 {ra['task_id']} 到 {rb['task_id']}",
            "addressed": True, "thread_key": "web:proj-b", "project_id": pb["id"],
        })
        self.assertNotIn("work_id", merge_res)
        self.assertIn("未找到", merge_res.get("final_answer", ""))

        cross_resume = app.engine.receive({
            "source": "manual", "external_id": "b-resume-a", "repository": "example/demo",
            "actor": "u1", "kind": "comment",
            "text": f"继续 {ra['task_id']}",
            "addressed": True, "thread_key": "web:proj-b", "project_id": pb["id"],
        })
        self.assertEqual(cross_resume["decision"], "clarify")
        self.assertIsNone(cross_resume["task_id"])

        # Rebinding Proj A thread to Proj B is forbidden.
        rebind = app.engine.receive({
            "source": "manual", "external_id": "a-rebind", "repository": "example/demo",
            "actor": "u1", "kind": "comment", "text": "继续",
            "addressed": True, "thread_key": "web:proj-a", "project_id": pb["id"],
        })
        self.assertEqual(rebind["decision"], "clarify")
        self.assertIsNone(rebind["task_id"])

    def test_t10_concurrent_managed_project_create_idempotent_and_blocked_on_failure(self):
        root = self._temp()
        cfg = self._cfg(root)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        svc = ProjectService(app.store, cfg, root / "state")

        # Simulated git init failure marks project blocked.
        def failing_git(path: Path):
            raise RuntimeError("disk full")

        with self.assertRaises(UserError):
            svc.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="RetryProj", request_id="req-same", git_init_fn=failing_git,
            )
        with app.store.tx(write=False) as db:
            row = db.execute("SELECT * FROM projects WHERE request_id=?", ("req-same",)).fetchone()
            self.assertEqual(row["status"], "blocked")

        # Retrying with same request_id recovers the single record cleanly.
        results = []
        errors = []

        def worker():
            try:
                results.append(svc.create_managed_project(
                    repository="example/demo", owner="u1", source="manual",
                    display_name="RetryProj", request_id="req-same",
                ))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(results[0]["status"], "active")
        base = Path(results[0]["root_ref"])
        self.assertTrue((base / ".git").is_dir())
        self.assertFalse((base / "README.md").exists())
        remotes = subprocess.run(["git", "remote"], cwd=base, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(remotes, "")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=base, check=True, capture_output=True, text=True).stdout.strip()
        self.assertTrue(head)

    def test_t11_path_safety_rejects_traversal_unc_links_and_nested_registration(self):
        root = self._temp()
        allowed = root / "allowed"
        allowed.mkdir()
        outside = root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE_MARKER", encoding="utf-8")

        for bad in ("../outside/secret.txt", "..\\outside\\secret.txt", "\\\\server\\share\\file", "//server/share/file", "a\x00b"):
            with self.assertRaises(UserError, msg=bad):
                validate_safe_path(bad, allowed)

        if os.name != "nt":
            with self.assertRaises(UserError):
                validate_safe_path("/etc/passwd", allowed)
        else:
            with self.assertRaises(UserError):
                validate_safe_path("Z:\\escape\\file.txt", allowed)

        # Reject registering filesystem root, credential dirs, and nested project dirs.
        with self.assertRaises(UserError):
            validate_registered_root(allowed.anchor)
        ssh_dir = root / ".ssh"
        ssh_dir.mkdir()
        with self.assertRaises(UserError):
            validate_registered_root(ssh_dir)

        proj_a = root / "proj_a"
        nested = proj_a / "sub"
        nested.mkdir(parents=True)
        with self.assertRaises(UserError):
            validate_registered_root(nested, existing_project_roots=(proj_a,))
        with self.assertRaises(UserError):
            validate_registered_root(allowed, forbidden_roots=(root,))
