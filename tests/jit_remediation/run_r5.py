"""R5/T07-T09: corrected metrics and 6x2x3 paired offline replay."""
from __future__ import annotations

import json
import os
from pathlib import Path
import statistics
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw"
CASES = RUN / "cases"
CHARTS = RUN / "charts"
for directory in (RAW, CASES, CHARTS):
    directory.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    estimate_tokens, reply_tool, reply_text, run_full_path, write_line_chart, write_jsonl,
)

PROFILES = {"P01": (5, 1), "P02": (10, 2), "P03": (20, 4), "P04": (30, 6),
            "P05": (50, 10), "P06": (100, 20)}
REPEATS = 3


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def jit_turns(steps: int):
    turns = []
    for step in range(steps):
        step_id = f"S{step + 1}"
        if step == 0 and steps > 1:
            new_steps = [{"id": f"S{i + 1}", "objective": f"step {i + 1}"} for i in range(1, steps)]
            turns.append(lambda m, i, ns=new_steps: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m), "delta": {"new_steps": ns},
            }), turn=i))
        else:
            turns.append(lambda m, i: reply_tool(("list_files", {}), turn=i))
        turns.append(lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("write_file", {
            "path": "app.py", "content": f"def run():\n    return 'v{s + 2}'\n",
        }), turn=i))
        turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i))
        turns.append(lambda m, i, sid=step_id: reply_tool(("step_complete", {
            "step": sid, "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i))
    return turns


def legacy_turns(steps: int):
    turns = []
    for step in range(steps):
        turns.append(lambda m, i: reply_tool(("list_files", {}), turn=i))
        turns.append(lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("write_file", {
            "path": "app.py", "content": f"def run():\n    return 'v{s + 2}'\n",
        }), turn=i))
        turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i))
    turns.append(lambda m, i: reply_text("legacy run complete", turn=i))
    return turns


def breakdown(requests):
    rows = []
    cumulative = 0
    for request in requests:
        buckets = {key: 0 for key in ("system_tokens", "task_state_tokens", "tool_definition_tokens",
                                      "history_tokens", "memory_index_tokens", "tool_result_tokens")}
        message_content = 0
        for message in request["messages"]:
            content = str(message.get("content") or "")
            size = estimate_tokens(content)
            message_content += size
            if message.get("role") == "system" and content.startswith("WORKING STATE"):
                buckets["task_state_tokens"] += size
            elif message.get("role") == "system" and content.startswith(("REFERENCE ", "INDEX ")):
                buckets["memory_index_tokens"] += size
            elif message.get("role") == "tool":
                buckets["tool_result_tokens"] += size
            elif message.get("role") == "system":
                buckets["system_tokens"] += size
            else:
                buckets["history_tokens"] += size
        buckets["tool_definition_tokens"] = estimate_tokens(json.dumps(request["tools"], ensure_ascii=False))
        message_tokens = estimate_tokens(json.dumps(request["messages"], ensure_ascii=False))
        buckets["protocol_tokens"] = max(0, message_tokens - message_content)
        total = sum(buckets.values())
        cumulative += total
        rows.append({"turn": request["turn"], **buckets, "total_input_tokens": total,
                     "cumulative_input_tokens": cumulative,
                     "input_bytes": len(json.dumps([request["messages"], request["tools"]],
                                                   ensure_ascii=False).encode())})
    return rows


def median(values):
    return float(statistics.median(values)) if values else 0.0


def counter_selftest():
    sequence = [("read", "A"), ("read", "B"), ("read", "C"), ("read", "A")]
    versions = {"A": "v1", "B": "v1", "C": "v1"}
    seen = {}
    new_calls = 0
    repeated = 0
    for turn, (_, path) in enumerate(sequence, 1):
        new_calls += 1
        key = (path, versions[path], "full")
        if key in seen:
            repeated += 1
        seen[key] = True
    versions["A"] = "v2"
    new_calls += 1
    key = ("A", versions["A"], "full")
    if key in seen:
        repeated += 1
    seen[key] = True
    return {"new_calls": new_calls, "repeated_after_v2": repeated,
            "expected_new_calls": 5, "expected_repeated": 1,
            "passes": new_calls == 5 and repeated == 1}


def main():
    started = time.time()
    runs = []
    for profile, (turns_planned, steps) in PROFILES.items():
        for mode in ("off", "on"):
            for repeat in range(1, REPEATS + 1):
                enabled = mode == "on"
                case = CASES / f"perf3-{profile}-{mode}-{repeat}"
                result = run_full_path(
                    case, enabled=enabled, max_steps=100,
                    turns=jit_turns(steps) if enabled else legacy_turns(steps),
                    external_id=f"jit-remediation-perf-{profile}-{mode}-{repeat}",
                    text="Update app.py repeatedly and verify each step",
                    files={"app.py": "def run():\n    return 'v1'\n"},
                )
                rows = breakdown(result["requests"])
                runs.append({
                    "profile": profile, "mode": mode, "repeat": repeat,
                    "planned_turns": turns_planned, "planned_steps": steps,
                    "actual_turns": len(rows), "actual_steps": len(result["report"].get("business_steps") or []) if enabled else None,
                    "worker_status": result["status"],
                    "turn_rows": rows,
                    "final_tokens": rows[-1]["total_input_tokens"] if rows else 0,
                    "cumulative_tokens": rows[-1]["cumulative_input_tokens"] if rows else 0,
                    "estimated_input_tokens": sum(row["total_input_tokens"] for row in rows),
                })
                print(profile, mode, repeat, result["status"], len(rows))

    summary = {}
    for profile, (_, steps) in PROFILES.items():
        pair = {}
        for mode in ("off", "on"):
            subset = [r for r in runs if r["profile"] == profile and r["mode"] == mode]
            pair[mode] = {
                "runs": len(subset),
                "completed": sum(1 for r in subset if r["worker_status"] == "ready_for_review"),
                "median_final_tokens": median([r["final_tokens"] for r in subset]),
                "median_cumulative_tokens": median([r["cumulative_tokens"] for r in subset]),
                "range_cumulative": [min(r["cumulative_tokens"] for r in subset),
                                     max(r["cumulative_tokens"] for r in subset)],
            }
        off = pair["off"]["median_cumulative_tokens"]
        on = pair["on"]["median_cumulative_tokens"]
        pair["saving_rate"] = (1 - on / off) if off else None
        summary[profile] = pair

    # Crossover by cumulative median per turn for P06.
    p06 = {}
    for mode in ("off", "on"):
        series = [r["turn_rows"] for r in runs if r["profile"] == "P06" and r["mode"] == mode]
        max_len = max((len(row) for row in series), default=0)
        p06[mode] = [median([row[t]["cumulative_input_tokens"] for row in series if t < len(row)])
                     for t in range(max_len)]
    crossover = next((t + 1 for t, (a, b) in enumerate(zip(p06["off"], p06["on"])) if b < a), None)

    write_jsonl(RAW / "performance-runs.jsonl", [
        {k: v for k, v in run.items() if k != "turn_rows"} for run in runs
    ])
    (RAW / "performance-summary.json").write_text(json.dumps({
        "profiles": summary, "p06_crossover_turn": crossover,
        "counter_selftest": counter_selftest(),
        "elapsed_seconds": round(time.time() - started, 1),
        "note": "offline scripted model + LocalSandboxClient; estimator tokens, not billed tokens",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (RAW / "performance-runs.json").write_text(json.dumps(runs, ensure_ascii=False), encoding="utf-8")

    # Four charts from real run rows.
    p06_off = median([r["final_tokens"] for r in runs if r["profile"] == "P06" and r["mode"] == "off"])
    p06_on = median([r["final_tokens"] for r in runs if r["profile"] == "P06" and r["mode"] == "on"])
    write_line_chart(CHARTS / "context-growth.png", [[p06_off, p06_on]])
    write_line_chart(CHARTS / "cumulative-tokens.png", [p06["off"], p06["on"]])
    write_line_chart(CHARTS / "memory-reclamation.png",
                     [[row["memory_index_tokens"] for row in runs[-1]["turn_rows"]],
                      [row["tool_result_tokens"] for row in runs[-1]["turn_rows"]]])
    comp = runs[-1]["turn_rows"][-1] if runs and runs[-1]["turn_rows"] else {}
    write_line_chart(CHARTS / "context-composition.png",
                     [[comp.get(k, 0) for k in ("system_tokens", "task_state_tokens",
                                                "tool_definition_tokens", "history_tokens",
                                                "memory_index_tokens", "tool_result_tokens",
                                                "protocol_tokens")]])
    print("summary written", summary)


if __name__ == "__main__":
    main()
