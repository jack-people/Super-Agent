"""Worker B: separate process inspecting lease and claim after A."""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import ROOT, ContextStore, JITContextManager, ContextSettings, Application, config_for  # noqa: E402

raw = HERE.parent / "raw"
a = json.loads((raw / "t11-worker-a.json").read_text(encoding="utf-8"))
root = HERE.parent / "cases" / "two-process"
app = Application(root / "state", config_for(root / "repo", enabled=True))
try:
    claim = app.engine.claim(worker_id="acceptance-worker-B")
    ctx_db = root / "state" / "workspaces" / "jit-context.sqlite"
    store = ContextStore.sqlite(ctx_db)
    try:
        manager = JITContextManager(store, ContextSettings(), task_id=a["task_id"], owner="acceptance-worker-B")
        resumed = manager.resume()
        checkpoint = store.get_checkpoint(a["task_id"])
        lease_owner = checkpoint.lease_owner if checkpoint else None
        result = {
            "pid": os.getpid(), "worker_a_pid": a["pid"],
            "claim_by_b": None if claim is None else claim.get("assignment_id"),
            "resume_status": resumed.get("status"),
            "lease_owner_visible": lease_owner,
            "same_assignment": lease_owner == a["assignment_id"],
        }
    finally:
        store.close()
finally:
    app.close()
(raw / "t11-worker-b.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
print(json.dumps(result))
