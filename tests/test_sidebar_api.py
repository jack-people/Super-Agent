"""Authenticated dashboard deletion against an isolated service."""
import json
import tempfile
import threading
import unittest
import uuid
from http.client import HTTPConnection
from pathlib import Path

from super_agent.bootstrap.application import Application
from super_agent.server import make_server


class SidebarApiTests(unittest.TestCase):
    def test_delete_requires_auth_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            app = Application(Path(folder), channels=[])
            token = uuid.uuid4().hex
            server = make_server(app, 0, token)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def request(body=None, auth=False):
                conn = HTTPConnection(*server.server_address, timeout=5)
                try:
                    if body is None:
                        conn.request("GET", "/api/sidebar")
                    else:
                        headers = {"Content-Type": "application/json"}
                        if auth:
                            headers["X-Super-Agent-Token"] = token
                        conn.request("POST", "/api/sidebar/delete", json.dumps(body), headers)
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            try:
                event = dict(source="manual", actor="local-user", repository="example/demo", kind="issue",
                             external_id="demo", thread_key="web:delete", text="请说明", addressed=True)
                tid = app.engine.receive(event)["thread_id"]
                item = {"kind": "thread", "id": tid}
                self.assertEqual(request(item)[0], 401)
                self.assertEqual(request()[1]["threads"][0]["id"], tid)
                self.assertEqual(request(dict(item, kind="bad"), True)[0], 400)
                self.assertEqual(request(dict(item, id="missing"), True)[0], 404)
                self.assertEqual(request(item, True)[0], 200)
                self.assertEqual(request()[1]["threads"], [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                app.close()
            reopened = Application(Path(folder), channels=[])
            try:
                self.assertEqual(reopened.store.threads(sidebar=True), [])
                self.assertEqual(reopened.store.thread(tid)["thread"]["id"], tid)
            finally:
                reopened.close()
