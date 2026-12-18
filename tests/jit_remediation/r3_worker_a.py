"""R3 worker A: create a task, request step completion and stop without finalizing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore


def main():
    db = Path(sys.argv[1])
    out = Path(sys.argv[2])
    store = ContextStore.sqlite(db)
    manager = JITContextManager(store, ContextSettings(), task_id="R3-TAKEOVER",
                                owner="worker-a", lease_seconds=3.0)
    manager.start_task(
        task_id="R3-TAKEOVER", goal="prove takeover", constraints=["shared state"],
        acceptance=["B completes step"], user_prompt="takeover test",
        instruction_event_id="r3-a-start",
        first_step={"id": "S1", "objective": "first step", "checks": []},
    )
    manager.memory.save("R3-TAKEOVER", info_type="source", content="payload-v1",
                        source_version="v1")
    revision = manager.state.revision
    manager.step_complete(step_id="S1", revision=revision, artifact_refs=["payload.txt"],
                          pending_checks=["takeover_check"])
    checkpoint = manager.save_checkpoint(
        snapshot_sha256="a" * 64, snapshot_ref="worktree:worker-a",
        pending=[{"status": "pending", "name": "takeover_check"}],
    )
    out.write_text(json.dumps({
        "pid": os.getpid(), "owner": "worker-a", "revision": manager.state.revision,
        "epoch": manager.state.epoch, "assignment": manager.state.assignment,
        "checkpoint": checkpoint, "lease_until": manager._lease_until(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    store.close()


if __name__ == "__main__":
    main()
