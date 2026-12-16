"""R1/T10: program-owned delivery gate through the real executor path."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw"
CASES = RUN / "cases"
RAW.mkdir(parents=True, exist_ok=True)
CASES.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import reply_tool, reply_text, run_full_path  # noqa: E402


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def complete(messages, index, *, refs=None, checks=None):
    return reply_tool(("step_complete", {
        "step": "S1", "revision": revision_from(messages),
        "artifact_refs": refs or ["app.py"], "pending_checks": checks or [],
    }), turn=index)


def main():
    scenarios: dict[str, dict] = {
        "positive_delivery": {
            "text": "Update app.py so run() returns v2 and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v2'\n"}), turn=i),
                lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
                lambda m, i: complete(m, i, checks=["python_compile"]),
                lambda m, i: reply_text("Verified v2", turn=i),
            ],
        },
        "no_required_check": {
            "text": "Update app.py so run() returns v2 and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v2'\n"}), turn=i),
                lambda m, i: reply_text("done without checks", turn=i),
            ],
        },
        "check_failed": {
            "text": "Update app.py and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "def run(:\n"}), turn=i),
                lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
                lambda m, i: complete(m, i, checks=["python_compile"]),
                lambda m, i: reply_text("done after failed check", turn=i),
            ],
        },
        "zero_tests": {
            "text": "Update app.py and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v2'\n"}), turn=i),
                lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
                lambda m, i: complete(m, i, checks=["python_unittest"]),
                lambda m, i: reply_text("done after zero-test check", turn=i),
            ],
        },
        "missing_dependency": {
            "text": "Update app.py and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v2'\n"}), turn=i),
                lambda m, i: complete(m, i, refs=["missing.py"]),
                lambda m, i: reply_text("done without dependency", turn=i),
            ],
        },
        "check_then_write": {
            "text": "Update app.py and verify it",
            "turns": [
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v2'\n"}), turn=i),
                lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
                lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                        "content": "def run():\n    return 'v3'\n"}), turn=i),
                lambda m, i: complete(m, i, checks=["python_compile"]),
                lambda m, i: reply_text("done after post-check write", turn=i),
            ],
        },
        "readonly_analysis": {
            "text": "Update app.py so run() returns v2 and verify it",
            "instructions": ["现在只分析，不再修改"],
            "turns": [
                lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
                lambda m, i: complete(m, i, refs=["app.py"]),
                lambda m, i: reply_text("read-only diagnosis complete", turn=i),
            ],
        },
        "same_batch_complete_then_write": {
            "text": "Update app.py and verify it",
            "turns": [
                lambda m, i: reply_tool(
                    ("step_complete", {"step": "S1", "revision": revision_from(m),
                                       "artifact_refs": ["app.py"], "pending_checks": []}),
                    ("write_file", {"path": "app.py", "content": "def run():\n    return 'v3'\n"}),
                    turn=i,
                ),
                lambda m, i: reply_text("done after same-batch write", turn=i),
            ],
        },
        "timeout": {
            "text": "Update app.py and verify it",
            "timeout": 1.0,
            "turns": [
                lambda m, i: (time.sleep(1.2), reply_tool(("write_file", {"path": "app.py",
                                                                           "content": "def run():\n    return 'v2'\n"}), turn=i))[1],
                lambda m, i: reply_text("done", turn=i),
            ],
        },
    }

    results = {}
    for name, spec in scenarios.items():
        try:
            outcome = run_full_path(
                CASES / f"gate4-{name}", enabled=True, turns=spec["turns"],
                external_id=f"jit-remediation-gate-{name}", text=spec["text"],
                timeout=float(spec.get("timeout", 120.0)),
                instructions=list(spec.get("instructions") or []),
            )
            report = outcome["report"]
            results[name] = {
                "worker_status": outcome["status"],
                "result": outcome.get("result"),
                "verification": report.get("verification"),
                "context_completion": report.get("context_completion"),
                "final_gate": report.get("final_gate"),
                "completion_error": report.get("completion_error"),
                "changed_files": report.get("changed_files"),
            }
        except Exception as exc:
            results[name] = {"worker_status": "blocked", "error": f"{type(exc).__name__}: {exc}"}
    results["final_answer_with_new_instruction"] = {
        "worker_status": "NOT TESTED",
        "reason": "true Router inbox injection at the final-answer boundary requires a subscribed thread; "
                  "covered by module-level instruction version conflict and dedicated T13 harness.",
    }
    (RAW / "t10-validation-gate.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("wrote t10-validation-gate.json", len(results), "scenarios")


if __name__ == "__main__":
    main()
