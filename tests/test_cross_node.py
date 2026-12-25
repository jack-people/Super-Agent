"""S6: cross-node dependency preflight (fail-closed, explainable)."""
from __future__ import annotations

import sqlite3
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.runtime.cross_node import cross_node_preflight, explain_preflight
from super_agent.runtime.worker_budget import BudgetExceeded, WorkerBudget
from super_agent.runtime.workers import Workers
from scripts import verify_cross_node


class CrossNodeTests(unittest.TestCase):
    def _config(self, **overrides):
        base = dict(
            executor_mode="direct_model", workspace_root="/tmp/workspace",
            evaluator_provider="openai_compatible", evaluator_endpoint="http://127.0.0.1:9/v1",
            evaluator_model="deepseek-v4-flash", executor_model="deepseek-v4-pro",
            evaluator_api_key_env="SA_TEST_UNUSED_KEY",
            context_management_enabled=True, context_session_log_enabled=True,
            context_restore_enabled=True, context_takeover_enabled=True,
        )
        base.update(overrides)
        return Config(**base)

    def _shared(self, root: Path, *, valid=True):
        state = root / "shared-state"
        state.mkdir(parents=True, exist_ok=True)
        artifacts = root / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        baseline = root / "repo"
        baseline.mkdir(parents=True, exist_ok=True)
        if valid:
            WorkerBudget(state / "worker-budget.sqlite", "fixture", self._config())
            subprocess.run(["git", "init", str(baseline)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(baseline), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit",
                            "--allow-empty", "-m", "baseline"], check=True, capture_output=True)
        else:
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
            with patch("super_agent.runtime.cross_node._ownership_source_ok",
                       return_value={"ok": True, "kind": "postgresql"}) as probe:
                result = cross_node_preflight(cfg, dsn="postgresql://db.invalid/sa")
            probe.assert_called_once_with("postgresql://db.invalid/sa")
            self.assertTrue(result["ok"], explain_preflight(result))
            self.assertEqual(result["status"], "ready")

    def test_each_missing_dependency_blocks_explainably(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            good = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                                artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            # No DSN: ownership source blocked.
            result = cross_node_preflight(good, dsn="")
            self.assertIn("ownership_source", result["blocked"])
            self.assertIn("no_shared_postgres_dsn", explain_preflight(result))
            # Missing ledger schema.
            (state / "worker-budget.sqlite").unlink()
            result = cross_node_preflight(good, dsn="invalid")
            self.assertIn("budget_ledger", result["blocked"])
            self.assertIn("unreachable", explain_preflight(result))
            # Relative state dir rejected (different nodes resolve differently).
            relative = self._config(cross_node_enabled=True, shared_state_dir="relative/state",
                                    artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            result = cross_node_preflight(relative, dsn="invalid")
            self.assertIn("shared_state", result["blocked"])
            self.assertIn("not_absolute", explain_preflight(result))

    def test_missing_artifact_store_is_blocked_until_created(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, _artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(root / "not-yet-created"),
                               workspace_root=str(baseline))
            result = cross_node_preflight(cfg, dsn="invalid")
            self.assertFalse(result["checks"]["artifact_snapshot_store"]["ok"])
            self.assertIn("artifact_snapshot_store", result["blocked"])

    def test_invalid_or_unreachable_ownership_source_is_blocked(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            state, artifacts, baseline = self._shared(Path(tmp))
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            for dsn in ("not-a-postgres-url", "postgresql://127.0.0.1:1/sa"):
                with self.subTest(dsn=dsn):
                    result = cross_node_preflight(cfg, dsn=dsn)
                    self.assertFalse(result["checks"]["ownership_source"]["ok"])
                    self.assertIn("ownership_source", result["blocked"])

    def test_non_git_baseline_and_wrong_ledger_schema_are_blocked(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            state, artifacts, baseline = self._shared(Path(tmp), valid=False)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            result = cross_node_preflight(cfg, dsn="not-a-postgres-url")
            self.assertFalse(result["checks"]["fixed_baseline"]["ok"])
            self.assertFalse(result["checks"]["budget_ledger"]["ok"])

    def test_runtime_rejects_cross_node_without_shared_postgres(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            node = root / "node"
            with self.assertRaisesRegex(UserError, "no_shared_postgres_dsn"):
                Application(node, cfg)
            self.assertFalse((node / "super-agent.sqlite").exists())

    def test_runtime_uses_shared_ledger_instead_of_node_private_root(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            node = root / "node"
            node.mkdir()
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            with patch("super_agent.runtime.cross_node._ownership_source_ok",
                       return_value={"ok": True, "kind": "postgresql"}):
                result = cross_node_preflight(cfg, runtime_root=node, dsn="postgresql://db.invalid/sa")
            self.assertTrue(result["ok"], explain_preflight(result))
            self.assertEqual(Path(result["checks"]["budget_ledger"]["path"]),
                             state / "worker-budget.sqlite")
            engine = SimpleNamespace(config=cfg, store=SimpleNamespace(backend="postgresql"))
            executor = Mock()
            Workers(engine, node / "workspaces", executor=executor)
            executor.set_budget_path.assert_called_once_with(state / "worker-budget.sqlite")
            engine.store.backend = "sqlite"
            with self.assertRaises(UserError):
                Workers(engine, node / "workspaces", executor=Mock())

    def test_worker_blocks_when_shared_artifact_path_disappears_after_startup(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            engine = Mock(config=cfg)
            engine.store.backend = "postgresql"
            engine.store.task.return_value = {"task": {
                "status": "running", "current_assignment_id": "current", "cancel_requested": 0,
            }}
            engine.store.tx = MagicMock()
            engine.store.tx.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = {
                "status": "running", "lease_until_ms": None, "worker_id": "direct", "cancel_requested": 0,
            }
            executor = Mock()
            workers = Workers(engine, root / "node" / "workspaces", executor=executor)
            artifacts.rename(root / "artifacts-offline")
            workers.execute({"id": "task", "attempt": 1, "assignment_id": "current"})
            self.assertEqual(engine.finish.call_args.args[:2], ("task", "blocked"))
            self.assertEqual(engine.finish.call_args.kwargs["assignment_id"], "current")
            self.assertIn("artifact_snapshot_store=unreachable", engine.finish.call_args.kwargs["error"])
            self.assertFalse((root / "node" / "workspaces").exists())

    def test_shared_budget_removal_never_recreates_an_empty_ledger(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            state, artifacts, baseline = self._shared(root)
            cfg = self._config(cross_node_enabled=True, shared_state_dir=str(state),
                               artifact_store_dir=str(artifacts), workspace_root=str(baseline))
            path = state / "worker-budget.sqlite"
            budget = WorkerBudget(path, "task", cfg)
            reservation = budget.reserve(100, 100)
            snapshot = budget.snapshot()
            original = path.with_name("ledger-offline.sqlite")
            path.rename(original)
            for operation in (
                    lambda: WorkerBudget(path, "task", cfg),
                    lambda: budget.reserve(100, 100),
                    lambda: budget.settle(reservation, {"prompt_tokens": 10, "completion_tokens": 5}),
                    budget.snapshot):
                with self.assertRaisesRegex(BudgetExceeded, "shared_budget_ledger_unavailable"):
                    operation()
                self.assertFalse(path.exists())
            original.rename(path)
            self.assertEqual(budget.snapshot(), snapshot)

    def test_cli_checks_both_distinct_runtime_roots(self):
        with TemporaryDirectory(prefix="sa-s6-") as tmp:
            root = Path(tmp)
            config_file = root / "config.json"
            config_file.write_text(json.dumps(asdict(self._config())), encoding="utf-8")
            good = {"ok": True, "status": "ready", "blocked": [], "checks": {}}
            bad = {"ok": False, "status": "blocked", "blocked": ["runtime_root"],
                   "checks": {"runtime_root": {"ok": False, "reason": "unreachable"}}}
            for a, b, a_result, expected in (
                    ("a", "b", bad, "node_a_preflight"),
                    ("a", "a", good, "distinct_runtime_roots")):
                with self.subTest(expected=expected):
                    args = ["verify_cross_node", "--config", str(config_file),
                            "--node-a-root", str(root / a), "--node-b-root", str(root / b)]
                    with patch("sys.argv", args), \
                            patch("scripts.verify_cross_node.cross_node_preflight",
                                  side_effect=[a_result, {**good, "checks": {}}]) as preflight, \
                            redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()):
                        self.assertEqual(verify_cross_node.main(), 2)
                    self.assertEqual(preflight.call_count, 2)
                    self.assertIn(expected, stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
