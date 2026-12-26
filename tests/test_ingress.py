"""Fast checks for the standalone API. The Docker drill also exercises the actual proxies."""
import asyncio
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from super_agent.bootstrap.api import ApiRuntime
from super_agent.infrastructure.traffic import operation
from super_agent.web_api.v1 import Boundary


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlap_and_disconnect_share_one_check_without_caching(self):
        runtime = Mock()
        runtime.config.http_max_streams = 1
        gate = Boundary(None, runtime, 8766)
        started, finish = asyncio.Event(), asyncio.Event()

        async def probe(_):
            started.set()
            await finish.wait()
            return {"ready": True}

        with patch("super_agent.web_api.v1.run_in_threadpool", side_effect=probe) as run:
            first = asyncio.create_task(gate.readiness())
            await asyncio.wait_for(started.wait(), 2)
            second = asyncio.create_task(gate.readiness())
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            finish.set()
            self.assertTrue((await second)["ready"])
            self.assertEqual(run.await_count, 1)
            await gate.readiness()
            self.assertEqual(run.await_count, 2)

    def test_drain_during_probe_and_replication_loss_remove_both_targets(self):
        with TemporaryDirectory() as folder:
            app = ApiRuntime.__new__(ApiRuntime)
            app.state_dir = Path(folder)
            marker = app.state_dir / "api.drain"
            app.config = Mock(inbox_max_pending=2)
            db = Mock(replication={"protected": True})
            db.execute.return_value.fetchone.return_value = {"n": 2}

            @contextmanager
            def transaction():
                yield db

            app.store = Mock(monitor_tx=transaction)
            with (patch("super_agent.bootstrap.api.check_schema") as schema,
                  patch("super_agent.bootstrap.api.available", return_value=True)):
                self.assertEqual(app.readiness(),
                                 dict(ready=False, readable=True, coordinator=True, pending=2))
                schema.side_effect = lambda _: marker.touch()
                unavailable = dict(ready=False, readable=False, coordinator=False, pending=None)
                self.assertEqual(app.readiness(), unavailable)
                marker.unlink()
                db.replication["protected"] = False
                self.assertEqual(app.readiness(), unavailable)
                self.assertFalse(marker.exists())
            self.assertEqual(operation("GET", "/health/read"), "probe")
