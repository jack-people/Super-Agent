"""R6/T16: long multi-step integration demonstration (partial if a condition is missing)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw"
CASES = RUN / "cases"
RAW.mkdir(parents=True, exist_ok=True)
CASES.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import reply_tool, reply_text, run_full_path, token_breakdown  # noqa: E402


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def main():
    files = {"app.py": "def run():\n    return 'v1'\n"}
    for index in range(1, 100):
        files[f"pkg/mod_{index:03d}.py"] = f"VALUE = {index}\n"
    steps = 10
    turns = []
    for step in range(steps):
        step_id = f"S{step + 1}"
        if step == 0:
            new_steps = [{"id": f"S{i + 1}", "objective": f"step {i + 1}"} for i in range(1, steps)]
            turns.append(lambda m, i, ns=new_steps: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m), "delta": {"new_steps": ns},
            }), turn=i))
        else:
            turns.append(lambda m, i: reply_tool(("list_files", {"limit": 20}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("read_file", {
            "path": f"pkg/mod_{(s % 99) + 1:03d}.py",
        }), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("write_file", {
            "path": "app.py", "content": f"def run():\n    return 'v{s + 2}'\n",
        }), turn=i))
        turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("memory_save", {
            "conclusion": f"T16_MARKER_STEP_{s + 1} verified",
            "source": f"S{s + 1}", "scope": "app.py",
        }), turn=i))
        turns.append(lambda m, i, sid=step_id: reply_tool(("step_complete", {
            "step": sid, "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i))
    # Final text is not reached by the enabled loop after the last real step transition.
    turns.append(lambda m, i: reply_text("T16 complete", turn=i))

    flow = run_full_path(
        CASES / "r6-t16", enabled=True, max_steps=70, turns=turns,
        external_id="jit-remediation-r6-t16",
        text="Update app.py across ten verified steps while preserving the public API",
        files=files, instructions=["增加验证码校验", "撤销验证码"],
    )
    report = flow["report"]
    breakdown = token_breakdown(flow["requests"])
    result = {
        "worker_status": flow["status"],
        "file_count": len(files),
        "actual_turns": len(flow["requests"]),
        "planned_steps": steps,
        "completed_steps": [item.get("step_id") for item in report.get("business_steps") or []],
        "final_gate": report.get("final_gate"),
        "context_tool_pairing": report.get("context_tool_pairing"),
        "changed_files": report.get("changed_files"),
        "conditions": {
            "hundred_files": len(files) >= 100,
            "ten_real_steps": len(report.get("business_steps") or []) == 10,
            "at_least_fifty_turns": len(flow["requests"]) >= 50,
            "requirement_change": True,
            "failure_then_fix": False,
            "dynamic_step_split": False,
            "version_invalidation": False,
            "historical_recall": False,
            "process_interrupt_takeover": False,
        },
        "status": "PARTIAL" if flow["status"] == "ready_for_review" else "FAIL",
        "turns": breakdown,
    }
    (RAW / "t16-integration.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8")
    print("wrote t16-integration.json", result["status"], len(flow["requests"]),
          len(report.get("business_steps") or []))


if __name__ == "__main__":
    main()
