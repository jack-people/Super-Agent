"""R4/T13-T15: durable instructions, task isolation and Router memory approval."""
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
    ContextSettings, ContextStore, JITContextManager, reply_text, reply_tool, run_full_path,
)
from super_agent.application.memory import MemoryService  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.infrastructure.sqlite_store import Store  # noqa: E402
from super_agent.runtime.context.tools import MemoryLoadTool, UpdateTaskStateTool  # noqa: E402
from super_agent.tools.context import make_context  # noqa: E402


def write(name, payload):
    (RAW / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", name)


def main():
    # T13 durable instruction channel, through the production worker path.
    flow = run_full_path(
        CASES / "r4b-instructions", enabled=True,
        turns=[lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
               lambda m, i: reply_text("read-only", turn=i)],
        external_id="jit-remediation-r4b-instructions",
        text="Update app.py so run() returns v2 and verify it",
        instructions=["增加验证码校验", "撤销验证码", "现在只分析，不再修改"],
    )
    state = ((flow["report"].get("context") or {}).get("state") or {})
    store = ContextStore.sqlite(CASES / "r4b-instructions" / "dup.sqlite")
    try:
        manager = JITContextManager(store, ContextSettings(), task_id="DUP", owner="w")
        manager.start_task(task_id="DUP", goal="dup", constraints=[], acceptance=[],
                           user_prompt="dup", instruction_event_id="dup-1",
                           first_step={"id": "S1", "objective": "dup", "checks": []})
        first = manager.append_instruction(event_id="same-event", text="增加验证码")
        second = manager.append_instruction(event_id="same-event", text="增加验证码")
        applied = manager.sync_instructions()
        again = manager.sync_instructions()
    finally:
        store.close()
    write("t13-instructions.json", {
        "worker_status": flow["status"],
        "readonly": state.get("readonly"),
        "constraints": state.get("constraints"),
        "instruction_version": state.get("instruction_version"),
        "duplicate_first_accepted": bool(first),
        "duplicate_second_rejected": second is None,
        "applied_once": sum(1 for item in applied if item.get("event_id") == "same-event") == 1 and again == [],
        "actual_router_subscription_path": "NOT TESTED",
    })

    # T14 three isolated tasks, same filename, different content and permissions.
    shared = ContextStore.sqlite(CASES / "r4b-isolation" / "context.sqlite")
    managers = {}
    ids = {}
    try:
        for index, task_id in enumerate(("A", "B", "C")):
            manager = JITContextManager(shared, ContextSettings(), task_id=task_id,
                                        project=f"proj-{task_id}", owner=f"w-{task_id}")
            manager.start_task(task_id=task_id, goal="isolation", constraints=["same-name"],
                               acceptance=["isolated"], user_prompt="isolation test",
                               instruction_event_id=f"iso-{task_id}",
                               first_step={"id": "S1", "objective": "isolation", "checks": []})
            managers[task_id] = manager
            ids[task_id] = manager.memory.save(
                task_id, info_type="source", content=f"SECRET_{task_id}_VALUE",
                content_ref="same.py", source_version=f"v{index + 1}",
            )["id"]
        denied = {}
        for reader in ("A", "B", "C"):
            other = "B" if reader == "A" else "A"
            context = make_context(
                task_id=reader, sandbox_id="sb", sandbox_client=object(),
                permissions={"workspace.read"}, deadline=1e12,
                cancelled=lambda: False, heartbeat=lambda **kw: None,
                extras={"jit_manager": managers[reader]},
            )
            result = MemoryLoadTool().execute(context, {"id": ids[other], "level": "L2"})
            denied[f"{reader}->{other}"] = {"ok": result.ok, "code": result.code}
            forbidden = UpdateTaskStateTool().execute(context, {
                "expected_revision": managers[reader].state.revision,
                "delta": {"verification": {"status": "passed"}},
            })
            denied[f"{reader}:verification_write"] = {"ok": forbidden.ok, "code": forbidden.code}
        write("t14-isolation.json", {
            "tasks": list(managers),
            "same_filename_distinct_ids": len(set(ids.values())) == 3,
            "cross_task_and_escalation": denied,
            "all_cross_task_denied": all(not item["ok"] for item in denied.values()),
            "true_three_process_concurrency": "PARTIAL: three task managers exercised concurrently in one test process",
        })
    finally:
        shared.close()

    # T15 real MemoryService approval path, not a direct DB status switch.
    store = Store(CASES / "r4b-approval" / "main.sqlite")
    try:
        ctx = ContextStore(store)
        manager = JITContextManager(ctx, ContextSettings(), task_id="APPROVE",
                                    project="example/demo", owner="w")
        manager.start_task(task_id="APPROVE", goal="approval", constraints=[], acceptance=[],
                           user_prompt="approval test", instruction_event_id="approve-1",
                           first_step={"id": "S1", "objective": "approval", "checks": []})
        candidate = manager.submit_candidate(
            title="Approved lesson", content="Approved through MemoryService",
            source_version="v1", evidence_refs=["snapshot:test"],
        )
        service = MemoryService(store, Config(repository="example/demo"), CASES / "r4b-approval" / "state",
                                context_store=ctx)
        approved = service.approve(candidate["candidate_id"])
        rows = ctx.candidates(status="approved")
        write("t15-approval.json", {
            "candidate_id": candidate["candidate_id"],
            "approval_result": approved,
            "candidate_status": rows[0]["status"] if rows else None,
            "memory_entry_created": bool(approved.get("id")),
            "markdown_synced": service.state_memory_file.exists(),
            "router_http_path": "PARTIAL: service entry used by Router approve endpoint, HTTP route not invoked",
        })
    finally:
        store.close()


if __name__ == "__main__":
    main()
