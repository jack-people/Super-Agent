"""Routing contract shared by the standalone and nested project workflows."""
import importlib.util
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.ci_changes import (FEATURES, QUICK, ROOT, changed_paths, check_links,
                                imports_changed_module, main, plan, select)


class ChangeTests(unittest.TestCase):
    def test_routes_in_both_layouts(self):
        cases = [
            (["README.md", "docs/即时上下文.md"], {"docs"}),
            (["Pending.md", ".plan/notes.md"], set()),
            (["web/index.html", "tests/test_dashboard.cjs"], {"frontend", "related"}),
            (["docker/image", "compose.yaml", "Dockerfile"], {"docker"}),
            (["install.ps1", "install.sh"], {"install", "docker", "services", "related"}),
            (["super_agent/server.py"], {"frontend", "related"}),
            (["super_agent/web_api/dashboard.py"], {"frontend", "related"}),
            (["docs/internal-http-routes.md"], {"docs", "related"}),
            (["README.md", "web/index.html", "install.sh"],
             {"docs", "frontend", "install", "docker", "services", "related"}),
            (["web/index.html", "tests/test_worker.py"], {"frontend", "related"}),
            (["unknown.cfg"], {"fallback"}),
        ]
        for prefix in ("", "Super-Agent/"):
            for paths, expected in cases:
                with self.subTest(prefix=prefix, paths=paths):
                    self.assertEqual(select([prefix + p for p in paths], prefix)[0], expected)

    def test_private_repo_scope_and_workflow(self):
        self.assertEqual(select(["other/main.py"], "Super-Agent/")[0], set())
        for prefix in ("", "Super-Agent/"):
            self.assertEqual(select([".github/workflows/ci.yml"], prefix)[0], {"related"})
            self.assertEqual(select(None, prefix)[0], {"frontend", "fallback"})

    def test_only_schedule_and_dispatch_expand_the_full_matrix(self):
        for event in ("push", "pull_request"):
            for paths in (None, [], ["README.md"], [".github/workflows/ci.yml"], ["unknown.cfg"],
                          ["pyproject.toml"], ["tests/test_start_services.ps1"]):
                checks, _, matrix, related = plan(event, paths)
                scopes = [job["scope"] for job in matrix["include"]]
                self.assertEqual(scopes, ["quick", "services"] if "services" in checks else ["quick"])
                self.assertTrue(set(QUICK).isdisjoint(related))
                if "fallback" in checks:
                    self.assertIn("test_worker_controls", related)
        for event in ("schedule", "workflow_dispatch"):
            checks, _, matrix, related = plan(event, None)
            self.assertEqual(checks, {"install", "docker", "frontend", "services"})
            self.assertEqual(related, [])
            self.assertEqual({(job["scope"], job["os"], job["python"]) for job in matrix["include"]},
                             {("full", system, version) for system in ("ubuntu-latest", "windows-latest")
                              for version in ("3.10", "3.12")})

    def test_related_modules_are_scoped_existing_and_unique(self):
        for prefix in ("", "Super-Agent/"):
            for source in ("application/step_resume", "application/recheck", "application/dispatcher",
                           "runtime/direct_model_executor", "runtime/context/manager"):
                related = plan("push", [prefix + "super_agent/" + source + ".py"], prefix)[3]
                self.assertIn("test_step_continuation", related)
                self.assertIn("test_snapshot_recheck", related)
            names = ["web/index.html", "tests/test_delivery.py", "tests/test_limits.py",
                     "tests/test_moved_away.py", "super_agent/model_management.py"]
            checks, _, _, modules = plan("pull_request", [prefix + name for name in names], prefix)
            self.assertIn("frontend", checks)
            self.assertIn("test_model_management", modules)
            self.assertIn("test_direct_model_executor", modules)
            self.assertIn("test_sidebar_api", modules)
            self.assertEqual(modules.count("test_delivery"), 1)
            self.assertNotIn("test_limits", modules)
            self.assertNotIn("test_moved_away", modules)
            self.assertNotIn("test_p1_concurrency", modules)
        self.assertEqual(plan("push", ["tests/test_memory_stage3.py"])[3], ["test_memory_stage3"])
        self.assertEqual(plan("push", ["README.md"])[3], [])
        self.assertEqual(plan("push", ["docs/internal-http-routes.md"])[3], ["test_fastapi"])
        self.assertIn("test_fastapi", plan("push", ["super_agent/web_api/asgi.py"])[3])
        self.assertEqual(plan("push", ["other/feature.py"], "Super-Agent/")[3], [])

    def test_declared_modules_exist(self):
        declared = set(QUICK)
        for _, group in FEATURES:
            declared.update("test_" + name for name in group.split())
        self.assertFalse(declared - {p.stem for p in (ROOT / "tests").glob("test*.py")})

    def test_import_selection_does_not_execute_test_code(self):
        with TemporaryDirectory() as tmp:
            test = Path(tmp) / "test_feature.py"
            test.write_text("from a import b\nimport c as d\nraise RuntimeError\n", encoding="utf-8")
            for module in ("a", "a.b", "c"):
                self.assertTrue(imports_changed_module(test, {module}))
            self.assertFalse(imports_changed_module(test, {"z"}))

    def test_actions_output_is_json_and_cannot_inject_a_job(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "output"
            env = {"GITHUB_OUTPUT": str(path), "GITHUB_EVENT_NAME": "push"}
            names = ["tests/test_delivery.py", "tests/test_x\nmatrix=bad.py"]
            with patch("scripts.ci_changes.os.environ", env), patch("sys.argv", ["ci_changes.py"]), \
                    patch("scripts.ci_changes.git", return_value=b""), \
                    patch("scripts.ci_changes.changed_paths", return_value=names):
                self.assertEqual(main(), 0)
            data = dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())
            self.assertEqual(json.loads(data["matrix"])["include"][0]["scope"], "quick")
            self.assertEqual(json.loads(data["related"]), ["test_delivery"])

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
                    self.assertEqual(select(changed_paths())[0], {"docs", "fallback"})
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
