"""T01-T06, T10, T12 functional evidence through the real execution path."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw"
CASES = RUN / "cases"
RAW.mkdir(parents=True, exist_ok=True)
CASES.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ROOT, reply_tool, reply_text, run_full_path, token_breakdown, marker_counts,
    write_jsonl, synthetic_text, ContextStore, JITContextManager, ContextSettings,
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


def pin_id_from(messages):
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        try:
            data = json.loads(str(message.get("content") or ""))
        except ValueError:
            continue
        if data.get("id") and data.get("deduped") is not None:
            return data["id"]
        try:
            nested = json.loads(str(data.get("preview") or ""))
        except (ValueError, TypeError):
            continue
        if isinstance(nested, dict) and nested.get("id") and nested.get("deduped") is not None:
            return nested["id"]
    return "unknown"


def write(name, payload):
    (RAW / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", name)


def main():
    events: list[dict] = []
    t01_trace: list[dict] = []
    source = synthetic_text(5000, "MARKER_STEP1_001", seed=1)
    if "tail" not in source:
        source = source[:len(source) // 2] + " tail MARKER_STEP1_001 " + source[len(source) // 2:]
    log = synthetic_text(5000, "MARKER_LOG_001", seed=2)
    log = "FAIL: primary failure\n" + log
    files = {
        "models.py": source,
        "huge.log": log,
        "api.py": "def login(user):\n    return True\n",
    }

    def turn1(messages, index):
        return reply_tool(("list_files", {}), turn=index)

    def turn2(messages, index):
        return reply_tool(("read_file", {"path": "models.py"}), turn=index)

    def turn3(messages, index):
        return reply_tool(("read_file", {"path": "huge.log"}), turn=index)

    def turn4(messages, index):
        return reply_tool(("memory_save", {"conclusion": "MARKER_DEP_001 valid dependency",
                                          "source": "models.py", "scope": "models.py"}), turn=index)

    def turn5(messages, index):
        return reply_tool(("memory_pin", {"id": pin_id_from(messages), "expires_step": "S2",
                                          "reason": "MARKER_PIN_001 must stay until S2"}), turn=index)

    def turn6(messages, index):
        return reply_tool(("step_complete", {"step": "S1", "revision": revision_from(messages),
                                             "artifact_refs": ["snapshot:models.py"],
                                             "pending_checks": ["python_unittest"]}), turn=index)

    def turn7(messages, index):
        return reply_tool(("read_file", {"path": "api.py"}), turn=index)

    def turn8(messages, index):
        return reply_tool(("write_file", {"path": "login.py", "content": "def login(user):\n    return False\n"}), turn=index)

    def turn9(messages, index):
        return reply_tool(("update_task_state", {"expected_revision": revision_from(messages),
                                                 "delta": {"new_step": {"id": "S2.1", "objective": "实现密码验证"},
                                                           "open_issues": ["missing password module"]}}), turn=index)

    def turn10(messages, index):
        return reply_tool(("step_complete", {"step": "S1", "revision": revision_from(messages),
                                             "artifact_refs": ["login.py"], "pending_checks": []}), turn=index)

    def turn11(messages, index):
        return reply_tool(("run_command", {"argv": ["python3", "-c", "print('verified')"]}), turn=index)

    flow_turns = [turn1, turn2, turn3, turn4, turn5, turn6, turn7, turn8, turn9, turn10, turn11,
                  lambda m, i: reply_text("Implemented and verified", turn=i)]
    flow = run_full_path(
        CASES / "flow", enabled=True, turns=flow_turns, external_id="jit-acceptance-flow",
        text=("Update login.py to implement login and verify it. "
              "MARKER_TASK_001 fix disabled-account login; MARKER_CONSTRAINT_001 keep existing API."),
        files=files, trace=t01_trace,
    )
    breakdown = token_breakdown(flow["requests"])
    markers = {}
    for marker in ("MARKER_TASK_001", "MARKER_CONSTRAINT_001", "MARKER_STEP1_001", "MARKER_LOG_001",
                   "MARKER_DEP_001", "MARKER_PIN_001"):
        markers[marker] = marker_counts(flow["requests"], marker)
    write("t01-flow.json", {
        "status": flow["status"], "task_id": flow["task_id"], "assignment_id": flow["assignment_id"],
        "worker_id": flow["worker_id"], "sandbox_created": flow["sandbox_created"],
        "sandbox_deleted": flow["sandbox_deleted"], "trace": t01_trace,
        "report": {k: flow["report"].get(k) for k in (
            "steps", "tool_calls", "verification", "context_metrics", "context_completion",
            "context_tool_pairing", "changed_files", "completion_error")},
        "turns": breakdown,
    })
    write_jsonl(RAW / "turn-metrics.jsonl", [{"run_id": "T01-flow", **row} for row in breakdown])
    write_jsonl(RAW / "context-events.jsonl", [
        {"run_id": "T01-flow", "seq": i + 1, **event} for i, event in enumerate(t01_trace)
    ] + [
        {"run_id": "T01-flow", "seq": 100 + i + 1, "event": "model_request",
         "turn": request["turn"], "at": request["at"]}
        for i, request in enumerate(flow["requests"])
    ])
    write("t03-markers.json", {
        "request_counts": markers,
        "assessment": "S1 last request = turn 6; next request = turn 7. Step boundary was requested at turn 6 "
                      "but finalize_step only ran after sandbox teardown, so no real step switch occurred.",
    })

    # T10: validation gate scenarios through the same executor path.
    gate = {}
    scenarios = {
        "no_required_check": [
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "v2"}), turn=i),
            lambda m, i: reply_text("done without checks", turn=i),
        ],
        "check_without_tests": [
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "v2"}), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
            lambda m, i: reply_text("done after zero-test check", turn=i),
        ],
        "no_step_complete_final_text": [
            lambda m, i: reply_tool(("write_file", {"path": "app.py", "content": "v2"}), turn=i),
            lambda m, i: reply_text("done, no step_complete", turn=i),
        ],
    }
    for name, turns in scenarios.items():
        outcome = run_full_path(CASES / f"gate-{name}", enabled=True, turns=turns,
                                external_id=f"gate-{name}",
                                text="Update app.py so run() returns v2 and verify it")
        gate[name] = {
            "worker_status": outcome["status"],
            "verification": outcome["report"].get("verification"),
            "context_completion": outcome["report"].get("context_completion"),
            "completion_error": outcome["report"].get("completion_error"),
            "changed_files": outcome["report"].get("changed_files"),
        }
    write("t10-validation-gate.json", gate)

    # T12: main-store type vs actual context storage location.
    dsn = os.environ.get("ACCEPTANCE_PG_DSN") or None
    pg = run_full_path(CASES / "pg-flow", enabled=True,
                       turns=[lambda m, i: reply_tool(("list_files", {}), turn=i),
                              lambda m, i: reply_text("postgres run complete", turn=i)],
                       external_id=f"jit-acceptance-pg-{int(time.time())}",
                       text="Update app.py so run() returns v2 and verify it",
                       database_url=dsn)
    ctx_db = CASES / "pg-flow" / "state" / "workspaces" / "jit-context.sqlite"
    if ctx_db.exists():
        con = sqlite3.connect(f"file:{ctx_db}?mode=ro", uri=True)
        counts = {table: con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("ctx_task_states", "ctx_instructions", "ctx_info",
                                "ctx_dependencies", "ctx_workset", "ctx_checkpoints")}
        con.close()
    else:
        counts = {}
    write("t12-database.json", {
        "main_store": "postgresql" if dsn else "sqlite",
        "context_store_observed": "local sqlite file",
        "local_context_db_exists": ctx_db.exists(),
        "local_context_db_path_relative": str(ctx_db.relative_to(RUN)) if ctx_db.exists() else None,
        "ctx_row_counts": counts,
        "worker_status": pg["status"],
        "report_context": bool(pg["report"].get("context")),
    })

    # T02/T04/T05/T06: module-level supplements, never used to advance a real step.
    tmp_store = ContextStore.sqlite(CASES / "module" / "context.sqlite")
    try:
        manager = JITContextManager(tmp_store, ContextSettings(), task_id="MODULE", owner="test")
        manager.start_task(task_id="MODULE", goal="login", constraints=["api stable"],
                           acceptance=["login works"], user_prompt="analyse and implement login",
                           instruction_event_id="module-1",
                           first_step={"id": "S1", "objective": "analyse", "requires": [], "checks": []})
        before = manager.state.to_dict()
        manager.update_state({"new_steps": [{"id": "S2.1", "objective": "password validation"},
                                            {"id": "S2.2", "objective": "login implementation"}]},
                             expected_revision=manager.state.revision)
        after = manager.state.to_dict()
        v1 = manager.memory.save("MODULE", info_type="source", content="user.py v1",
                                 content_ref="user.py", source_version="v1")["id"]
        big = manager.memory.save("MODULE", info_type="source", content=synthetic_text(3000, "LAYER_MARKER", 3),
                                  content_ref="big.py", source_version="v1")["id"]
        l0 = manager.memory.search("MODULE", query="big")["items"]
        l1 = manager.memory.load("MODULE", big, level="L1")
        l2 = manager.memory.load("MODULE", big, level="L2", start=1, end=4)
        manager.add_dependency(src="login", dst=v1, relation="requires", origin="model",
                               reason="login requires user model")
        manager.add_dependency(src="cycle-a", dst="cycle-b", relation="derived_from", origin="model", reason="a")
        manager.add_dependency(src="cycle-b", dst="cycle-a", relation="derived_from", origin="model", reason="b")
        v2 = manager.memory.save("MODULE", info_type="source", content="user.py v2",
                                 content_ref="user.py", source_version="v2")["id"]
        invalidation = manager.invalidate_version(content_ref="user.py", old_version="v1", new_version="v2")
        write("t02-t06-module.json", {
            "plan_before": before, "plan_after": after,
            "layered_recall": {"l0_count": len(l0), "l1_status": l1["status"],
                               "l2_chars": len(l2.get("content", "")),
                               "l2_new_version": manager.memory.load("MODULE", big, level="L1")["version"]},
            "invalidation": invalidation,
            "propagation_terminated": len(manager.graph.propagate("MODULE", ["cycle-a"])) <= 2,
        })
    finally:
        tmp_store.close()

    # T06 capacity pressure: isolated settings, fixed 16K target.
    pressure = []
    for tokens in (4000, 12000, 16000, 32000, 64000, 128000):
        mgr = JITContextManager(ContextStore.sqlite(CASES / "capacity" / f"{tokens}.sqlite"),
                                ContextSettings(target_tokens=16000, soft_limit_tokens=12000,
                                                tool_preview_chars=3000),
                                task_id=f"CAP{tokens}", owner="cap")
        mgr.start_task(task_id=f"CAP{tokens}", goal="capacity", constraints=["keep API"],
                       acceptance=["ok"], user_prompt="capacity test",
                       instruction_event_id=f"cap-{tokens}",
                       first_step={"id": "S1", "objective": "load", "requires": [], "checks": []})
        item = mgr.memory.save(f"CAP{tokens}", info_type="tool_output",
                               content=synthetic_text(tokens, f"CAP_{tokens}", 7),
                               source_step="S1", source_version="v1")["id"]
        mgr.memory.pin(f"CAP{tokens}", item, expires_step="S9", reason="capacity", step_id="S1")
        try:
            assembly = mgr.before_request([{"role": "system", "content": "sys"},
                                           {"role": "user", "content": "q"}], [], 1)
            result = {"target": tokens, "outcome": "assembled",
                      "estimated_tokens": assembly.metrics["estimated_input_tokens"],
                      "degraded": assembly.degraded}
        except Exception as exc:
            result = {"target": tokens, "outcome": "blocked",
                      "reason": str(exc)[:200],
                      "metrics": getattr(exc, "metrics", {})}
        pressure.append(result)
        mgr.store.close()
    write("t06-capacity.json", pressure)


if __name__ == "__main__":
    main()
