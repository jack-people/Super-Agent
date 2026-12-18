"""Stage B tests for idempotent dual-store migration and legacy dry-run inventory (T07, T25)."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.application.projects import ProjectService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.infrastructure.projects import inventory_legacy_data, migrate_legacy_data, migrate_projects


class ProjectMigrationTests(unittest.TestCase):
    def _temp(self) -> Path:
        temp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def test_t07_idempotent_double_migration_preserves_counts_and_constraints(self):
        root = self._temp()
        app = Application(root / "state", Config())
        self.addCleanup(app.close)

        with app.store.tx() as db:
            migrate_projects(db, "sqlite")
            migrate_projects(db, "sqlite")
            tables = {
                r["name"]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        for expected in ("projects", "project_access", "thread_bindings", "draft_index", "recovery_choices", "execution_bindings"):
            self.assertIn(expected, tables)

    def test_t25_legacy_mixed_threads_unknown_baseline_not_autobound_to_dev_repo(self):
        root = self._temp()
        cfg = Config(repository="example/demo", allowed_actors=("local-user",), workers=1)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)

        # Create legacy tasks without project_id.
        r1 = app.engine.receive({
            "source": "manual", "external_id": "leg-1", "repository": "example/demo",
            "actor": "local-user", "kind": "comment", "text": "实现旧任务1",
            "addressed": True, "thread_key": "web:legacy-1",
        })
        self.assertEqual(r1["decision"], "accepted")

        # Simulate legacy state by clearing thread_bindings.
        with app.store.tx() as db:
            db.execute("DELETE FROM thread_bindings")

        with app.store.tx(write=False) as db:
            inv = inventory_legacy_data(db)
        self.assertEqual(inv["tasks_missing_project"], 1)

        with app.store.tx() as db:
            dry = migrate_legacy_data(db, dry_run=True)
        self.assertEqual(dry["threads_marked_unresolved"], 1)
        self.assertEqual(dry["threads_bound"], 0)

        with app.store.tx() as db:
            applied = migrate_legacy_data(db, dry_run=False)
            self.assertEqual(applied["threads_marked_unresolved"], 1)
            tb = db.execute("SELECT * FROM thread_bindings WHERE thread_id=?", (r1["thread_id"],)).fetchone()
            self.assertEqual(tb["scope_status"], "legacy_unresolved")
            self.assertIsNone(tb["project_id"])
            # Second run is idempotent.
            second = migrate_legacy_data(db, dry_run=False)
            self.assertEqual(second["threads_marked_unresolved"], 0)
            self.assertEqual(second["threads_bound"], 0)

    def test_w3_empty_baseline_inventory_and_evidence_backfill(self):
        root = self._temp()
        cfg = Config(repository="example/demo", allowed_actors=("local-user",), workers=1)
        app = Application(root / "state", cfg)
        self.addCleanup(app.close)
        repo_dir = root / "repo"
        repo_dir.mkdir()
        proj = ProjectService(app.store, cfg, root / "state").register_project(
            project_id="projBase", repository="example/demo", owner="local-user", source="manual",
            display_name="Baseline", root_ref=str(repo_dir),
        )
        commit_a, commit_b, commit_c = "a" * 40, "b" * 40, "c" * 40
        stamp = "2026-12-18T00:00:00.000+00:00"
        with app.store.tx() as db:
            def add_task(tid: str, *, executed: bool = False, approval: str = "", exec_base: str = ""):
                event_id = f"ev-{tid}"
                db.execute(
                    "INSERT INTO events(id,source,external_id,repository,payload,decision,reason,task_id,created_at,project_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (event_id, "manual", event_id, "example/demo", "{}", "accepted", "test", tid, stamp, proj["id"]),
                )
                db.execute(
                    "INSERT INTO tasks(id,event_id,repository,actor,title,text,status,created_at,updated_at,project_id,binding_version,base_commit) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, event_id, "example/demo", "local-user", tid, "task " + tid, "blocked",
                     stamp, stamp, proj["id"], proj["binding_version"], ""),
                )
                thread_id = f"th-{tid}"
                db.execute(
                    "INSERT INTO threads(id,external_key,title,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (thread_id, f"web:{tid}", tid, "active", stamp, stamp),
                )
                db.execute(
                    "INSERT INTO tickets(id,thread_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (tid, thread_id, "blocked", stamp, stamp),
                )
                if approval:
                    db.execute(
                        "INSERT INTO evaluations(id,trigger_id,decision,reason,model,created_at,plan_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (f"eval-{tid}", event_id, "accepted", "test", "test-model", stamp,
                         json.dumps({"base_commit": approval, "project_id": proj["id"]})),
                    )
                if executed:
                    asg = f"asg-{tid}"
                    db.execute(
                        "INSERT INTO assignments(id,ticket_id,executor_type,worker_id,status,attempt_no,started_at,"
                        "heartbeat_at,progress_at,last_output_bytes,parent_conversation_id,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (asg, tid, "simulation", "w1", "failed", 1, stamp, stamp, stamp, 0, None, stamp),
                    )
                if exec_base:
                    db.execute(
                        "INSERT INTO execution_bindings(task_id,assignment_id,attempt,project_id,binding_version,"
                        "base_commit,workspace_ref,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (tid, f"asg-{tid}", 1, proj["id"], proj["binding_version"], exec_base, "", stamp),
                    )

            add_task("t-unexecuted")
            add_task("t-exec-evidence", executed=True, exec_base=commit_a)
            add_task("t-approval-evidence", approval=commit_b)
            add_task("t-conflict", approval=commit_a, exec_base=commit_b)
            add_task("t-manual")

            inv = inventory_legacy_data(db)
            self.assertEqual(inv["tasks_empty_base_project"], 5)
            self.assertEqual(inv["empty_base_with_evidence"], 2)
            self.assertEqual(inv["empty_base_conflict"], 1)
            self.assertEqual(inv["empty_base_without_evidence"], 2)
            self.assertEqual(inv["empty_base_executed"], 1)

            dry = migrate_legacy_data(db, dry_run=True, baseline_confirmations={"t-manual": commit_c})
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["baseline_backfilled"], 2)
            self.assertEqual(dry["baseline_confirmed"], 1)
            self.assertEqual(dry["baseline_conflicts"], 1)
            self.assertEqual(dry["baseline_pending"], 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) AS c FROM tasks WHERE base_commit='' AND project_id=?",
                           (proj["id"],)).fetchone()["c"], 5,
            )

            applied = migrate_legacy_data(db, dry_run=False, baseline_confirmations={"t-manual": commit_c})
            self.assertEqual(applied["baseline_backfilled"], 2)
            self.assertEqual(applied["baseline_confirmed"], 1)
            self.assertEqual(applied["baseline_conflicts"], 1)
            self.assertEqual(applied["baseline_pending"], 1)
            by_id = {r["task_id"]: r for r in applied["baseline_records"]}
            self.assertEqual(by_id["t-exec-evidence"]["source"], "execution_binding")
            self.assertEqual(by_id["t-approval-evidence"]["source"], "approval")
            self.assertEqual(by_id["t-manual"]["source"], "manual_confirmation")
            self.assertEqual(by_id["t-conflict"]["status"], "conflict")
            self.assertEqual(by_id["t-unexecuted"]["status"], "pending")
            bases = {
                r["id"]: r["base_commit"]
                for r in db.execute("SELECT id, base_commit FROM tasks WHERE project_id=?", (proj["id"],)).fetchall()
            }
            self.assertEqual(bases["t-exec-evidence"], commit_a)
            self.assertEqual(bases["t-approval-evidence"], commit_b)
            self.assertEqual(bases["t-manual"], commit_c)
            self.assertEqual(bases["t-conflict"], "")
            self.assertEqual(bases["t-unexecuted"], "")
            recorded = {
                r["task_id"]: (r["status"], r["source"], r["base_commit"])
                for r in db.execute("SELECT * FROM task_baseline_migrations").fetchall()
            }
            self.assertEqual(recorded["t-exec-evidence"], ("backfilled", "execution_binding", commit_a))
            self.assertEqual(recorded["t-conflict"][0], "conflict")
            self.assertEqual(recorded["t-unexecuted"][0], "pending")

            # Second run is idempotent and never overwrites a pinned baseline or guesses HEAD.
            second = migrate_legacy_data(db, dry_run=False, baseline_confirmations={"t-manual": commit_c})
            self.assertEqual(second["baseline_backfilled"], 0)
            self.assertEqual(second["baseline_confirmed"], 0)
            self.assertEqual(second["baseline_conflicts"], 1)
            self.assertEqual(second["baseline_pending"], 1)
            self.assertEqual(
                db.execute("SELECT base_commit FROM tasks WHERE id='t-exec-evidence'").fetchone()["base_commit"],
                commit_a,
            )
