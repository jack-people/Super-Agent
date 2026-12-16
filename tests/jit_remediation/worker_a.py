"""Worker A: isolated process that executes one task through the real path."""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import reply_tool, reply_text, run_full_path  # noqa: E402

root = HERE.parent / "cases" / "two-process"
out = run_full_path(
    root, enabled=True,
    turns=[lambda m, i: reply_tool(("list_files", {}), turn=i),
           lambda m, i: reply_text("A finished", turn=i)],
    external_id="two-process-acceptance",
    text="Update app.py so run() returns v2 and verify it",
)
info = {"pid": os.getpid(), "task_id": out["task_id"],
        "assignment_id": out["assignment_id"], "status": out["status"]}
(HERE.parent / "raw" / "t11-worker-a.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
print(json.dumps(info))
