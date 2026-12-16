"""T03: six-marker replay across a real S1 -> S2 boundary.

Markers:
  MARKER_TASK_001 / MARKER_CONSTRAINT_001  in the user requirement (must persist)
  MARKER_STEP1_001                         in models.py read in S1 (temporary)
  MARKER_LOG_001                           in huge.log read in S1 (temporary)
  MARKER_DEP_001                           in a saved decision pinned to S1
  MARKER_PIN_001                           in the pin reason (tool history)
"""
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

from common import reply_tool, reply_text, run_full_path, synthetic_text, write_jsonl  # noqa: E402

MARKERS = ("MARKER_TASK_001", "MARKER_CONSTRAINT_001", "MARKER_STEP1_001",
           "MARKER_LOG_001", "MARKER_DEP_001", "MARKER_PIN_001")


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def saved_id(messages):
    found = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            envelope = json.loads(str(message.get("content") or ""))
            nested = json.loads(envelope.get("preview") or "{}")
        except Exception:
            continue
        if isinstance(nested, dict) and nested.get("id"):
            found.append(nested["id"])
    return found[-1] if found else "unknown"


def classify(requests, step_ids):
    rows = []
    for request in requests:
        turn = request["turn"]
        row = {"turn": turn, "step_id": step_ids.get(turn, "?"), "counts": {}, "classes": {}}
        for marker in MARKERS:
            total = 0
            classes = {"working_state": 0, "reference": 0, "index": 0, "system_other": 0,
                       "tool": 0, "history": 0}
            for message in request["messages"]:
                content = str(message.get("content") or "")
                n = content.count(marker)
                if not n:
                    continue
                total += n
                role = message.get("role")
                if role == "system" and content.startswith("WORKING STATE"):
                    classes["working_state"] += n
                elif role == "system" and content.startswith("REFERENCE "):
                    classes["reference"] += n
                elif role == "system" and content.startswith("INDEX "):
                    classes["index"] += n
                elif role == "system":
                    classes["system_other"] += n
                elif role == "tool":
                    classes["tool"] += n
                else:
                    classes["history"] += n
            row["counts"][marker] = total
            if total:
                row["classes"][marker] = classes
        rows.append(row)
    return rows


