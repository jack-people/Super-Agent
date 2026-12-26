"""P3 worker fixture using ordinary cross-node Application and Worker wiring."""
from __future__ import annotations

from dataclasses import replace
import json
import io
import os
from pathlib import Path
import sys
import zipfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import p2_a11_chain_worker as chain
import p2_interrupt_worker as fixture
import p2_long_task_worker as long_task

from super_agent.bootstrap.application import Application
from super_agent.runtime.shared_storage import read_report


def open_node(root: Path, restore: bool, *, reader=False, env=None):
    env = os.environ if env is None else env
    dsn = env["SUPER_AGENT_P3_TEST_DATABASE_URL"]
    if restore and (root / "node-a" / "wiring.json").exists():
        raise RuntimeError("node A private state is visible to node B")
    node = root / ("reader" if reader else "node-b" if restore else "node-a")
    shared = root / "shared"
    repo = shared / "repo"
    config = replace(long_task.long_config(repo, restore=True),
                     postgres_budget_ledger_id=env.get("SUPER_AGENT_P3_LEDGER_ID", ""),
                     cross_node_enabled=True, shared_state_dir=str(shared),
                     shared_storage_id=env["SUPER_AGENT_P3_STORAGE_ID"],
                     artifact_store_dir=str(shared / "snapshots"))
    app = Application(node / "state", config, database_url=dsn)
    try:
        executor = app.workers.executor
        assert app.store.backend == "postgresql"
        if config.postgres_budget_ledger_id:
            assert app.ledger.postgres and app.ledger is executor.ledger
            assert not (shared / "worker-budget.sqlite").exists()
        else:
            assert executor.budget_path == shared / "worker-budget.sqlite"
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
    # Reuse the P2 HTTP/checkpoint/final-delivery sequence while leaving its
    # SQLite fixture and assertions unchanged. Only storage and node wiring
    # differ, and those are exercised through the production Application.
    chain._open = open_node
    chain.main()
