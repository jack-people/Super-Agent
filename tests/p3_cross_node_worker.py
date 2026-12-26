"""P3 worker fixture using ordinary cross-node Application and Worker wiring."""
from __future__ import annotations

from dataclasses import replace
import json
import io
import os
from pathlib import Path
import sys
import time
import zipfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import p2_a11_chain_worker as chain
import p2_interrupt_worker as fixture
import p2_long_task_worker as long_task

from super_agent.bootstrap.application import Application
from super_agent.infrastructure.execution_lease import Execution
from super_agent.runtime.shared_storage import read_report


def node_config(repo):
    return replace(long_task.long_config(repo, restore=True), runtime_role="worker",
                   executor_input_usd_per_million=1, executor_output_usd_per_million=2,
                   heartbeat_timeout=8, recovery_retry_base_seconds=0.2)


def before_crash(app, task_id, info):
    if os.environ.get("SUPER_AGENT_P3_PENDING") == "1":
        # Stop between reservation and transport. The test controls the client
        # so it can later supply positive evidence of non-dispatch.
        budget = app.ledger.worker(task_id, app.engine.config, provider="deepseek")
        info["not_sent"] = budget.reserve(100, 20)


def wait_for_recovery(app, task_id, *, restore):
    if restore:
        # Only the model and sandbox are scripted. Inspect the real database
        # deadline and let the production watchdog release both context leases.
        app.watchdog.dependency_probe = lambda category: app.store.check_database(2) is None
        deadline = time.monotonic() + 40
        while app.store.task(task_id)["task"]["status"] == "running":
            app.watchdog.inspect_once()
            if time.monotonic() > deadline:
                raise TimeoutError("watchdog did not release the expired assignment")
            time.sleep(0.1)
        assert app.store.task(task_id)["task"]["status"] == "queued"
        if os.environ.get("SUPER_AGENT_P3_PENDING") == "1":
            key = json.loads((app.state_dir.parents[1] / "ready.json").read_bytes())["not_sent"]
            owner = app.workers.identity(1)
            for status in ("pending", "unknown"):
                assert app.ledger.lookup(key)["status"] == status
                with Execution(app.store, owner, 8, app.workers._pulse).lifetime():
                    assert app.engine.claim(owner) is None
                assert len(app.store.assignments(task_id)) == 1
                if status == "pending":
                    app.ledger.reconcile(grace=0)
            app.ledger.resolve(key, operator="lab", evidence="fixture.no-send", not_sent=True)
            assert app.ledger.lookup(key)["status"] == "released"
    return task_id


def execute_managed(app, task_id):
    app.workers.start()
    try:
        deadline = time.monotonic() + 155
        while time.monotonic() < deadline:
            row = app.store.task(task_id)["task"]
            if row["status"] not in ("running", "queued"):
                if row["status"] != "ready_for_review":
                    raise RuntimeError(f"unexpected task state {row['status']}: {row['error']}")
                return
            time.sleep(0.2)
        raise TimeoutError("managed worker did not deliver")
    finally:
        app.workers.close()


def open_node(root: Path, restore: bool, *, reader=False, env=None):
    env = os.environ if env is None else env
    dsn = env["SUPER_AGENT_P3_TEST_DATABASE_URL"]
    if restore and (root / "node-a" / "wiring.json").exists():
        raise RuntimeError("node A private state is visible to node B")
    node = root / ("reader" if reader else "node-b" if restore else "node-a")
    shared = root / "shared"
    repo = shared / "repo"
    config = replace(node_config(repo),
                     postgres_budget_ledger_id=env["SUPER_AGENT_P3_LEDGER_ID"],
                     cross_node_enabled=True, shared_state_dir=str(shared),
                     shared_storage_id=env["SUPER_AGENT_P3_STORAGE_ID"],
                     artifact_store_dir=str(shared / "snapshots"))
    app = Application(node / "state", config, database_url=dsn)
    try:
        executor = app.workers.executor
        assert app.store.backend == "postgresql"
        assert app.ledger.postgres and app.ledger is executor.ledger
        assert not (shared / "worker-budget.sqlite").exists()
        assert app.outputs.root == shared / "out"
        sandbox = fixture.PersistentWorkspaceSandbox(node / "sandbox")
        old = executor.client
        executor.client = sandbox
        if hasattr(old, "close"):
            old.close()
        (node / "wiring.json").write_text(json.dumps({
            "backend": app.store.backend,
            "budget_path": executor.ledger.reference,
            "output_path": str(app.outputs.root),
            "state_dir": str(app.state_dir),
        }), encoding="utf-8")
        return app, sandbox, config
    except BaseException:
        app.close()
        raise


def read_delivery(root, task_id, env=None):
    """A fresh node can download and reconstruct the bundle without either worker volume."""
    app, _, config = open_node(root, True, reader=True, env=env)
    try:
        meta = json.loads(app.store.task(task_id)["task"]["result"])
        assert meta["snapshot_uri"] == "snapshot:" + meta["snapshot_id"]
        assert not meta.get("worktree")
        report = read_report(Path(config.artifact_store_dir), config.shared_storage_id,
                             meta["artifact"], meta["sha256"], task_id)
        assert report["snapshot_id"] == meta["snapshot_id"]
        digest = meta["snapshot_sha256"]
        package = app.delivery.handle(task_id, {"action": "zip", "digest": digest})
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            assert archive.read("app.py") == b"def run():\n    return 'v2'\n"
        path = Path(app.delivery.handle(task_id, {"action": "export", "digest": digest})["path"])
        assert (path / "delivery.zip").read_bytes() == package
        assert json.loads((path / "manifest.json").read_bytes())["snapshot_sha256"] == digest
        return path
    finally:
        app.close()


if __name__ == "__main__":
    # Share only the HTTP, scripted model, checkpoint hook and reporting with P2.
    chain._open = open_node
    chain._claim = wait_for_recovery
    chain._before_crash = before_crash
    chain._execute = execute_managed
    chain.main()
