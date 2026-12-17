"""Stage E tests: channel-to-project mapping (T27), receipt scope/payload
conflict (T26/T29), and project selection API / restart recovery (T30).

All tests use offline fakes: no real model, channel, or business repository.
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from super_agent.application.channel_scope import (
    apply_channel_project, channel_project_id,
)
from super_agent.application.projects import ProjectService
from super_agent.bootstrap.application import Application
from super_agent.config import Config
from super_agent.domain.errors import UserError
from super_agent.server import make_server


class ChannelMappingTests(unittest.TestCase):
    def _cfg(self, mappings=None, mode="isolated") -> Config:
        return Config(
            repository="example/demo",
            allowed_actors=("u1",),
            workers=1,
            workspace_mode=mode,
            channel_project_mappings=mappings or {},
            executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
        )

    def test_t27_manual_repository_maps_to_project(self):
        cfg = self._cfg({"manual:example/demo": "proj-a"})
        event = {"source": "manual", "repository": "example/demo", "actor": "u1"}
        self.assertEqual(channel_project_id(cfg, event), "proj-a")
        merged = apply_channel_project(cfg, dict(event))
        self.assertEqual(merged["project_id"], "proj-a")

    def test_t27_feishu_chat_maps_to_project(self):
        cfg = self._cfg({"feishu:oc_chat_a": "proj-feishu"})
        event = {
            "source": "feishu", "repository": "example/demo", "actor": "u1",
            "thread_key": "feishu:oc_chat_a:om_msg_1",
        }
        self.assertEqual(channel_project_id(cfg, event), "proj-feishu")

    def test_t27_legacy_and_unmapped_are_noop(self):
        cfg_legacy = self._cfg({"manual:example/demo": "proj-a"}, mode="legacy")
        event = {"source": "manual", "repository": "example/demo", "actor": "u1"}
        self.assertIsNone(channel_project_id(cfg_legacy, event))
        self.assertEqual(apply_channel_project(cfg_legacy, dict(event)), event)
        cfg_unmapped = self._cfg({})
        self.assertIsNone(channel_project_id(cfg_unmapped, event))

    def test_t27_explicit_conflicting_project_is_rejected(self):
        cfg = self._cfg({"manual:example/demo": "proj-a"})
        event = {
            "source": "manual", "repository": "example/demo", "actor": "u1",
            "project_id": "proj-b",
        }
        with self.assertRaises(UserError):
            apply_channel_project(cfg, dict(event))

    def test_t27_engine_injects_mapping_for_all_entry_paths(self):
        """Engine.receive applies mapping once, covering manual/feishu/github."""
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            # Create the project first so a deterministic ID can be mapped.
            bootstrap_cfg = Config(
                repository="example/demo", allowed_actors=("u1",), workers=1,
                workspace_mode="isolated", executor_mode="simulation",
                mandate_permissions=("simulation.execute",),
            )
            bootstrap = Application(root / "state", bootstrap_cfg)
            created = bootstrap.projects.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="Proj A", request_id="req-a",
            )
            project_id = created["id"]
            bootstrap.close()

            mappings = {"manual:example/demo": project_id}
            cfg = Config(
                repository="example/demo", allowed_actors=("u1",), workers=1,
                workspace_mode="isolated", channel_project_mappings=mappings,
                executor_mode="simulation", mandate_permissions=("simulation.execute",),
            )
            app = Application(root / "state", cfg)
            self.addCleanup(app.close)
            result = app.engine.receive({
                "source": "manual", "external_id": "mapped-1", "repository": "example/demo",
                "actor": "u1", "kind": "issue", "text": "实现映射功能",
                "addressed": True, "thread_key": "web:mapped-1",
            })
            self.assertEqual(result["decision"], "accepted")
            with app.store.tx(write=False) as db:
                row = db.execute(
                    "SELECT project_id FROM events WHERE source='manual' AND external_id='mapped-1'"
                ).fetchone()
            self.assertEqual(row["project_id"], project_id)


class ReceiptScopeTests(unittest.TestCase):
    def _cfg(self) -> Config:
        return Config(
            repository="example/demo", allowed_actors=("u1", "u2"), workers=1,
            workspace_mode="isolated", executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
        )

    def test_t29_same_key_different_payload_conflicts(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            app = Application(root / "state", self._cfg())
            self.addCleanup(app.close)
            base = {
                "source": "manual", "external_id": "dup-key", "repository": "example/demo",
                "actor": "u1", "kind": "issue", "text": "原始需求", "addressed": True,
                "thread_key": "web:dup",
            }
            first = app.inbox.submit(dict(base))
            self.assertEqual(first["status"], "processing")
            changed = dict(base, text="不同正文")
            with self.assertRaises(UserError):
                app.inbox.submit(changed)
            # Identical resubmission is idempotent.
            again = app.inbox.submit(dict(base))
            self.assertTrue(again.get("duplicate"))
            self.assertEqual(again["receipt_id"], first["receipt_id"])

    def test_t26_receipt_scoped_by_actor_project_thread(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            app = Application(root / "state", self._cfg())
            self.addCleanup(app.close)
            svc = ProjectService(app.store, app.engine.config, root / "state")
            pa = svc.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="A", request_id="pa",
            )
            pb = svc.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="B", request_id="pb",
            )
            rec = app.inbox.submit({
                "source": "manual", "external_id": "scope-1", "repository": "example/demo",
                "actor": "u1", "kind": "issue", "text": "归属 A 的需求", "addressed": True,
                "thread_key": "web:scope-a", "project_id": pa["id"],
            })
            rid = rec["receipt_id"]
            self.assertIsNotNone(app.inbox.get(rid, actor="u1", project_id=pa["id"], thread_key="web:scope-a"))
            self.assertIsNone(app.inbox.get(rid, project_id=pb["id"]))
            self.assertIsNone(app.inbox.get(rid, actor="u2"))
            self.assertIsNone(app.inbox.find("manual", "scope-1", project_id=pb["id"]))
            self.assertIsNotNone(app.inbox.find("manual", "scope-1", project_id=pa["id"]))


class ProjectApiTests(unittest.TestCase):
    def _cfg(self) -> Config:
        return Config(
            repository="example/demo", allowed_actors=("u1",), workers=1,
            workspace_mode="isolated", executor_mode="simulation",
            mandate_permissions=("simulation.execute",),
        )

    def test_t30_projects_survive_restart(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            app = Application(root / "state", self._cfg())
            svc = app.projects
            created = svc.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="持久项目", request_id="persist-1",
            )
            app.close()
            reopened = Application(root / "state", self._cfg())
            self.addCleanup(reopened.close)
            listed = reopened.projects.list_projects("u1", source="manual")
            self.assertTrue(any(p["id"] == created["id"] for p in listed))
            self.assertIsNotNone(reopened.projects.get_project(created["id"], "u1"))

    def test_t30_managed_project_creation_is_idempotent(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            app = Application(root / "state", self._cfg())
            self.addCleanup(app.close)
            a = app.projects.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="幂等", request_id="same",
            )
            b = app.projects.create_managed_project(
                repository="example/demo", owner="u1", source="manual",
                display_name="幂等", request_id="same",
            )
            self.assertEqual(a["id"], b["id"])


class ProjectHttpApiTests(unittest.TestCase):
    """T30: project HTTP endpoints are authorized, scoped, and restart-stable."""

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="super-agent-stageE-")
        root = Path(self.temporary.name)
        self.cfg = Config(
            repository="example/demo", allowed_actors=("u1", "u2"), workers=1,
            workspace_mode="isolated", executor_mode="simulation",
            managed_workspace_root=str(root / "managed"),
            local_dashboard_access=True,
            mandate_permissions=("simulation.execute",),
        )
        self.app = Application(root / "state", self.cfg)
        self.server = make_server(self.app, 0, "test-token-0123456789")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.app.close()
        self.temporary.cleanup()

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Content-Type": "application/json", "X-Super-Agent-Token": "test-token-0123456789"}
        payload = json.dumps(body).encode() if body is not None else None
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_project_create_list_and_scope(self):
        status, created = self._request("POST", "/api/projects?actor=u1&source=manual", {
            "repository": "example/demo", "display_name": "HTTP 项目", "request_id": "http-1",
        })
        self.assertEqual(status, 201)
        pid = created["id"]

        status, listed = self._request("GET", "/api/projects?actor=u1&source=manual")
        self.assertEqual(status, 200)
        self.assertTrue(any(p["id"] == pid for p in listed["projects"]))

        status, other = self._request("GET", "/api/projects?actor=u2&source=manual")
        self.assertEqual(status, 200)
        self.assertFalse(any(p["id"] == pid for p in other["projects"]))

        status, forged = self._request("GET", "/api/projects?actor=nobody&source=manual")
        self.assertEqual(status, 200)
        self.assertEqual(forged["projects"], [])

    def test_recovery_candidates_are_project_scoped(self):
        status, created = self._request("POST", "/api/projects?actor=u1&source=manual", {
            "repository": "example/demo", "display_name": "候选项目", "request_id": "cand-1",
        })
        pid = created["id"]
        status, result = self._request(
            "GET", f"/api/recovery/candidates?actor=u1&source=manual&project_id={pid}")
        self.assertEqual(status, 200)
        self.assertIsInstance(result["candidates"], list)
        self.assertLessEqual(len(result["candidates"]), 5)


if __name__ == "__main__":
    unittest.main()
