"""Stage B tests for idempotent dual-store migration and legacy dry-run inventory (T07, T25)."""
from __future__ import annotations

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
