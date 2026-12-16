"""R2/T02-T06: replanning, layered recall, invalidation and capacity evidence.

v2 (remediation rerun): T04 now extracts ids from the structured tool envelope and
loads L0/L1/L2/range through the real tool registry; T06 actually pins items into
the working set so degradation and explicit budget blocking are exercised.
"""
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

from common import (  # noqa: E402
    ContextSettings, ContextStore, JITContextManager, reply_tool, reply_text,
    run_full_path, synthetic_text,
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


def parse_tool_payloads(messages):
    payloads = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            envelope = json.loads(str(message.get("content") or ""))
        except ValueError:
            continue
        if not isinstance(envelope, dict):
            continue
        nested = None
        preview = envelope.get("preview")
        if isinstance(preview, str) and preview.startswith("{"):
            try:
                nested = json.loads(preview)
            except ValueError:
                nested = None
        payloads.append({"envelope": envelope, "nested": nested,
                         "tool_call_id": message.get("tool_call_id")})
    return payloads


def ids_from_payloads(payloads, marker=""):
    found = []
    for item in payloads:
        nested = item.get("nested")
        if not isinstance(nested, dict):
            continue
        if marker and marker not in json.dumps(nested, ensure_ascii=False):
            continue
        if nested.get("id"):
            found.append(nested["id"])
        for entry in nested.get("items") or []:
            if isinstance(entry, dict) and entry.get("id"):
                found.append(entry["id"])
    return found


def write(name, payload):
    (RAW / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", name)


def main():
    # T04 through the real tool registry, not a module-only fixture.
    text = synthetic_text(900, "RECALL_MARKER_001", seed=31)
    captured: dict[str, list] = {"payloads": []}

    def track(fn):
        def wrapped(messages, index):
            response = fn(messages, index)
            # Snapshot what the model actually received before this turn.
            captured["payloads"] = parse_tool_payloads(messages)
            return response
        return wrapped

    def load_id(messages, level, **extra):
        payloads = parse_tool_payloads(messages)
        ids = ids_from_payloads(payloads, "RECALL_MARKER_001")
        info_id = ids[-1] if ids else "unknown"
        args = {"id": info_id, "level": level}
        args.update(extra)
        return args

    calls = [
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "RECALL_MARKER_001 login depends on user status\nline2: status check\nline3: reject disabled\nline4: audit log",
            "source": "S1", "scope": "user.py",
        }), turn=i),
        lambda m, i: reply_tool(("memory_search", {"query": "RECALL_MARKER_001", "limit": 5}), turn=i),
        lambda m, i: reply_tool(("memory_load", load_id(m, "L1")), turn=i),
        lambda m, i: reply_tool(("memory_load", load_id(m, "L2")), turn=i),
        lambda m, i: reply_tool(("memory_load", load_id(m, "L2", start=1, end=3)), turn=i),
        lambda m, i: reply_tool(("memory_load", load_id(m, "L0")), turn=i),
        lambda m, i: reply_tool(("write_file", {
            "path": "user.py", "content": "status = 'active'\n",
        }), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["user.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("recalled and verified", turn=i),
    ]
    flow = run_full_path(
        CASES / "r2c-recall", enabled=True, turns=calls,
        external_id="jit-remediation-r2c-recall",
        text="Update user.py and verify the change",
        files={"user.py": "status = 'disabled'\n" + "\n".join("# " + x for x in text.splitlines())},
    )
    tool_payloads = []
    seen_calls = set()
    all_items = []
    for request in flow["requests"]:
        all_items.extend(parse_tool_payloads(request["messages"]))
    for item in all_items:
        call_key = item.get("tool_call_id") or json.dumps(item["envelope"], ensure_ascii=False)[:200]
        if call_key in seen_calls:
            continue
        seen_calls.add(call_key)
        envelope = item["envelope"]
        nested = item["nested"] if isinstance(item["nested"], dict) else {}
        tool_payloads.append({
            "ok": nested.get("ok", envelope.get("ok")),
            "tool": envelope.get("tool"),
            "context_ref": envelope.get("context_ref"),
            "truncated": envelope.get("truncated"),
            "code": envelope.get("code"),
            "error": envelope.get("error"),
            "payload_keys": sorted(nested.keys()),
            "payload": nested if len(json.dumps(nested, ensure_ascii=False)) <= 1200 else {
                k: (v[:200] + "..." if isinstance(v, str) and len(v) > 200 else v)
                for k, v in nested.items() if k != "content"
            },
            "has_marker": "RECALL_MARKER_001" in json.dumps(nested, ensure_ascii=False),
        })
    loads = [item for item in tool_payloads if item.get("tool") == "memory_load"]
    l1 = next((x["payload"] for x in loads if x["payload"].get("level") == "L1"), {})
    l2 = next((x["payload"] for x in loads if x["payload"].get("level") == "L2"
               and "range" not in x["payload"]), {})
    ranged = next((x["payload"] for x in loads if x["payload"].get("level") == "L2"
                   and "range" in x["payload"]), {})
    l0 = next((x["payload"] for x in loads if x["payload"].get("level") == "L0"), {})
    search = next((x["payload"] for x in tool_payloads if x.get("tool") == "memory_search"), {})
    write("t04-tool-recall.json", {
        "worker_status": flow["status"],
        "tool_payloads": tool_payloads,
        "structured_fields_parseable": all("tool" in item and "context_ref" in item
                                           for item in tool_payloads if isinstance(item, dict)),
        "l0_has_index_entry": bool(l0.get("summary") or l0.get("id")),
        "l1_summary_matches": "RECALL_MARKER_001 login depends on user status" in str(l1.get("summary") or ""),
        "l2_contains_marker": "RECALL_MARKER_001" in str(l2.get("content") or ""),
        "l2_version_matches": l2.get("version") == "model",
        "range_returns_requested_lines": ranged.get("range") == [1, 3]
        and len(str(ranged.get("content") or "").splitlines()) == 3
        and "line4" not in str(ranged.get("content") or ""),
        "range_truncated_flag": bool(ranged.get("truncated")),
        "search_id_matches_load_id": bool(search.get("items"))
        and search["items"][0].get("id") == l2.get("id"),
        "all_tool_calls_ok": all(item.get("ok") for item in tool_payloads),
    })

    # T02/T05 state-level replan and invalidation with persistent store.
    store = ContextStore.sqlite(CASES / "r2-state" / "context.sqlite")
    try:
        manager = JITContextManager(store, ContextSettings(), task_id="R2", owner="planner")
        manager.start_task(
            task_id="R2", goal="修复停用账号仍能登录", constraints=["保持 API 兼容"],
            acceptance=["停用账号被拒绝"], user_prompt="实现并验证登录修复",
            instruction_event_id="r2-start", budget_ref="shared-ledger",
            first_step={"id": "S1", "objective": "读取状态定义", "requires": [], "checks": []},
        )
        before = manager.state.projection()
        manager.update_state({
            "new_steps": [{"id": "S1.1", "objective": "新增密码校验"},
                          {"id": "S1.2", "objective": "回到登录修复"}],
            "open_issues": ["check failed: no password module"],
            "next_action": "新增密码校验",
        }, expected_revision=manager.state.revision)
        after = manager.state.projection()
        v1 = manager.memory.save("R2", info_type="source", content="status = disabled",
                                 content_ref="user.py", source_version="v1")["id"]
        manager.add_dependency(src="S1", dst=v1, relation="requires", origin="model",
                               reason="login requires status")
        manager.add_dependency(src="x", dst="y", relation="derived_from", origin="model", reason="cycle")
        manager.add_dependency(src="y", dst="x", relation="derived_from", origin="model", reason="cycle")
        v2 = manager.memory.save("R2", info_type="source", content="status = active",
                                 content_ref="user.py", source_version="v2")["id"]
        invalidated = manager.invalidate_version(content_ref="user.py", old_version="v1", new_version="v2")
        stale = manager.memory.load("R2", v1, level="L1")
        current = manager.memory.load("R2", v2, level="L2")
        propagation = manager.graph.propagate("R2", ["x"])
        write("t02-t05-state.json", {
            "original_goal_preserved": before["goal"] == after["goal"],
            "constraints_preserved": before["constraints"] == after["constraints"],
            "budget_preserved": manager.state.budget_ref == "shared-ledger",
            "replanned_steps": [item["id"] for item in after["milestones"]],
            "invalidation": invalidated,
            "old_status": stale["status"], "new_status": current["status"],
            "cycle_bounded": len(propagation) <= 2,
        })
    finally:
        store.close()

    # T06 capacity pressure: real pinned workset items per input budget.
    pressure = []
    total_started = time.monotonic()
    for budget in (4000, 12000, 16000, 32000, 64000, 128000):
        path = CASES / "r2c-capacity" / f"{budget}.sqlite"
        settings = ContextSettings(
            target_tokens=budget, soft_limit_tokens=max(1024, int(budget * 0.75)),
            reserve_tokens=min(4096, max(256, budget // 4)),
            tool_preview_chars=3000, max_pinned_tokens=max(400000, budget * 4),
        )
        fixture_started = time.monotonic()
        mgr = JITContextManager(ContextStore.sqlite(path), settings,
                                task_id=f"CAP{budget}", owner="cap")
        mgr.start_task(task_id=f"CAP{budget}", goal="capacity", constraints=["keep API"],
                       acceptance=["ok"], user_prompt="capacity test",
                       instruction_event_id=f"cap-{budget}",
                       first_step={"id": "S1", "objective": "load", "checks": []})
        saved = []
        item_tokens = max(120, int(budget * 0.08))
        for index in range(30):
            item = mgr.memory.save(f"CAP{budget}", info_type="tool_output",
                                   content=synthetic_text(item_tokens, f"CAP_{budget}_{index:02d}", 7 + index),
                                   source_step="S1", source_version="v1")["id"]
            pin = mgr.memory.pin(f"CAP{budget}", item, expires_step="S9", reason="capacity",
                                 step_id="S1")
            saved.append({"id": item, "pin_ok": bool(pin.get("ok")), "pin_error": pin.get("error")})
        fixture_ms = round((time.monotonic() - fixture_started) * 1000, 1)
        t0 = time.monotonic()
        try:
            assembly = mgr.before_request([{"role": "system", "content": "sys"},
                                           {"role": "user", "content": "q"}], [], 1)
            result = {"budget_tokens": budget, "outcome": "assembled",
                      "estimated_tokens": assembly.metrics["estimated_input_tokens"],
                      "loaded_refs": len(assembly.loaded),
                      "degraded": list(assembly.degraded),
                      "degraded_count": len(assembly.degraded),
                      "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                      "fixture_ms": fixture_ms, "pinned": saved}
        except Exception as exc:
            result = {"budget_tokens": budget, "outcome": "blocked",
                      "reason": str(exc)[:200], "metrics": getattr(exc, "metrics", {}),
                      "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                      "fixture_ms": fixture_ms, "pinned": saved}
        pressure.append(result)
        mgr.store.close()

    # Irreducible fixed constraint (oversized user requirement) must block explicitly.
    irreducible_path = CASES / "r2c-capacity" / "irreducible.sqlite"
    irreducible = JITContextManager(ContextStore.sqlite(irreducible_path), ContextSettings(
        target_tokens=2000, soft_limit_tokens=1500, reserve_tokens=512, tool_preview_chars=3000),
        task_id="IRREDUCIBLE", owner="cap")
    irreducible.start_task(task_id="IRREDUCIBLE", goal="capacity", constraints=["keep API"],
                           acceptance=["ok"], user_prompt="capacity test",
                           instruction_event_id="cap-irreducible",
                           first_step={"id": "S1", "objective": "load", "checks": []})
    t0 = time.monotonic()
    try:
        assembly = irreducible.before_request(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": synthetic_text(3000, "IRREDUCIBLE_REQ", 5)}], [], 1)
        irreducible_result = {"outcome": "assembled_unexpectedly",
                              "estimated_tokens": assembly.metrics["estimated_input_tokens"]}
    except Exception as exc:
        irreducible_result = {"outcome": "blocked", "exception": type(exc).__name__,
                              "reason": str(exc)[:240], "metrics": getattr(exc, "metrics", {}),
                              "elapsed_ms": round((time.monotonic() - t0) * 1000, 1)}
    irreducible.store.close()

    write("t06-capacity.json", {
        "fixture_and_degradation_ms": round((time.monotonic() - total_started) * 1000, 1),
        "runs": pressure,
        "irreducible_fixed_constraint": irreducible_result,
    })


if __name__ == "__main__":
    main()
