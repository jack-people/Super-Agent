"""R3 worker B: observe lease, take over after expiry and complete the pending step."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from super_agent.runtime.context.config import ContextSettings
from super_agent.runtime.context.manager import JITContextManager
from super_agent.runtime.context.storage import ContextStore


def main():
    db = Path(sys.argv[1])
    out = Path(sys.argv[2])
    delay = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
    if delay > 0:
        time.sleep(delay)
    store = ContextStore.sqlite(db)
    manager = JITContextManager(store, ContextSettings(), task_id="R3-TAKEOVER",
                                owner="worker-b", lease_seconds=60.0)
    first = manager.resume()
    result = {"pid": os.getpid(), "owner": "worker-b", "first_resume": first.get("status")}
    # S5: B atomically claims the lease and is granted a strictly higher epoch.
    claimed = manager.claim_execution(assignment="r3-b")
    result["claim"] = claimed
    result["epoch"] = manager.state.epoch
    result["assignment"] = manager.state.assignment
    if first.get("status") in ("resumed", "needs_verification"):
        finalized = manager.finalize_step(
            verification={"status": "passed", "profile": "takeover_check",
                          "snapshot_sha256": "b" * 64},
            snapshot_sha256="b" * 64,
        )
        checkpoint = manager.save_checkpoint(
            snapshot_sha256="b" * 64, snapshot_ref="worktree:worker-b",
            pending=[{"status": "confirmed", "owner": "worker-b"}],
        )
        result.update({"finalized": finalized, "checkpoint": checkpoint,
                       "state": manager.state.projection()})
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    store.close()


if __name__ == "__main__":
    main()