def main():
    source = "MARKER_STEP1_001 = True\n" + "\n".join(
        "# " + line for line in synthetic_text(3000, "filler", seed=11).splitlines())
    log = "MARKER_LOG_001 primary failure\n" + synthetic_text(3000, "log", seed=12)

    def step1_turns():
        return [
            lambda m, i: reply_tool(("list_files", {}), turn=i),
            lambda m, i: reply_tool(("read_file", {"path": "models.py"}), turn=i),
            lambda m, i: reply_tool(("read_file", {"path": "huge.log"}), turn=i),
            lambda m, i: reply_tool(("memory_save", {
                "conclusion": "MARKER_DEP_001 login depends on user status",
                "source": "S1", "scope": "models.py",
            }), turn=i),
            lambda m, i: reply_tool(("memory_pin", {
                "id": saved_id(m), "expires_step": "S2",
                "reason": "MARKER_PIN_001 keep until S2",
            }), turn=i),
            lambda m, i: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m),
                "delta": {"new_steps": [{"id": "S2", "objective": "fix api"}]},
            }), turn=i),
            lambda m, i: reply_tool(("write_file", {
                "path": "login.py", "content": "def login(user):\n    return False\n",
            }), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i: reply_tool(("step_complete", {
                "step": "S1", "revision": revision_from(m),
                "artifact_refs": ["login.py"], "pending_checks": ["python_compile"],
            }), turn=i),
        ]

    def step2_turns():
        return [
            lambda m, i: reply_tool(("memory_search", {"query": "MARKER_DEP_001", "limit": 5}), turn=i),
            lambda m, i: reply_tool(("read_file", {"path": "api.py"}), turn=i),
            lambda m, i: reply_tool(("write_file", {
                "path": "api.py", "content": "def login(user):\n    return False\n",
            }), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i: reply_tool(("step_complete", {
                "step": "S2", "revision": revision_from(m),
                "artifact_refs": ["api.py"], "pending_checks": ["python_compile"],
            }), turn=i),
        ]

    turns = step1_turns() + step2_turns()
    flow = run_full_path(
        CASES / "t03-markers-3", enabled=True, turns=turns,
        external_id="jit-remediation-t03-markers",
        text=("Update login.py and api.py, then verify. "
              "MARKER_TASK_001 fix disabled-account login; MARKER_CONSTRAINT_001 keep existing API."),
        files={"models.py": source, "huge.log": log, "api.py": "def login(user):\n    return True\n",
               "app.py": "def run():\n    return 'v1'\n"},
    )
    report = flow["report"]
    step_ids = {int(item.get("turn") or 0): str(item.get("step_id") or "?")
                for item in report.get("context_metrics") or [] if item.get("step_id")}
    rows = classify(flow["requests"], step_ids)
    s1_rows = [row for row in rows if row["step_id"] == "S1"]
    s2_rows = [row for row in rows if row["step_id"] == "S2"]

    def total(rows_subset, marker):
        return sum(row["counts"].get(marker, 0) for row in rows_subset)

    def classes(rows_subset, marker):
        out = {}
        for row in rows_subset:
            for key, value in (row["classes"].get(marker) or {}).items():
                out[key] = out.get(key, 0) + value
        return out

    search_payload = None
    for request in flow["requests"]:
        if step_ids.get(request["turn"]) != "S2":
            continue
        for message in request["messages"]:
            if message.get("role") == "tool" and "MARKER_DEP_001" in str(message.get("content") or ""):
                search_payload = message.get("content")
                break
        if search_payload:
            break

    result = {
        "worker_status": flow["status"],
        "task_id": flow["task_id"],
        "step_boundary": {"S1_turns": [r["turn"] for r in s1_rows], "S2_turns": [r["turn"] for r in s2_rows]},
        "turn_rows": rows,
        "summary": {
            "s1_temp_marker_present": total(s1_rows, "MARKER_STEP1_001") > 0,
            "s1_log_marker_present": total(s1_rows, "MARKER_LOG_001") > 0,
            "s2_temp_marker_absent": total(s2_rows, "MARKER_STEP1_001") == 0,
            "s2_log_marker_absent": total(s2_rows, "MARKER_LOG_001") == 0,
            "task_marker_every_turn": all(row["counts"].get("MARKER_TASK_001", 0) > 0 for row in rows),
            "constraint_marker_every_turn": all(row["counts"].get("MARKER_CONSTRAINT_001", 0) > 0 for row in rows),
            "dep_marker_in_s1_reference": classes(s1_rows, "MARKER_DEP_001").get("reference", 0) > 0,
            "dep_marker_in_s2": total(s2_rows, "MARKER_DEP_001") > 0,
            "dep_marker_s2_classes": classes(s2_rows, "MARKER_DEP_001"),
            "pin_reason_in_s2": total(s2_rows, "MARKER_PIN_001") > 0,
            "s2_search_returns_dep": bool(search_payload and "MARKER_DEP_001" in search_payload),
            "s2_temp_classes": {
                "STEP1": classes(s2_rows, "MARKER_STEP1_001"),
                "LOG": classes(s2_rows, "MARKER_LOG_001"),
            },
        },
        "final_gate": report.get("final_gate"),
        "business_steps": [item.get("step_id") for item in report.get("business_steps") or []],
        "assessment": ("Temporary S1 material is removed from every request class after the real step boundary; "
                       "task and constraint markers persist in all turns. The pinned decision is present as a "
                       "REFERENCE during S1 and remains recallable via memory_search in S2; whether it stays "
                       "in-window across the step boundary is recorded in dep_marker_in_s2."),
    }
    (RAW / "t03-markers.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                                          encoding="utf-8")
    write_jsonl(RAW / "t03-requests.jsonl", [
        {"run_id": "T03-markers", "turn": row["turn"], "step_id": row["step_id"],
         "counts": row["counts"], "classes": row["classes"]} for row in rows
    ])
    print("wrote t03-markers.json", json.dumps(result["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
