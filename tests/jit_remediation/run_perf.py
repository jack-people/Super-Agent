"""T07-T09: paired offline context-growth and locality experiments."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = HERE.parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ROOT, ContextSettings, ContextStore, JITContextManager, LocalSandboxClient,
    ScriptedClient, config_for, reply_tool, reply_text, run_tool_loop, synthetic_text,
    token_breakdown, write_jsonl, write_line_chart,
)
from super_agent.tools import create_tool_registry, make_context  # noqa: E402
from super_agent.tools.builtin.artifacts import close_artifacts  # noqa: E402
from super_agent.runtime.context.tools import register_context_tools  # noqa: E402
from super_agent.runtime import direct_model_executor as dm  # noqa: E402

RAW = RUN / "raw"
CHARTS = RUN / "charts"
CASES = RUN / "cases"
PROFILES = {"P01": (5, 1), "P02": (10, 2), "P03": (20, 4),
            "P04": (30, 6), "P05": (50, 10), "P06": (100, 20)}
SIZES = (500, 3000, 2000, 500, 3000)


def fixtures(folder: Path, seed: int) -> dict[str, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    for category, size in enumerate(SIZES):
        for idx in range(10):
            name = f"f{category}_{idx:02d}.py"
            text = synthetic_text(size, f"LOAD_{category}_{idx}", seed + category * 100 + idx)
            (folder / name).write_text(text, encoding="utf-8")
            files[name] = text.encode("utf-8")
    return files


def one_run(profile: str, enabled: bool, repeat: int) -> dict:
    turns, steps = PROFILES[profile]
    case = CASES / "perf" / f"{profile}-{int(enabled)}-{repeat}"
    files = fixtures(case, 20261215 + repeat)
    sandbox = LocalSandboxClient()
    store = None
    manager = None
    ctx = None
    scripted_turns = []
    for index in range(turns - 1):
        category = index % len(SIZES)
        name = f"f{category}_{index % 10:02d}.py"
        scripted_turns.append(lambda messages, i, name=name: reply_tool(
            ("read_file", {"path": name}), turn=i))
    scripted_turns.append(lambda messages, i: reply_text("profile complete", turn=i))
    try:
        sid = sandbox.create_sandbox(image="mock", timeout_seconds=300, env={}, network_policy="deny_all")
        sandbox.upload_files(sid, files)
        cfg = config_for(case / "repo", enabled=enabled, max_steps=turns, timeout=600)
        registry = create_tool_registry()
        ctx = make_context(
            task_id=f"{profile}-{int(enabled)}-{repeat}", sandbox_id=sid, sandbox_client=sandbox,
            permissions={"workspace.read", "workspace.write", "commands.run", "checks.run"},
            deadline=time.monotonic() + 600, cancelled=lambda: False,
            heartbeat=lambda **kw: None, baseline_files=files,
        )
        if enabled:
            store = ContextStore.sqlite(case / "context.sqlite")
            manager = JITContextManager(
                store, ContextSettings(target_tokens=16000, soft_limit_tokens=12000,
                                       reserve_tokens=4096, tool_preview_chars=4000),
                task_id=f"{profile}-{int(enabled)}-{repeat}", owner="perf")
            manager.start_task(
                task_id=f"{profile}-{int(enabled)}-{repeat}", goal=f"performance {profile}",
                constraints=["keep existing API stable"], acceptance=["paired replay completed"],
                user_prompt=f"Read files and finish {profile}",
                instruction_event_id=f"perf-{profile}-{repeat}",
                first_step={"id": "S1", "objective": "read fixtures", "requires": [], "checks": []},
            )
            register_context_tools(registry, manager=manager, context=ctx)
        tools = registry.get_tool_schemas(ctx)
        client = ScriptedClient(scripted_turns)
        started = time.time()
        result = run_tool_loop(
            client=client,
            system_prompt=dm._build_system_prompt(tools, writable=False),
            user_prompt=f"Read files and finish {profile}",
            tools=tools,
            execute_tool=lambda name, args: dm.serialize_for_model(registry.execute(name, args, ctx)),
            max_steps=turns, deadline=time.monotonic() + 600,
            context_manager=manager,
        )
        elapsed = time.time() - started
        rows = token_breakdown(client.requests)
        loaded_ids = [item for metrics in result.get("context_metrics") or [] for item in metrics.get("loaded", [])]
        released_ids = [item for metrics in result.get("context_metrics") or [] for item in metrics.get("released", [])]
        def token_sum(ids):
            if not enabled or store is None:
                return None
            return sum(store.get_info(i).est_tokens for i in set(ids) if store.get_info(i))
        metrics = []
        cumulative = 0
        for row in rows:
            cumulative += row["total_input_tokens"]
            metrics.append({
                "run_id": f"{profile}-{int(enabled)}-{repeat}",
                "task_id": f"{profile}-{int(enabled)}-{repeat}",
                "mode": "jit_on" if enabled else "jit_off",
                "profile": profile, "repeat": repeat,
                "step_id": "S1", "turn": row["turn"],
                "system_tokens": row["system_tokens"],
                "task_state_tokens": row["task_state_tokens"] if enabled else None,
                "tool_definition_tokens": row["tool_definition_tokens"],
                "history_tokens": row["history_tokens"],
                "memory_index_tokens": row["memory_index_tokens"] if enabled else None,
                "tool_result_tokens": row["tool_result_tokens"],
                "protocol_tokens": row["protocol_tokens"],
                "total_input_tokens": row["total_input_tokens"],
                "cumulative_input_tokens": cumulative,
                "input_bytes": row["input_bytes"],
                "released_tokens": token_sum(released_ids) if enabled else None,
                "reloaded_tokens": token_sum([i for i in loaded_ids if loaded_ids.count(i) > 1]) if enabled else None,
                "memory_item_count": len(store.list_info(manager.task_id)) if enabled else None,
                "active_memory_count": len(store.workset(manager.task_id, "S1")) if enabled else None,
                "step_completed": bool(store.get_state(manager.task_id).completed_refs) if enabled else False,
            })
        return {
            "profile": profile, "enabled": enabled, "repeat": repeat,
            "planned_turns": turns, "completed_turns": result["steps"],
            "status": result["status"], "elapsed_s": round(elapsed, 3),
            "final_input_tokens": rows[-1]["total_input_tokens"] if rows else None,
            "peak_input_tokens": max((r["total_input_tokens"] for r in rows), default=None),
            "cumulative_input_tokens": sum(r["total_input_tokens"] for r in rows),
            "metrics": metrics,
        }
    finally:
        if ctx:
            close_artifacts(ctx)
        if store:
            store.close()
        sandbox.close()


def main():
    results = []
    for profile in PROFILES:
        for enabled in (False, True):
            for repeat in range(1, 4):
                result = one_run(profile, enabled, repeat)
                results.append(result)
                print(profile, "on" if enabled else "off", repeat, result["completed_turns"],
                      result["cumulative_input_tokens"], flush=True)
    (RAW / "performance-runs.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    write_jsonl(RAW / "turn-metrics-perf.jsonl", [row for result in results for row in result["metrics"]])

    summary = []
    for profile in PROFILES:
        off = [r for r in results if r["profile"] == profile and not r["enabled"]]
        on = [r for r in results if r["profile"] == profile and r["enabled"]]
        off_cum = sorted(r["cumulative_input_tokens"] for r in off)
        on_cum = sorted(r["cumulative_input_tokens"] for r in on)
        saving = 1 - (on_cum[1] / off_cum[1]) if off_cum[1] else None
        summary.append({
            "profile": profile, "planned_turns": PROFILES[profile][0],
            "off_success": sum(r["status"] == "completed" for r in off), "off_total": len(off),
            "on_success": sum(r["status"] == "completed" for r in on), "on_total": len(on),
            "off_cumulative_median": off_cum[1], "off_range": [off_cum[0], off_cum[2]],
            "on_cumulative_median": on_cum[1], "on_range": [on_cum[0], on_cum[2]],
            "cumulative_saving": saving,
            "off_final_median": sorted(r["final_input_tokens"] for r in off)[1],
            "on_final_median": sorted(r["final_input_tokens"] for r in on)[1],
            "off_peak_median": sorted(r["peak_input_tokens"] for r in off)[1],
            "on_peak_median": sorted(r["peak_input_tokens"] for r in on)[1],
        })
    (RAW / "performance-summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    # Crossover analysis on P06 (longest profile), using medians across repeats.
    def p06(mode):
        rows = [r["metrics"] for r in results if r["profile"] == "P06" and r["enabled"] == mode]
        keys = ("cumulative_input_tokens", "total_input_tokens", "task_state_tokens",
                "tool_definition_tokens", "history_tokens", "tool_result_tokens", "memory_index_tokens")
        return [
            {key: sorted((m[key] or 0) for m in turn_rows)[len(turn_rows) // 2] for key in keys}
            for turn_rows in zip(*rows)
        ]
    off, on = p06(False), p06(True)
    crossover = next((i + 1 for i in range(min(len(off), len(on)))
                      if on[i]["cumulative_input_tokens"] < off[i]["cumulative_input_tokens"]), None)
    (RAW / "t08-crossover.json").write_text(json.dumps({
        "profile": "P06", "crossover_turn": crossover,
        "tested_turns": len(off),
        "off_cumulative_final": off[-1]["cumulative_input_tokens"] if off else None,
        "on_cumulative_final": on[-1]["cumulative_input_tokens"] if on else None,
        "mean_tool_definition_tokens": {
            "off": sum(r["tool_definition_tokens"] for r in off) / max(1, len(off)),
            "on": sum(r["tool_definition_tokens"] for r in on) / max(1, len(on))},
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # Four PNG charts; series order/colors documented in the report.
    p06_on = [r for r in results if r["profile"] == "P06" and r["enabled"]][1]
    p06_off = [r for r in results if r["profile"] == "P06" and not r["enabled"]][1]
    write_line_chart(CHARTS / "context-growth.png", [
        [m["total_input_tokens"] for m in p06_off["metrics"]],
        [m["total_input_tokens"] for m in p06_on["metrics"]],
    ])
    write_line_chart(CHARTS / "cumulative-tokens.png", [
        [m["cumulative_input_tokens"] for m in p06_off["metrics"]],
        [m["cumulative_input_tokens"] for m in p06_on["metrics"]],
    ])
    write_line_chart(CHARTS / "memory-reclamation.png", [
        [m["released_tokens"] or 0 for m in p06_on["metrics"]],
        [m["reloaded_tokens"] or 0 for m in p06_on["metrics"]],
    ])
    write_line_chart(CHARTS / "context-composition.png", [
        [m[k] for m in p06_off["metrics"]] for k in
        ("system_tokens", "tool_definition_tokens", "history_tokens", "tool_result_tokens")
    ] + [[m[k] for m in p06_on["metrics"]] for k in
         ("task_state_tokens", "tool_definition_tokens", "history_tokens", "tool_result_tokens")])
    print("charts written")


if __name__ == "__main__":
    main()
