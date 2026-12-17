"""Check repository entry points after rearranging the source tree."""
import json
from pathlib import Path
import tempfile
import unittest

from super_agent.config import Config


ROOT = Path(__file__).resolve().parents[1]


class ProjectLayoutTests(unittest.TestCase):
    def test_templates_are_loadable_and_indexed(self):
        config = ROOT / "config"
        index = (config / "README.md").read_text(encoding="utf-8")
        for name in ("default.example.json", "executors/agy.json", "executors/opensandbox.json",
                     "executors/aider.json", "executors/deepseek-opensandbox.json",
                     "integrations/github.json", "integrations/feishu.json"):
            self.assertTrue((config / name).is_file(), name)
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        for path in config.rglob("*.json"):
            with self.subTest(template=path.name):
                self.assertIn("(" + path.relative_to(config).as_posix() + ")", index)
                values = json.loads(path.read_text(encoding="utf-8-sig"))
                if path.parent.name == "executors":
                    values["workspace_root"] = workspace.name
                cfg = Config(**values)
                if path.parent.name == "integrations" or path.name == "default.example.json":
                    self.assertEqual(cfg.executor_mode, "simulation")

    def test_backup_and_install_entry_points(self):
        for path in ("scripts/backup/backup-all.ps1", "scripts/backup/restore-postgres-test.ps1",
                     "scripts/backup/backup_sqlite.py", "scripts/runtime-python.ps1",
                     "install.ps1", "install.sh", "run.ps1"):
            self.assertTrue((ROOT / path).is_file(), path)
        self.assertFalse((ROOT / "run-postgres.ps1").exists())
        launcher = (ROOT / "run.ps1").read_text(encoding="utf-8")
        self.assertIn('[ValidateSet("postgres", "sqlite")][string]$Database = "postgres"', launcher)
        self.assertNotIn("Read-Host", launcher)
        self.assertIn("PGPASSWORD", launcher)
        self.assertIn(".env.local", launcher)
