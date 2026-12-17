"""Routing contract shared by the standalone and nested project workflows."""
import importlib.util
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.ci_changes import changed_paths, check_links, select


class ChangeTests(unittest.TestCase):
    def test_routes_in_both_layouts(self):
        cases = [
            (["README.md", "docs/即时上下文.md"], {"docs"}),
            (["Pending.md", ".plan/notes.md"], set()),
            (["web/index.html", "tests/test_dashboard.cjs"], {"frontend"}),
            (["docker/image", "compose.yaml", "Dockerfile"], {"docker"}),
            (["install.ps1", "install.sh"], {"install", "docker"}),
            (["super_agent/server.py"], {"full", "docker"}),
            (["README.md", "web/index.html", "install.sh"], {"docs", "frontend", "install", "docker"}),
            (["web/index.html", "tests/test_worker.py"], {"full", "docker"}),
            (["unknown.cfg"], {"full", "docker"}),
        ]
        for prefix in ("", "Super-Agent/"):
            for paths, expected in cases:
                with self.subTest(prefix=prefix, paths=paths):
                    self.assertEqual(select([prefix + p for p in paths], prefix)[0], expected)

    def test_private_repo_scope_and_workflow(self):
        self.assertEqual(select(["other/main.py"], "Super-Agent/")[0], set())
        for prefix in ("", "Super-Agent/"):
            self.assertEqual(select([".github/workflows/ci.yml"], prefix)[0], {"full", "docker"})
            self.assertEqual(select(None, prefix)[0], {"full", "docker"})

    def test_push_and_pr_history(self):
        with TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            # Restoring all of os.environ drops empty Git config values on Windows.
            with patch("scripts.ci_changes.os.environ", {"GITHUB_EVENT_PATH": str(event)}), patch("scripts.ci_changes.git") as git:
                event.write_text(json.dumps({"before": "0" * 40}))
                self.assertIsNone(changed_paths())
                git.return_value = b"old.py\0docs/new.md\0"
                for data in ({"before": "a" * 40}, {"pull_request": {"base": {"sha": "a" * 40}}}):
                    event.write_text(json.dumps(data))
                    self.assertEqual(select(changed_paths())[0], {"docs", "full", "docker"})
                    self.assertIn("a" * 40, git.call_args.args)
                    self.assertIn("--no-renames", git.call_args.args)
                git.side_effect = subprocess.CalledProcessError(128, "git")
                self.assertIsNone(changed_paths())

    @unittest.skipUnless(importlib.util.find_spec("markdown_it"), "requires Markdown link checks")
    def test_local_documents(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "使用说明.md").touch()
            (root / "README.md").write_text(
                "[guide](使用说明.md#示例) [web](https://example.org) [here](#topic)\n"
                "![missing](docs/image.png)\n\n~~~\n[example](not-a-file)\n~~~\n", encoding="utf-8")
            self.assertEqual(check_links(root, ["README.md", "removed.md"]), [("README.md", "docs/image.png")])
