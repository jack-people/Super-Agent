"""Local directory project registration and directory browsing API tests.

Offline: synthetic temporary Git repositories only; no network or real model.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.server import make_server
from super_agent.runtime.workspace_binding import resolve_task_binding
from super_agent.application.projects import capture_local_baseline


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        check=True, capture_output=True, text=True,
    )


def _init_repo(repo: Path, filename: str = "README.md") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    (repo / filename).write_text("local project\n", encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class _ServerCase(unittest.TestCase):
    local_dashboard_access = True

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="super-agent-local-project-")
        self.root = Path(self.temporary.name)
        self.cfg = Config(
            repository="example/demo", allowed_actors=("u1",), workers=1,
            workspace_mode="isolated", executor_mode="simulation",
            managed_workspace_root=str(self.root / "managed"),
            local_dashboard_access=self.local_dashboard_access,
            mandate_permissions=("simulation.execute",),
        )
        self.app = Application(self.root / "state", self.cfg)
        self.server = make_server(self.app, 0, "test-token-0123456789")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.app.close()
        self.temporary.cleanup()

    def _request(self, method, path, body=None, token="test-token-0123456789"):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Super-Agent-Token"] = token
        payload = json.dumps(body).encode() if body is not None else None
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()


class LocalProjectApiTests(_ServerCase):
    def test_native_picker_and_cancel(self):
        for picked in (str(self.root / "本地 项目"), ""):
            with patch("super_agent.server.subprocess.run") as run:
                run.return_value.stdout = json.dumps(picked).encode()
                status, body = self._request("POST", "/api/fs/pick?actor=u1", {}, token="")
                self.assertEqual((status, body), (200, {"path": picked}))

    def test_local_tasks_use_private_baselines_without_touching_source(self):
        for staged in (False, True):
            repo = self.root / ("已有暂存" if staged else "普通 文件夹")
            repo.mkdir()
            (repo / "local.txt").write_text("example")
            (repo / ".env").write_text("ignored")
            (repo / ".gitignore").write_text("skip.txt\n")
            (repo / "skip.txt").write_text("ignored")
            if staged:
                _git(repo, "init")
                _git(repo, "add", "local.txt")
            status, body = self._request("POST", "/api/projects/register?actor=u1", {
                "root_ref": str(repo),
            })
            self.assertEqual(status, 201, body)
            receipt = self.app.engine.receive({
                "source": "manual", "external_id": body["id"], "repository": "example/demo",
                "actor": "u1", "kind": "comment", "text": "实现本地测试功能",
                "addressed": True, "thread_key": "web:" + body["id"], "project_id": body["id"],
            })
            self.assertEqual(receipt["decision"], "accepted", receipt)
            with self.app.store.tx(write=False) as db:
                task = dict(db.execute("SELECT * FROM tasks WHERE id=?", (receipt["task_id"],)).fetchone())
            bound = resolve_task_binding(task, self.app.store, self.cfg, persist=False)
            cache = Path(bound.repo_root)
            # Windows runners may expose TEMP through an 8.3 alias.
            self.assertEqual(cache.resolve(), (self.root / "state" / "local_baselines" / body["id"]).resolve())
            self.assertEqual(_git(cache, "remote").stdout, "")
            self.assertEqual(_git(cache, "ls-tree", "--name-only", bound.base_commit).stdout.splitlines(),
                             [".gitignore", "local.txt"])
            if staged:
                self.assertEqual(_git(repo, "ls-files").stdout.strip(), "local.txt")
                self.assertFalse(_git(repo, "branch").stdout)
            else:
                self.assertFalse((repo / ".git").exists())
            self.assertEqual((repo / "local.txt").read_text(), "example")

    def test_reject_protected_paths(self):
        for path in (self.root / "managed" / "test", self.root / "state" / "test"):
            path.mkdir(parents=True)
            status, body = self._request("POST", "/api/projects/register?actor=u1", {
                "root_ref": str(path),
            })
            self.assertEqual(status, 400, body)
            self.assertFalse((path / ".git").exists())

    def test_register_local_git_project_and_list(self):
        repo = self.root / "local-repo"
        base = _init_repo(repo)
        status, created = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo), "display_name": "本地项目",
        })
        self.assertEqual(status, 201, created)
        self.assertEqual(created["kind"], "local")
        self.assertEqual(created["status"], "active")
        self.assertEqual(created["display_name"], "本地项目")

        status, listed = self._request("GET", "/api/projects?actor=u1&source=manual&repository=example/demo")
        self.assertEqual(status, 200)
        ids = [p["id"] for p in listed["projects"]]
        self.assertIn(created["id"], ids)

        project = self.app.projects.get_project(created["id"], "u1", source="manual")
        self.assertEqual(Path(project["root_ref"]).resolve(), repo.resolve())
        self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), base)

    def test_display_name_defaults_to_directory_name(self):
        repo = self.root / "named-repo"
        _init_repo(repo)
        status, created = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo),
        })
        self.assertEqual(status, 201, created)
        self.assertEqual(created["display_name"], "named-repo")

    def test_accepts_non_git_directory(self):
        plain = self.root / "plain-dir"
        plain.mkdir()
        status, body = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(plain),
        })
        self.assertEqual(status, 201, body)
        self.assertEqual(list(plain.iterdir()), [])
        cache = self.root / "state" / "local_baselines" / body["id"]
        self.assertFalse(cache.exists())
        first = capture_local_baseline(plain, cache)
        (plain / "src").mkdir()
        (plain / "src" / "main.py").write_text("pass")
        second = capture_local_baseline(plain, cache)
        self.assertNotEqual(first, second)
        self.assertEqual(_git(cache, "show", second + ":src/main.py").stdout, "pass")
        self.assertEqual(_git(cache, "ls-tree", first).stdout, "")
        self.assertFalse((plain / ".git").exists())

    def test_local_checkout_preserves_bytes_despite_global_autocrlf(self):
        source = self.root / "plain"
        source.mkdir()
        cache = self.root / "cache"
        samples = {"lf.txt": b"a\nb\n", "crlf.txt": b"a\r\nb\r\n"}
        for name, content in samples.items():
            (source / name).write_bytes(content)
        global_config = self.root / "test.gitconfig"
        global_config.write_bytes(b"[core]\n    autocrlf = true\n")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=str(global_config), GIT_CONFIG_NOSYSTEM="1")
        for stage in ("new", "existing"):
            with self.subTest(cache=stage):
                if stage == "existing":
                    _git(cache, "config", "--local", "core.autocrlf", "true")
                base = capture_local_baseline(source, cache)
                checkout = self.root / stage
                subprocess.run(["git", "-C", str(cache), "worktree", "add", "--detach", str(checkout), base],
                               env=env, check=True, capture_output=True)
                for name, content in samples.items():
                    self.assertEqual((checkout / name).read_bytes(), content)
                    self.assertEqual((source / name).read_bytes(), content)
        self.assertFalse((source / ".git").exists())
        self.assertEqual(global_config.read_bytes(), b"[core]\n    autocrlf = true\n")

    def test_accepts_repository_subdirectory_and_rejects_missing_path(self):
        repo = self.root / "outer-repo"
        _init_repo(repo)
        nested = repo / "sub"
        nested.mkdir()
        status, body = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(nested),
        })
        self.assertEqual(status, 201, body)
        self.assertEqual(list(nested.iterdir()), [])

        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(self.root / "missing"),
        })
        self.assertEqual(status, 400)

        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": "relative/path",
        })
        self.assertEqual(status, 400)

    def test_rejects_duplicate_and_protected_directories(self):
        repo = self.root / "dup-repo"
        _init_repo(repo)
        payload = {"repository": "example/demo", "root_ref": str(repo)}
        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", payload)
        self.assertEqual(status, 201)
        status, body = self._request("POST", "/api/projects/register?actor=u1&source=manual", payload)
        self.assertEqual(status, 400)
        self.assertIn("已注册", body["error"])

        managed = self.root / "managed" / "inside"
        _init_repo(managed)
        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(managed),
        })
        self.assertEqual(status, 400)

    def test_browse_directories_lists_visible_subdirectories(self):
        browse = self.root / "browse"
        (browse / "zeta").mkdir(parents=True)
        (browse / "Alpha").mkdir()
        (browse / ".hidden").mkdir()
        (browse / "file.txt").write_text("x", encoding="utf-8")
        status, body = self._request("GET", "/api/fs/dirs?" + urlencode({"path": str(browse)}))
        self.assertEqual(status, 200, body)
        self.assertEqual([d["name"] for d in body["dirs"]], ["Alpha", "zeta"])
        self.assertEqual(Path(body["path"]).resolve(), browse.resolve())
        self.assertEqual(Path(body["parent"]).resolve(), browse.parent.resolve())
        self.assertTrue(body["roots"])

        status, _ = self._request("GET", "/api/fs/dirs?path=relative/path")
        self.assertEqual(status, 400)


class LocalProjectApiAuthTests(_ServerCase):
    local_dashboard_access = False

    def test_requires_authentication_without_local_dashboard(self):
        status, _ = self._request("POST", "/api/fs/pick", {}, token="")
        self.assertEqual(status, 401)
        repo = self.root / "local-repo"
        _init_repo(repo)
        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo),
        }, token="")
        self.assertEqual(status, 401)
        status, _ = self._request("GET", "/api/fs/dirs?" + urlencode({"path": str(repo)}), token="")
        self.assertEqual(status, 401)
        status, body = self._request("GET", "/api/fs/dirs?" + urlencode({"path": str(repo)}))
        self.assertEqual(status, 200, body)
        status, created = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo),
        })
        self.assertEqual(status, 201, created)


if __name__ == "__main__":
    unittest.main()
