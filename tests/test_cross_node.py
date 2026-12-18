"""S6: cross-node dependency preflight (fail-closed, explainable)."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from super_agent.config import Config
from super_agent.runtime.cross_node import cross_node_preflight, explain_preflight


class CrossNodeTests(unittest.TestCase):
    def _config(self, **overrides):
        base = dict(
            executor_mode="direct_model", workspace_root="/tmp/workspace",
            evaluator_provider="openai_compatible", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="deepseek-v4-flash", executor_model="deepseek-v4-pro",
            evaluator_api_key_env="SA_TEST_UNUSED_KEY",
        )
        base.update(overrides)
        return Config(**base)

    def _shared(self, root: Path):
        state = root / "shared-state"
        state.mkdir(parents=True, exist_ok=True)
        artifacts = root / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        baseline = root / "repo"
        baseline.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(state / "worker-budget.sqlite")
        try:
            con.execute("CREATE TABLE charges (id TEXT PRIMARY KEY, amount REAL NOT NULL)")
            con.commit()
        finally:
            con.close()
        return state, artifacts, baseline

    def test_disabled_by_default_with_clean_reason(self):
        result = cross_node_preflight(self._config())
        self.assertFalse(result["ok"])
        self.assertIn("cross_node_enabled", result["blocked"])
        self.assertIn("cross_node_disabled", explain_preflight(result))

    def test_all_shared_dependencies_present_is_ready(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            result = cross_node_preflight(cfg, dsn="postgresql://user:pw@db.internal/sa")
            self.assertTrue(result["ok"], explain_preflight(result))
            self.assertEqual(result["status"], "ready")

    def test_each_missing_dependency_blocks_explainably(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            good = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                                artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            # No DSN: ownership source blocked.
            result = cross_node_preflight(good)
            self.assertIn("ownership_source", result["blocked"])
            self.assertIn("no_shared_postgres_dsn", explain_preflight(result))
            # Missing ledger schema.
            (state / "worker-budget.sqlite").unlink()
            result = cross_node_preflight(good, dsn="postgresql://user:pw@db.internal/sa")
            self.assertIn("budget_ledger", result["blocked"])
            self.assertIn("unreachable", explain_preflight(result))
            # Relative state dir rejected (different nodes resolve differently).
            relative = self._config(cross_node_enabled=True, shared_state_dir="relative/state",
                                    artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            result = cross_node_preflight(relative, dsn="postgresql://user:pw@db.internal/sa")
            self.assertIn("shared_state", result["blocked"])
            self.assertIn("not_absolute", explain_preflight(result))

    def test_missing_artifact_store_is_blocked_until_created(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, _artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(root / "not-yet-created"),
                               workspace_root=str(baseline))
            result = cross_node_preflight(cfg, dsn="postgresql://user:pw@db.internal/sa")
            self.assertTrue(result["ok"], explain_preflight(result))
            self.assertEqual(result["checks"]["artifact_snapshot_store"]["reason"], "will_create")


if __name__ == "__main__":
    unittest.main()
