import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_direct_model_executor as dm


class TimingTests(unittest.TestCase):
    def test_upload_barrier_pause_and_resume(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = dm.DirectModelExecutorTests()
            dm._init_git_repo(root / "repo")
            cfg = fixture._config(root / "repo", mandate_permissions=("workspace.read",))
            app = dm.Application(root / "state", cfg)
            sandbox = dm.LocalSandboxClient()
            executor = app.workers.executor
            executor.client = sandbox
            chat = dm.FakeChatClient([dm._reply_text("private payload")])
            executor.chat_client = chat
            traces = root / "traces"
            original = sandbox.upload_files
            try:
                tid = app.engine.receive(fixture.event())["task_id"]

                def upload(*args):
                    self.assertFalse(chat.requests)
                    app.engine.control(tid, "pause")
                    return original(*args)

                old = os.environ.get("SA_TIMING_DIR")
                os.environ["SA_TIMING_DIR"] = str(traces)
                try:
                    with patch.object(sandbox, "upload_files", upload):
                        app.workers.execute(app.engine.claim())
                    self.assertEqual(app.store.task(tid)["task"]["status"], "paused")
                    app.engine.control(tid, "resume")
                    app.workers.execute(app.engine.claim())
                finally:
                    if old is None:
                        del os.environ["SA_TIMING_DIR"]
                    else:
                        os.environ["SA_TIMING_DIR"] = old
                records = [path.read_text() for path in traces.glob("*.json")]
                self.assertEqual(len(records), 2)
                self.assertNotIn("private payload", str(records))
                self.assertNotIn(tid, str(records))
                self.assertEqual(len(sandbox.deleted_sandboxes), 2)
                self.assertEqual(app.store.task(tid)["task"]["status"], "ready_for_review")
                for record in records:
                    names = [e["event"] for e in json.loads(record)["events"]]
                    self.assertIn("sandbox_released", names)
                    if "model_request" in names:
                        self.assertLess(names.index("sandbox_ready"), names.index("model_request"))
            finally:
                app.close()
                sandbox.close()
