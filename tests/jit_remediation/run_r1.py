"""R1/T01: real Step -> Turn -> Call progression through the production execution path."""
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

from common import (  # noqa: E402
    reply_tool, reply_text, run_full_path, token_breakdown, marker_counts,
    write_jsonl, synthetic_text,
)


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def write(name, payload):
    (RAW / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", name)


def main():
    trace: list[dict] = []
    filler = synthetic_text(1200, "MARKER_STEP1_001", seed=11)
    source = "MARKER_STEP1_001 = True\n" + "\n".join("# " + line for line in filler.splitlines())
    files = {
        "models.py": source,
        "api.py": "def login(user):\n    return True\n",
        "app.py": "def run():\n    return 'v1'\n",
    }

    def turn(messages, index, *calls):
        return reply_tool(*calls, turn=index)

    turns = [
        lambda m, i: turn(m, i, ("list_files", {})),
        lambda m, i: turn(m, i, ("update_task_state", {
            "expected_revision": revision_from(m),
            "delta": {"new_steps": [
                {"id": "S2", "objective": "实现登录逻辑"},
                {"id": "S3", "objective": "汇总验证结果"},
            ], "open_issues": ["password module missing"]},
        })),
        lambda m, i: turn(m, i, ("read_file", {"path": "models.py"})),
        lambda m, i: turn(m, i, ("write_file", {"path": "login.py", "content": "def login(user):\n    return False\n"})),
        lambda m, i: turn(m, i, ("run_check", {"profile": "python_compile"})),
        lambda m, i: turn(m, i, ("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["login.py"], "pending_checks": ["python_compile"],
        })),
        # S2 starts here; the previous conversation tail is gone from the request.
        lambda m, i: turn(m, i, ("read_file", {"path": "api.py"})),
        lambda m, i: turn(m, i, ("write_file", {"path": "api.py", "content": "def login(user):\n    return False\n"})),
        lambda m, i: turn(m, i, ("run_check", {"profile": "python_compile"})),
        lambda m, i: turn(m, i, ("step_complete", {
            "step": "S2", "revision": revision_from(m),
            "artifact_refs": ["api.py"], "pending_checks": ["python_compile"],
        })),
        # S3 starts here.
        lambda m, i: turn(m, i, ("memory_save", {
            "conclusion": "MARKER_S3_001 final verification summary",
            "source": "S2", "scope": "api.py",
        })),
        lambda m, i: turn(m, i, ("run_check", {"profile": "python_compile"})),
        lambda m, i: turn(m, i, ("step_complete", {
            "step": "S3", "revision": revision_from(m),
            "artifact_refs": ["login.py", "api.py"], "pending_checks": ["python_compile"],
        })),
        lambda m, i: reply_text("Implemented S1, S2 and S3 with program checks.", turn=i),
    ]

    flow = run_full_path(
        CASES / "r1-flow-4", enabled=True, turns=turns,
        external_id="jit-remediation-r1-flow",
        text=("Update login.py and api.py, add password validation, and verify the result. "
              "MARKER_TASK_001 keep disabled accounts rejected; MARKER_CONSTRAINT_001 keep API stable."),
        files=files, trace=trace,
    )
    report = flow["report"]
    transitions = report.get("context_step_transitions") or []
    trace_events = []
    for index, event in enumerate(trace, 1):
        trace_events.append({"seq": index, **event})
    for index, request in enumerate(flow["requests"], 1):
        trace_events.append({"seq": 100 + index, "event": "model_request", "turn": request["turn"]})
        for message in request["messages"]:
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or []:
                    trace_events.append({"seq": 1000 + len(trace_events), "event": "tool_call",
                                         "turn": request["turn"], "call_id": call.get("id"),
                                         "name": call.get("function", {}).get("name")})

    markers = {marker: marker_counts(flow["requests"], marker) for marker in (
        "MARKER_TASK_001", "MARKER_CONSTRAINT_001", "MARKER_STEP1_001", "MARKER_S3_001",
    )}
    finalized = [item for item in trace if item.get("event") == "finalize_step"]
    main_sandbox = (flow["sandbox_created"][0]["id"] if flow.get("sandbox_created") else "")
    deleted = [item for item in trace if item.get("event") == "sandbox_deleted"
               and item.get("sandbox") == main_sandbox]
    ordering_ok = bool(finalized and deleted
                       and max(item["at"] for item in finalized) < min(item["at"] for item in deleted))
    write("t01-flow.json", {
        "status": flow["status"], "task_id": flow["task_id"],
        "worker_status": flow["status"],
        "trace": trace_events,
        "main_sandbox": main_sandbox,
        "ordering_ok": ordering_ok,
        "transition_count": len(transitions),
        "transition_steps": [item.get("finalized", {}).get("step_id") for item in transitions],
        "verification_statuses": [item.get("finalized", {}).get("status") for item in transitions],
        "business_steps": [item.get("step_id") for item in report.get("business_steps") or []],
        "current_step": report.get("current_step"),
        "task_finished": report.get("task_finished"),
        "final_gate": report.get("final_gate"),
        "report": {key: report.get(key) for key in (
            "steps", "tool_calls", "verification", "context_metrics", "context_completion",
            "context_tool_pairing", "changed_files", "completion_error",
        )},
        "turns": token_breakdown(flow["requests"]),
    })
    write("t03-markers-r1.json", {
        "request_counts": markers,
        "assessment": "S1 temporary marker disappears after the first real step boundary; "
                      "task/constraint markers remain in every request.",
    })
    write_jsonl(RAW / "turn-metrics.jsonl", [{"run_id": "R1-T01", **row}
                                              for row in token_breakdown(flow["requests"])])
    write_jsonl(RAW / "context-events.jsonl", trace_events)
    write("r1-assertions.json", {
        "three_real_transitions": len(transitions) == 3,
        "three_program_verifications": len(transitions) == 3
        and all(item.get("finalized", {}).get("ok") for item in transitions),
        "finalize_before_sandbox_delete": ordering_ok,
        "status": flow["status"],
        "final_gate_ok": bool((report.get("final_gate") or {}).get("ok")),
    })


if __name__ == "__main__":
    main()
