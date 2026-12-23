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

from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.server import make_server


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
    def test_register_local_git_project_and_list(self):
        repo = self.root / "local-repo"
        base = _init_repo(repo)
        status, created = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo), "display_name": "本地项目",
        })
        self.assertEqual(status, 201, created)
        self.assertEqual(created["kind"], "registered")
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

    def test_rejects_non_git_directory(self):
        plain = self.root / "plain-dir"
        plain.mkdir()
        status, body = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(plain),
        })
        self.assertEqual(status, 400)
        self.assertIn("Git", body["error"])

    def test_rejects_repository_subdirectory_and_missing_path(self):
        repo = self.root / "outer-repo"
        _init_repo(repo)
        nested = repo / "sub"
        nested.mkdir()
        status, body = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(nested),
        })
        self.assertEqual(status, 400)
        self.assertIn("根目录", body["error"])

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
        status, body = self._request("GET", "/api/fs/dirs?path=" + str(browse).replace("\\", "/"))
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
        repo = self.root / "local-repo"
        _init_repo(repo)
        status, _ = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo),
        }, token="")
        self.assertEqual(status, 401)
        status, _ = self._request("GET", "/api/fs/dirs?path=" + str(repo).replace("\\", "/"), token="")
        self.assertEqual(status, 401)
        status, body = self._request("GET", "/api/fs/dirs?path=" + str(repo).replace("\\", "/"))
        self.assertEqual(status, 200, body)
        status, created = self._request("POST", "/api/projects/register?actor=u1&source=manual", {
            "repository": "example/demo", "root_ref": str(repo),
        })
        self.assertEqual(status, 201, created)


if __name__ == "__main__":
    unittest.main()
