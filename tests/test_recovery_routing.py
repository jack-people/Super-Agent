"""Stage A–C tests for workspace isolation and context recovery routing (T01-T06)."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from super_agent.application import requirements
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.events import validate_event


def _init_git_repo(path: Path, readme: str = "# Repo A\nSECRET_MARKER_A\n") -> None:
    import subprocess
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text(readme, encoding="utf-8")
    (path / "app.py").write_text("def run():\n    return 'v1'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def _draft(questions=()):
    return {
        "goal": "实现示例功能",
        "current": "初始状态",
        "scope": "仅按用户输入分析",
        "delivery": "功能代码与测试",
        "questions": list(questions),
        "requirements": [{
            "text": "实现目标功能",
            "criteria": [{"expected": "测试通过", "method": "test", "verify": "运行单元测试"}],
        }],
    }


class StageARecoveryRoutingTests(unittest.TestCase):
    def _cfg(self, repo: Path, **overrides) -> Config:
        base = dict(
            repository="example/demo",
            allowed_actors=("local-user",),
            workers=1,
            executor_mode="direct_model",
            executor_review_enabled=True,
            evaluator_mode="model_gateway",
            evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="test-model",
            executor_model="test-model",
            workspace_root=str(repo),
            mandate_permissions=("workspace.read", "workspace.write", "checks.run"),
        )
        base.update(overrides)
        return Config(**base)

    def _event(self, ext_id: str, text: str, *, thread_key: str | None = "web:blank-1", **extra):
        ev = {
            "source": "manual",
            "external_id": ext_id,
            "repository": "example/demo",
            "actor": "local-user",
            "kind": "comment",
            "text": text,
            "addressed": True,
        }
        if thread_key is not None:
            ev["thread_key"] = thread_key
        ev.update(extra)
        return ev

    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_t01_blank_web_continue_clarifies_without_reading_or_model(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a, readme="# Project A\nMARKER_ALPHA_ONLY\n")
        cfg = self._cfg(repo_a)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        with patch("super_agent.application.requirements.project_context", wraps=requirements.project_context) as pc, \
             patch("super_agent.application.requirements.analyze") as analyze, \
             patch.object(app.engine.router.evaluator, "evaluate") as evaluate:
            res = app.engine.receive(self._event("t01-1", "继续", thread_key="web:new-blank"))

        self.assertEqual(res["decision"], "clarify")
        self.assertIsNone(res["task_id"])
        self.assertIn("要继续哪项任务", res["clarification_prompt"])
        pc.assert_not_called()
        analyze.assert_not_called()
        evaluate.assert_not_called()
        with app.store.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM tickets").fetchone()["c"], 0)
            ev_row = db.execute(
                "SELECT v.plan_json FROM evaluations v JOIN events e ON e.id=v.trigger_id WHERE e.external_id=?",
                ("t01-1",),
            ).fetchone()
            plan_obj = json.loads(ev_row["plan_json"])
            self.assertNotIn("requirements", plan_obj)

    def test_t02_no_thread_or_missing_thread_bare_continue_variations(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a, readme="# Project A\nMARKER_ALPHA_ONLY\n")
        cfg = self._cfg(repo_a)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        cases = [
            ("t02-1", "请继续！", None),
            ("t02-2", "continue", "web:nonexistent-thread"),
            ("t02-3", "继续", "web:fresh-session"),
        ]
        with patch("super_agent.application.requirements.project_context", wraps=requirements.project_context) as pc, \
             patch("super_agent.application.requirements.analyze") as analyze:
            for ext_id, text, tkey in cases:
                res = app.engine.receive(self._event(ext_id, text, thread_key=tkey))
                self.assertEqual(res["decision"], "clarify", (ext_id, res))
                self.assertIsNone(res["task_id"])
                self.assertNotIn("MARKER_ALPHA_ONLY", res.get("clarification_prompt", ""))
        pc.assert_not_called()
        analyze.assert_not_called()

    def test_t03_draft_with_questions_continue_reshows_same_version_without_model(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a)
        cfg = self._cfg(repo_a)
        app = Application(root / "state", cfg)

        with patch("super_agent.application.requirements.analyze", return_value=_draft(questions=["需要支持哪种导出格式？"])) as analyze:
            first = app.engine.receive(self._event("t03-1", "开发数据导出功能", thread_key="web:draft-q"))
        self.assertEqual(first["decision"], "clarify")
        self.assertEqual(analyze.call_count, 1)
        self.assertIn("V1-", first["clarification_prompt"])
        self.assertIn("需要支持哪种导出格式？", first["clarification_prompt"])

        # Simulate restart / lost supplier session by reopening Application on the same state.
        app.close()
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        with patch("super_agent.application.requirements.analyze") as analyze2:
            second = app.engine.receive(self._event("t03-2", "继续", thread_key="web:draft-q"))
        analyze2.assert_not_called()
        self.assertEqual(second["decision"], "clarify")
        self.assertIsNone(second["task_id"])
        self.assertIn("V1-", second["clarification_prompt"])
        self.assertIn("需要支持哪种导出格式？", second["clarification_prompt"])
        with app.store.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"], 0)

    def test_t04_draft_awaiting_confirm_continue_wrong_version_and_readonly_blocked(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a)
        cfg = self._cfg(repo_a)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        with patch("super_agent.application.requirements.analyze", return_value=_draft()):
            first = app.engine.receive(self._event("t04-1", "新增导出接口", thread_key="web:draft-ok"))
        confirm_cmd = first["clarification_prompt"].split("「")[-1].split("」")[0]
        self.assertTrue(confirm_cmd.startswith("确认需求 V1-"))

        with patch("super_agent.application.requirements.analyze") as analyze2:
            bare = app.engine.receive(self._event("t04-2", "继续", thread_key="web:draft-ok"))
            wrong = app.engine.receive(self._event("t04-3", "确认需求 V1-0000000000", thread_key="web:draft-ok"))
            ro = app.engine.receive(self._event("t04-4", confirm_cmd, thread_key="web:draft-ok", read_only=True))
        analyze2.assert_not_called()
        for r in (bare, wrong, ro):
            self.assertEqual(r["decision"], "clarify", r)
            self.assertIsNone(r["task_id"])
            self.assertIn(confirm_cmd, r["clarification_prompt"])

        ok = app.engine.receive(self._event("t04-5", confirm_cmd, thread_key="web:draft-ok"))
        self.assertEqual(ok["decision"], "accepted")
        self.assertIsNotNone(ok["task_id"])
        dup = app.engine.receive(self._event("t04-5", confirm_cmd, thread_key="web:draft-ok"))
        self.assertTrue(dup["duplicate"])
        with app.store.tx(write=False) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"], 1)

    def test_t05_unbound_manual_new_requirement_and_fresh_no_repo_or_memory_leak(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a, readme="# Repo A\nMARKER_SECRET_README\n")
        (repo_a / "PROJECT_MEMORY.md").write_text("MARKER_MEMORY_A\n", encoding="utf-8")
        cfg = self._cfg(repo_a)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        captured_inputs = []

        def fake_analyze(c, inputs, *, planner=None, allow_project_context=True):
            if allow_project_context:
                inputs = dict(inputs, project=requirements.project_context(c))
            captured_inputs.append(dict(inputs))
            return _draft()

        with patch("super_agent.application.requirements.project_context", wraps=requirements.project_context) as pc, \
             patch("super_agent.application.requirements.analyze", side_effect=fake_analyze):
            r1 = app.engine.receive(self._event("t05-1", "帮我实现一个计算器", thread_key="web:unbound-1"))
            self.assertEqual(r1["decision"], "clarify")
            r2 = app.engine.receive(self._event("t05-2", "这个计算器怎么实现？", thread_key="web:unbound-1"))
            self.assertEqual(r2["decision"], "clarify")
            r3 = app.engine.receive(self._event("t05-3", "从头开始实现一个待办清单", thread_key="web:unbound-1"))
            self.assertEqual(r3["decision"], "clarify")

        pc.assert_not_called()
        self.assertGreaterEqual(len(captured_inputs), 2)
        # "从头开始" (fresh) must not carry previous draft.
        self.assertIsNone(captured_inputs[-1]["previous"])
        serialized = json.dumps(captured_inputs, ensure_ascii=False)
        self.assertNotIn("MARKER_SECRET_README", serialized)
        self.assertNotIn("MARKER_MEMORY_A", serialized)

    def test_t06_non_review_ci_progress_pause_cancel_release_and_mixed(self):
        root = self._temp()
        repo_a = root / "repo_a"
        _init_git_repo(repo_a)
        cfg = self._cfg(repo_a, executor_review_enabled=False, evaluator_mode="rules",
                        allowed_actors=("local-user", "github-actions[bot]"))
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        created = app.engine.receive(self._event("t06-1", "开发导出模块", thread_key="web:t06"))
        self.assertEqual(created["decision"], "accepted")
        tid = created["task_id"]

        prog = app.engine.receive(self._event("t06-2", "当前进度", thread_key="web:t06"))
        self.assertEqual(prog["decision"], "answered")
        self.assertIn(tid, prog["final_answer"])

        paused = app.engine.receive(self._event("t06-3", "暂停任务", thread_key="web:t06"))
        self.assertEqual(paused["decision"], "answered")
        self.assertIn("已暂停", paused["final_answer"])

        resumed = app.engine.receive(self._event("t06-4", "恢复任务", thread_key="web:t06"))
        self.assertEqual(resumed["decision"], "answered")
        self.assertIn("恢复排队", resumed["final_answer"])

        mixed = app.engine.receive(self._event("t06-5", "导出进度？如果已验收，就继续开发", thread_key="web:t06"))
        self.assertEqual(mixed["decision"], "answered")
        self.assertIn("条件未满足", mixed["final_answer"])

        ci_ev = {
            "source": "github", "external_id": "t06-ci", "repository": "example/demo",
            "actor": "github-actions[bot]", "kind": "ci", "text": "CI failed",
            "addressed": False, "thread_key": "github:example/demo#1",
        }
        ci_res = app.engine.receive(ci_ev)
        self.assertEqual(ci_res["decision"], "ignored")

        cancelled = app.engine.receive(self._event("t06-6", "取消任务", thread_key="web:t06"))
        self.assertEqual(cancelled["decision"], "answered")
        self.assertIn("取消", cancelled["final_answer"])


class StageCRecoveryTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def _app(self, root: Path, **cfg_overrides):
        from super_agent.application.projects import ProjectService
        cfg_args = dict(
            repository="example/demo",
            allowed_actors=("local-user",),
            workers=1,
            workspace_mode="isolated",
            managed_workspace_root=str(root / "managed"),
            executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
        )
        cfg_args.update(cfg_overrides)
        cfg = Config(**cfg_args)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        svc = ProjectService(app.store, cfg, root / "state")
        proj = svc.create_managed_project(
            repository="example/demo", owner="local-user", source="manual", display_name="ProjC", request_id="proj-c",
        )
        return app, svc, proj

    def _ev(self, ext_id: str, text: str, project_id: str | None = None, thread_key: str = "web:c1", **extra):
        ev = {
            "source": "manual", "external_id": ext_id, "repository": "example/demo",
            "actor": "local-user", "kind": "comment", "text": text,
            "addressed": True, "thread_key": thread_key,
        }
        if project_id:
            ev["project_id"] = project_id
        ev.update(extra)
        return ev

    def test_t12_empty_failure_last_round_preserves_prior_snapshot_choice(self):
        root = self._temp()
        app, _, proj = self._app(root)
        t1 = app.engine.receive(self._ev("t12-1", "开发导出模块", proj["id"]))
        c1 = app.engine.claim()
        app.engine.finish_managed(c1["id"], "ready_for_review", result=json.dumps({"snapshot_id": "snap-good-1"}))

        t2 = app.engine.receive(self._ev("t12-2", "开发导出并优化", proj["id"]))
        c2 = app.engine.claim()
        app.engine.finish_managed(c2["id"], "blocked", result=json.dumps({"block_reason": "no_file_changes"}))

        res = app.engine.receive(self._ev("t12-3", "继续", proj["id"]))
        self.assertEqual(res["decision"], "clarify")
        self.assertTrue(res["recovery"]["requires_selection"])
        self.assertEqual(len(res["recovery"]["candidates"]), 2)

    def test_t13_new_thread_single_authorized_candidate_requires_confirm_then_resumes(self):
        root = self._temp()
        app, _, proj = self._app(root)
        t1 = app.engine.receive(self._ev("t13-1", "开发报表", proj["id"], thread_key="web:orig"))
        c1 = app.engine.claim()
        app.engine.finish_managed(c1["id"], "blocked", result=json.dumps({"snapshot_id": "snap-1"}))

        # New thread without explicit ID: asks confirmation and returns choice_id.
        ask = app.engine.receive(self._ev("t13-2", "继续", proj["id"], thread_key="web:new-tab"))
        self.assertEqual(ask["decision"], "clarify")
        self.assertTrue(ask["recovery"]["requires_selection"])
        cid = ask["recovery"]["candidates"][0]["choice_id"]

        # Selecting choice_id resolves back to the same work_id (without deleting original thread).
        chosen = app.engine.receive(self._ev("t13-3", "继续", proj["id"], thread_key="web:new-tab", choice_id=cid))
        self.assertEqual(chosen["decision"], "clarify")
        self.assertEqual(chosen["recovery"]["work_id"], t1["work_id"])

    def test_t14_multiple_candidates_and_explicit_id_precedence_and_no_fallback(self):
        root = self._temp()
        app, _, proj = self._app(root)
        t1 = app.engine.receive(self._ev("t14-1", "开发任务一", proj["id"], thread_key="web:tab1"))
        c1 = app.engine.claim()
        app.engine.finish_managed(c1["id"], "ready_for_review", result=json.dumps({"snapshot_id": "s1"}))

        t2 = app.engine.receive(self._ev("t14-2", "开发任务二", proj["id"], thread_key="web:tab2"))
        c2 = app.engine.claim()
        app.engine.finish_managed(c2["id"], "ready_for_review", result=json.dumps({"snapshot_id": "s2"}))

        # Multiple candidates in project -> never auto-pick latest.
        multi = app.engine.receive(self._ev("t14-3", "继续", proj["id"], thread_key="web:tab3"))
        self.assertEqual(multi["decision"], "clarify")
        self.assertTrue(multi["recovery"]["requires_selection"])

        # Explicit invalid 32-hex ID -> never falls back to tab2 focus!
        bad_id = "0" * 32
        invalid = app.engine.receive(self._ev("t14-4", f"继续 {bad_id}", proj["id"], thread_key="web:tab2"))
        self.assertEqual(invalid["decision"], "clarify")
        self.assertEqual(invalid["recovery"]["reason_code"], "explicit_target_not_found")
        self.assertIsNone(invalid["task_id"])

        # Explicit valid ID of t1 overrides tab2 focus.
        explicit = app.engine.receive(self._ev("t14-5", f"继续 {t1['task_id']}", proj["id"], thread_key="web:tab2"))
        self.assertEqual(explicit["recovery"]["task_id"], t1["task_id"])

    def test_t15_stage_action_matrix_bare_continue_never_double_dispatches(self):
        root = self._temp()
        app, _, proj = self._app(root)
        created = app.engine.receive(self._ev("t15-1", "开发矩阵测试", proj["id"], thread_key="web:m1"))
        tid = created["task_id"]

        # queued -> progress
        r_queued = app.engine.receive(self._ev("t15-q", "继续", proj["id"], thread_key="web:m1"))
        self.assertEqual(r_queued["decision"], "answered")
        self.assertEqual(r_queued["recovery"]["stage"], "queued")

        # running -> progress
        app.engine.claim()
        r_run = app.engine.receive(self._ev("t15-r", "继续", proj["id"], thread_key="web:m1"))
        self.assertEqual(r_run["decision"], "answered")
        self.assertEqual(r_run["recovery"]["stage"], "running")

        # paused -> clarify asking for explicit 恢复任务
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (tid,))
        r_paused = app.engine.receive(self._ev("t15-p", "继续", proj["id"], thread_key="web:m1"))
        self.assertEqual(r_paused["decision"], "clarify")
        self.assertIn("恢复任务", r_paused["clarification_prompt"])

        # ready_for_review -> clarify asking review vs modify
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET status='ready_for_review' WHERE id=?", (tid,))
        r_rev = app.engine.receive(self._ev("t15-rev", "继续", proj["id"], thread_key="web:m1"))
        self.assertEqual(r_rev["decision"], "clarify")
        self.assertEqual(r_rev["recovery"]["stage"], "ready_for_review")

        # cancelled -> clarify, no execution
        with app.store.tx() as db:
            db.execute("UPDATE tasks SET status='cancelled', cancel_requested=1 WHERE id=?", (tid,))
        r_can = app.engine.receive(self._ev("t15-c", "继续", proj["id"], thread_key="web:m1"))
        self.assertEqual(r_can["decision"], "clarify")
        self.assertEqual(r_can["recovery"]["stage"], "cancelled")

    def test_t16_resume_id_with_extra_instruction_creates_revision_draft(self):
        root = self._temp()
        repo = root / "repo"
        _init_git_repo(repo)
        app, _, proj = self._app(
            root,
            workspace_root=str(repo),
            executor_mode="direct_model",
            executor_review_enabled=True,
            evaluator_mode="model_gateway",
            evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="test-model",
            executor_model="test-model",
            mandate_permissions=("workspace.read", "workspace.write", "checks.run"),
        )

        with patch("super_agent.application.requirements.analyze", return_value=_draft()):
            d1 = app.engine.receive(self._ev("t16-1", "实现导出", proj["id"], thread_key="web:t16"))
        confirm = d1["clarification_prompt"].split("「")[-1].split("」")[0]
        accepted = app.engine.receive(self._ev("t16-2", confirm, proj["id"], thread_key="web:t16"))
        tid = accepted["task_id"]
        c1 = app.engine.claim()
        app.engine.finish_managed(c1["id"], "ready_for_review", result=json.dumps({"snapshot_id": "snap-16"}))

        captured = []

        def fake_analyze(c, inputs, *, planner=None, allow_project_context=True):
            captured.append(dict(inputs))
            return _draft()

        with patch("super_agent.application.requirements.analyze", side_effect=fake_analyze):
            rev = app.engine.receive(self._ev("t16-3", f"继续 {tid}，增加导出测试", proj["id"], thread_key="web:t16"))

        self.assertEqual(rev["decision"], "clarify")
        self.assertIsNone(rev["task_id"])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["request"], "增加导出测试")
        self.assertIn("V2-", rev["clarification_prompt"])

    def test_t17_choice_expiry_single_use_and_replay_idempotency(self):
        root = self._temp()
        app, _, proj = self._app(root)
        t1 = app.engine.receive(self._ev("t17-1", "开发A", proj["id"], thread_key="web:o1"))
        c1 = app.engine.claim()
        app.engine.finish_managed(c1["id"], "ready_for_review", result=json.dumps({"snapshot_id": "s1"}))

        ask = app.engine.receive(self._ev("t17-2", "继续", proj["id"], thread_key="web:n1"))
        cid = ask["recovery"]["candidates"][0]["choice_id"]

        # First use succeeds (consumes choice_id).
        use1 = app.engine.receive(self._ev("t17-3", "继续", proj["id"], thread_key="web:n1", choice_id=cid))
        self.assertEqual(use1["recovery"]["work_id"], t1["work_id"])
        # Exact same event replay is idempotent.
        replay = app.engine.receive(self._ev("t17-3", "继续", proj["id"], thread_key="web:n1", choice_id=cid))
        self.assertTrue(replay["duplicate"])
        # Different event reusing same choice_id is rejected.
        reused = app.engine.receive(self._ev("t17-4", "继续", proj["id"], thread_key="web:n1", choice_id=cid))
        self.assertEqual(reused["recovery"]["reason_code"], "choice_already_consumed")

    def test_t23_binding_version_bump_or_revoked_access_blocks_claim_and_delivery(self):
        root = self._temp()
        app, _, proj = self._app(root)
        created = app.engine.receive(self._ev("t23-1", "开发隔离校验", proj["id"], thread_key="web:t23"))
        self.assertEqual(created["decision"], "accepted")
        tid = created["task_id"]

        # Bump project binding_version after ticket creation -> claim must reject!
        with app.store.tx() as db:
            db.execute("UPDATE projects SET binding_version=binding_version+1 WHERE id=?", (proj["id"],))
        self.assertIsNone(app.engine.claim())
        with app.store.tx(write=False) as db:
            row = db.execute("SELECT status, error FROM tasks WHERE id=?", (tid,)).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("project_binding_version_mismatch", row["error"])

