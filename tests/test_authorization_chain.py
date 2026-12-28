"""W2/W3 authorization chain tests: Router selection -> Dispatcher claim -> isolated worktree A->B->B."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.projects import ProjectService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.runtime.executors import ConfiguredProcessExecutor
from super_agent.runtime.workspace_binding import (
    WorkspaceBindingError,
    ensure_no_reparse_components,
    verified_linked_worktree,
)
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore


def _init_repo(path: Path, readme: str = "BASE\n") -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text(readme, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True,
                          text=True).stdout.strip()


def _make_dir_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name == "nt":
            try:
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                               check=True, capture_output=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise unittest.SkipTest("directory junction creation is unavailable") from exc
        else:
            raise


class AuthorizationChainTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def _setup(self, root: Path):
        repo = root / "repo"
        base = _init_repo(repo)
        cfg = Config(
            repository="example/demo",
            allowed_actors=("local-user",),
            workers=1,
            executor_mode="simulation",
            workspace_mode="isolated",
            managed_workspace_root=str(root / "managed"),
            mandate_permissions=("simulation.execute",),
            artifact_store_dir=str(root / "artifacts"),
            step_delay=0,
        )
        state = root / "state"
        app = Application(state, cfg)
        self.addCleanup(app.close)
        project = ProjectService(app.store, cfg, state).register_project(
            project_id="projChain", repository="example/demo", owner="local-user", source="manual",
            display_name="Chain", root_ref=str(repo),
        )
        return app, cfg, repo, base, project

    def _event(self, ext_id: str, text: str, project_id: str, thread_key: str, **extra):
        ev = {
            "source": "manual", "external_id": ext_id, "repository": "example/demo",
            "actor": "local-user", "kind": "comment", "text": text,
            "addressed": True, "thread_key": thread_key, "project_id": project_id,
        }
        ev.update(extra)
        return ev

    def _runner(self, root: Path) -> ConfiguredProcessExecutor:
        runner = object.__new__(ConfiguredProcessExecutor)
        runner.git = "git"
        runner.snapshot_store = WorkspaceSnapshotStore(root / "snapshots")
        return runner

    def _plan_for_event(self, app: Application, external_id: str) -> dict:
        with app.store.tx(write=False) as db:
            row = db.execute(
                "SELECT v.plan_json FROM evaluations v JOIN events e ON e.id=v.trigger_id WHERE e.external_id=?",
                (external_id,),
            ).fetchone()
        return json.loads(row["plan_json"]) if row and row["plan_json"] else {}

    def _tamper_plan(self, app: Application, external_id: str, mutate) -> None:
        with app.store.tx() as db:
            row = db.execute(
                "SELECT v.id, v.plan_json FROM evaluations v JOIN events e ON e.id=v.trigger_id WHERE e.external_id=?",
                (external_id,),
            ).fetchone()
            plan = json.loads(row["plan_json"])
            mutate(plan)
            db.execute("UPDATE evaluations SET plan_json=? WHERE id=?",
                       (json.dumps(plan, ensure_ascii=False), row["id"]))

    def test_approved_project_revision_uses_its_fixed_baseline_on_claim_and_retry(self):
        from super_agent.application.engine import Engine
        from super_agent.infrastructure.sqlite_store import Store
        from tests.test_execution_book import StubPlanner, proposal, v2_config

        for changed in (True, False):
            with self.subTest(changed_baseline=changed):
                root = self._temp()
                source = root / "source"
                source.mkdir()
                (source / "app.txt").write_text("start", encoding="utf-8")
                state = root / "state"
                state.mkdir()
                cfg = v2_config(workspace_root=str(root / "workers"), workspace_mode="isolated")
                store = Store(state / "state.sqlite")
                self.addCleanup(store.close)
                store.local_state_dir = state
                project = ProjectService(store, cfg, state).register_local_project(
                    repository=cfg.repository, owner="local-user", source="manual",
                    display_name="Example", root_ref=str(source))
                engine = Engine(store, cfg)
                engine.router.planner = StubPlanner([proposal(), proposal()])
                runner = self._runner(root)

                def approve(key, request):
                    event = self._event(key, request, project["id"], "web:revise")
                    draft = engine.receive(event)
                    report = store.thread(draft["thread_id"])["events"][-1]["requirement_report"]
                    return engine.receive(dict(event, external_id=key + "-ok", text="确认需求 " + report["label"]))

                first = approve("first", "实现网页消息发送")
                original = engine.claim()
                tree, branch = runner._prepare_worktree(original, root / "first")
                (tree / "app.txt").write_text("prior delivery", encoding="utf-8")
                snap = runner.snapshot_store.capture(
                    tree, "git", ticket_id=original["id"], attempt=1, project_id=project["id"],
                    binding_version=original["binding_version"], base_commit=original["base_commit"])
                result = dict(worktree=str(tree), branch=branch, changed_files=["app.txt"],
                              snapshot_id=snap["snapshot_id"], snapshot_sha256=snap["sha256"])
                engine.finish_managed(first["task_id"], "ready_for_review", result=json.dumps(result))
                if changed:
                    (source / "app.txt").write_text("updated locally", encoding="utf-8")
                expected = (source / "app.txt").read_bytes()
                revision = approve("revision", "加入发送后继续输入功能")
                self.assertEqual(revision["decision"], "reopened")
                self.assertEqual(first["thread_id"], revision["thread_id"])
                self.assertEqual(store.thread(first["thread_id"])["thread"]["last_snapshot_id"], snap["snapshot_id"])
                (source / "app.txt").write_text("after approval", encoding="utf-8")
                for attempt in (1, 2):
                    claimed = engine.claim()
                    self.assertEqual(claimed["id"], revision["task_id"])
                    self.assertEqual(claimed["attempt"], attempt)
                    self.assertEqual(original["base_commit"] != claimed["base_commit"], changed)
                    self.assertFalse(claimed["resume_required"])
                    checkout, _ = runner._prepare_worktree(claimed, root / f"revision-{attempt}")
                    self.assertEqual((checkout / "app.txt").read_bytes(), expected)
                    for field in ("previous_branch", "previous_worktree", "previous_snapshot_id"):
                        self.assertIsNone(claimed[field])
                    if attempt == 1:
                        engine.finish_managed(claimed["id"], "failed", error="test retry")
                        engine.retry(claimed["id"])

    def test_w2_router_dispatcher_chain_a_to_b_and_b_checkpoint_switch(self):
        root = self._temp()
        app, cfg, repo, base, project = self._setup(root)
        runner = self._runner(root)

        created_a = app.engine.receive(self._event("chain-a", "开发功能A", project["id"], "web:a"))
        self.assertEqual(created_a["decision"], "accepted")
        task_a = app.engine.claim(worker_id="w1")
        self.assertEqual(task_a["id"], created_a["task_id"])
        self.assertEqual(task_a["base_commit"], base)
        self.assertEqual(task_a["workspace_binding"]["binding_version"], project["binding_version"])

        tree_a, branch_a = runner._prepare_worktree(task_a, root / "wsA")
        (tree_a / "README.md").write_text("A_CHANGE\n", encoding="utf-8")
        (tree_a / "a_only.txt").write_text("from A", encoding="utf-8")
        snap_a = runner.snapshot_store.capture(
            tree_a, "git", ticket_id=task_a["id"], attempt=1,
            project_id=project["id"], binding_version=project["binding_version"], base_commit=base,
        )
        self.assertIsNotNone(snap_a)
        result_a = {
            "changed_files": ["README.md", "a_only.txt"],
            "worktree": str(tree_a), "branch": branch_a,
            "snapshot_id": snap_a["snapshot_id"], "snapshot_sha256": snap_a["sha256"],
        }
        self.assertEqual(app.engine.finish_managed(task_a["id"], "blocked", result=json.dumps(result_a)), "blocked")
        # Simulate loss of A's local worktree: only the shared snapshot survives.
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree_a)],
                       check=True, capture_output=True)
        self.assertFalse(tree_a.exists())

        # Router selects authorized source A and records an immutable authorization reference.
        created_b = app.engine.receive(
            self._event("chain-b", "继续 开发功能A", project["id"], "web:a")
        )
        self.assertEqual(created_b["decision"], "reopened")
        self.assertIsNotNone(created_b["task_id"])
        self.assertNotEqual(created_b["task_id"], task_a["id"])
        plan_b = self._plan_for_event(app, "chain-b")
        self.assertEqual(plan_b["resume_source"], task_a["id"])
        auth = plan_b["resume_authorization"]
        self.assertEqual(auth["source_task_id"], task_a["id"])
        self.assertEqual(auth["project_id"], project["id"])
        self.assertEqual(auth["binding_version"], project["binding_version"])
        self.assertEqual(auth["base_commit"], base)
        self.assertEqual(auth["snapshot_id"], snap_a["snapshot_id"])
        self.assertEqual(auth["snapshot_sha256"], snap_a["sha256"])

        task_b = app.engine.claim(worker_id="w2")
        self.assertEqual(task_b["id"], created_b["task_id"])
        self.assertEqual(task_b["resume_source"], task_a["id"])
        self.assertEqual(task_b["previous_snapshot_id"], snap_a["snapshot_id"])
        self.assertEqual(task_b["previous_snapshot_digest"], snap_a["sha256"])
        self.assertEqual(task_b["base_commit"], base)

        # A tampered snapshot manifest blocks restore before model/tool start and leaves no worktree.
        manifest = runner.snapshot_store.root_dir / f"{snap_a['snapshot_id']}.json"
        original_manifest = manifest.read_text(encoding="utf-8")
        data = json.loads(original_manifest)
        data["files"]["README.md"] = "VEFNUQU1QRVJFRA=="
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(Exception):
            runner._prepare_worktree(task_b, root / "wsB-failed")
        self.assertFalse((root / "wsB-failed" / "repo").exists())
        manifest.write_text(original_manifest, encoding="utf-8")

        # With A's worktree gone, B restores every file solely from A's authorized snapshot.
        tree_b, branch_b = runner._prepare_worktree(task_b, root / "wsB")
        self.assertTrue(branch_b.startswith(f"sa/{task_b['id'][:12]}-"))
        self.assertEqual(subprocess.run(["git", "-C", str(tree_b), "rev-parse", "HEAD"],
                                        check=True, capture_output=True, text=True).stdout.strip(), base)
        self.assertEqual((tree_b / "README.md").read_text(encoding="utf-8"), "A_CHANGE\n")
        self.assertEqual((tree_b / "a_only.txt").read_text(encoding="utf-8"), "from A")

        # B produces its own checkpoint. Even though B's original plan still points to A,
        # re-claiming B with a queued checkpoint switches the source identity back to B.
        (tree_b / "README.md").write_text("B_CHANGE\n", encoding="utf-8")
        (tree_b / "b_only.txt").write_text("from B", encoding="utf-8")
        snap_b = runner.snapshot_store.capture(
            tree_b, "git", ticket_id=task_b["id"], attempt=task_b["attempt"],
            project_id=project["id"], binding_version=project["binding_version"], base_commit=base,
        )
        self.assertIsNotNone(snap_b)
        result_b = {
            "changed_files": ["README.md", "a_only.txt", "b_only.txt"],
            "worktree": str(tree_b), "branch": branch_b,
            "snapshot_id": snap_b["snapshot_id"], "snapshot_sha256": snap_b["sha256"],
        }
        app.engine.finish_managed(task_b["id"], "blocked", result=json.dumps(result_b))
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree_b)],
                       check=True, capture_output=True)
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET status='queued' WHERE id=?", (task_b["id"],))
            db.execute("UPDATE tickets SET status='queued' WHERE id=?", (task_b["id"],))
            db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) VALUES(?,?,?,?)",
                       (task_b["id"], "queued", 0, 0))
        reclaimed = app.engine.claim(worker_id="w3")
        self.assertEqual(reclaimed["id"], task_b["id"])
        self.assertEqual(reclaimed["resume_source"], task_b["id"])
        self.assertEqual(reclaimed["previous_snapshot_id"], snap_b["snapshot_id"])
        self.assertEqual(reclaimed["previous_snapshot_digest"], snap_b["sha256"])
        self.assertEqual(reclaimed["base_commit"], base)

        tree_b2, _ = runner._prepare_worktree(reclaimed, root / "wsB2")
        self.assertEqual((tree_b2 / "README.md").read_text(encoding="utf-8"), "B_CHANGE\n")
        self.assertEqual((tree_b2 / "b_only.txt").read_text(encoding="utf-8"), "from B")
        self.assertEqual((tree_b2 / "a_only.txt").read_text(encoding="utf-8"), "from A")

    def test_w2_claim_blocks_unauthorized_forged_replaced_revoked_and_rebound_sources(self):
        root = self._temp()
        app, cfg, repo, base, project = self._setup(root)
        ProjectService(app.store, cfg, root / "state")

        # Another project/task used for cross-project forgery attempts.
        other_repo = root / "other-repo"
        _init_repo(other_repo, "OTHER")
        other_project = ProjectService(app.store, cfg, root / "state").register_project(
            project_id="projOther", repository="example/demo", owner="local-user", source="manual",
            display_name="Other", root_ref=str(other_repo),
        )
        other_created = app.engine.receive(
            self._event("sec-other", "开发其他功能", other_project["id"], "web:other")
        )
        other_task = app.engine.claim(worker_id="w-other")
        self.assertEqual(other_task["id"], other_created["task_id"])
        app.engine.finish_managed(other_task["id"], "blocked", result=json.dumps(
            {"snapshot_id": "snap-other", "snapshot_sha256": "e" * 64, "changed_files": ["x.txt"]}))

        def fresh_source(tag: str) -> dict:
            created = app.engine.receive(
                self._event(f"src-{tag}", f"开发任务{tag}", project["id"], f"web:{tag}")
            )
            self.assertEqual(created["decision"], "accepted", created)
            task = app.engine.claim(worker_id="w-src")
            self.assertEqual(task["id"], created["task_id"])
            app.engine.finish_managed(task["id"], "blocked", result=json.dumps(
                {"snapshot_id": f"snap-{tag}", "snapshot_sha256": "d" * 64, "changed_files": ["x.txt"]}))
            return task

        def make_b(tag: str, source: dict) -> str:
            res = app.engine.receive(
                self._event(f"b-{tag}", f"继续 开发任务{tag}", project["id"], f"web:{tag}")
            )
            self.assertEqual(res["decision"], "reopened", res)
            self.assertIsNotNone(res["task_id"])
            self.assertNotEqual(res["task_id"], source["id"])
            return res["task_id"]

        def assert_blocked_row(task_id: str, expected: str):
            claimed = app.engine.claim(worker_id="w-sec")
            if claimed is not None:
                self.fail(f"claim unexpectedly succeeded for {task_id}: {claimed.get('id')}")
            with app.store.tx(write=False) as db:
                row = db.execute("SELECT status, error FROM tasks WHERE id=?", (task_id,)).fetchone()
                self.assertEqual(row["status"], "blocked", (task_id, expected, row["error"]))
                self.assertIn(expected, row["error"])
                assignment = db.execute(
                    "SELECT status FROM assignments WHERE ticket_id=? ORDER BY started_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                self.assertEqual(assignment["status"], "failed")
                subs = db.execute(
                    "SELECT status FROM subscriptions WHERE assignment_id IN "
                    "(SELECT id FROM assignments WHERE ticket_id=?)", (task_id,),
                ).fetchall()
                self.assertTrue(all(s["status"] == "closed" for s in subs))

        def assert_blocked(tag: str, expected: str, mutate):
            source = fresh_source(tag)
            task_id = make_b(tag, source)
            self._tamper_plan(app, f"b-{tag}", mutate)
            assert_blocked_row(task_id, expected)
            return source

        # 1. Missing authorization record.
        assert_blocked("1", "resume_authorization_missing",
                       lambda p: p.pop("resume_authorization", None))
        # 2. Forged source task ID inside authorization.
        assert_blocked("2", "resume_authorization_mismatch",
                       lambda p: p["resume_authorization"].update({"source_task_id": other_task["id"]}))
        # 3. Cross-project source substituted in plan and authorization.
        assert_blocked("3", "resume_source_project_mismatch",
                       lambda p: (p.update({"resume_source": other_task["id"]}),
                                  p["resume_authorization"].update({"source_task_id": other_task["id"]})))
        # 4. Source snapshot replaced after authorization (content drift).
        assert_blocked("4", "resume_source_snapshot_changed",
                       lambda p: p["resume_authorization"].update({"snapshot_sha256": "0" * 64}))
        # 5. Source ticket binding version no longer matches the project version at claim time.
        source5 = fresh_source("5")
        b5 = make_b("5", source5)
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET binding_version=? WHERE id=?",
                       (project["binding_version"] + 7, source5["id"]))
        assert_blocked_row(b5, "resume_source_binding_version_mismatch")
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET binding_version=? WHERE id=?",
                       (project["binding_version"], source5["id"]))

        # 6. Project access revoked: project binding check rejects before dispatch.
        source6 = fresh_source("6")
        b6 = make_b("6", source6)
        with app.store.tx() as db:
            db.execute("DELETE FROM project_access WHERE project_id=? AND principal=?",
                       (project["id"], "local-user"))
        self.assertIsNone(app.engine.claim(worker_id="w-sec"))
        with app.store.tx(write=False) as db:
            row = db.execute("SELECT status, error FROM tasks WHERE id=?", (b6,)).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("project_access_revoked", row["error"])
        with app.store.tx() as db:
            db.execute("INSERT INTO project_access(project_id,principal,source,role,version,created_at) "
                       "VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,principal,source) DO NOTHING",
                       (project["id"], "local-user", "manual", "owner", 1, "2026-12-18T00:00:00"))

        # 7. Project rebinding (re-register bumps binding_version) blocks an already approved ticket.
        source7 = fresh_source("7")
        b7 = make_b("7", source7)
        ProjectService(app.store, cfg, root / "state").register_project(
            project_id=project["id"], repository="example/demo", owner="local-user", source="manual",
            display_name="Chain rebound", root_ref=str(repo),
        )
        self.assertIsNone(app.engine.claim(worker_id="w-sec"))
        with app.store.tx(write=False) as db:
            row = db.execute("SELECT status, error FROM tasks WHERE id=?", (b7,)).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("project_binding_version_mismatch", row["error"])

    def test_w2_delivery_previous_rejects_source_replaced_after_authorization(self):
        root = self._temp()
        app, cfg, repo, base, project = self._setup(root)
        created = app.engine.receive(self._event("dlv-a", "开发交付A", project["id"], "web:dlv"))
        self.assertEqual(created["decision"], "accepted")
        task_a = app.engine.claim(worker_id="w1")
        self.assertEqual(app.engine.finish_managed(task_a["id"], "blocked", result=json.dumps(
            {"snapshot_id": "snap-d1", "snapshot_sha256": "c" * 64, "changed_files": ["x.txt"]})), "blocked")
        reopened = app.engine.receive(self._event("dlv-b", "继续 开发交付A", project["id"], "web:dlv"))
        self.assertEqual(reopened["decision"], "reopened")
        task_b = app.store.task(reopened["task_id"])["task"]
        # The source result changed after Router recorded the immutable authorization.
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET result=? WHERE id=?", (
                json.dumps({"snapshot_id": "snap-other", "snapshot_sha256": "c" * 64, "changed_files": ["x.txt"]}),
                task_a["id"],
            ))
        with self.assertRaises(Exception) as caught:
            app.delivery._previous(task_b)
        self.assertIn("无法验证上一轮来源", str(caught.exception))

    def test_w1_reparse_and_out_of_bounds_worktree_paths_are_rejected(self):
        root = self._temp()
        app, cfg, repo, base, project = self._setup(root)
        runner = self._runner(root)
        created = app.engine.receive(self._event("path-a", "开发路径校验", project["id"], "web:path"))
        task = app.engine.claim(worker_id="w1")
        tree, branch = runner._prepare_worktree(task, root / "wsOk")
        self.assertTrue(verified_linked_worktree(repo, tree, ticket_id=task["id"]) == branch)

        # Project main directory and nested paths are rejected.
        with self.assertRaises(WorkspaceBindingError) as caught:
            verified_linked_worktree(repo, repo, ticket_id=task["id"])
        self.assertIn("invalid task worktree path", str(caught.exception))
        nested = repo / "nested-dir"
        nested.mkdir()
        with self.assertRaises(WorkspaceBindingError) as caught:
            verified_linked_worktree(repo, nested, ticket_id=task["id"])
        self.assertIn("nested inside project repository", str(caught.exception))
        nested.rmdir()

        # Junction/symlink candidate and workspace are rejected by component checks.
        linked_candidate = root / "linked-worktree"
        _make_dir_link(linked_candidate, tree)
        with self.assertRaises(WorkspaceBindingError) as caught:
            verified_linked_worktree(repo, linked_candidate, ticket_id=task["id"])
        self.assertIn("symlink or junction", str(caught.exception))
        with self.assertRaises(WorkspaceBindingError) as caught:
            ensure_no_reparse_components(linked_candidate / "sub")
        self.assertIn("symlink or junction", str(caught.exception))
        with self.assertRaises(WorkspaceBindingError) as caught:
            runner._prepare_worktree(dict(task, reuse_existing_workspace=True), root / "linked-worktree" / ".." / "linked-worktree")
        self.assertIn("symlink or junction", str(caught.exception))

        # Workspace inside the project repository is rejected before creating any worktree.
        with self.assertRaises(WorkspaceBindingError) as caught:
            runner._prepare_worktree(dict(task, attempt=2, assignment_id="a2"), repo / "inside-ws")
        self.assertIn("cannot be inside project repository", str(caught.exception))
        self.assertFalse((repo / "inside-ws").exists())

        # Out-of-bounds relative workspace path is rejected.
        with self.assertRaises(WorkspaceBindingError):
            ensure_no_reparse_components(Path("relative-ws"))


if __name__ == "__main__":
    unittest.main()
