"""T09: 100-file locality and repeated-read probe (isolated driver)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = HERE.parent
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ScriptedClient, ContextSettings, ContextStore, JITContextManager, LocalSandboxClient,
    reply_tool, reply_text, run_tool_loop, synthetic_text, token_breakdown, write_jsonl,
)
from super_agent.tools import create_tool_registry, make_context  # noqa: E402
from super_agent.tools.builtin.artifacts import close_artifacts  # noqa: E402
from super_agent.runtime.context.tools import register_context_tools  # noqa: E402
from super_agent.runtime import direct_model_executor as dm  # noqa: E402


def one(enabled: bool) -> dict:
    case = RUN / "cases" / "locality" / ("on" if enabled else "off")
    case.mkdir(parents=True, exist_ok=True)
    files = {}
    versions = {}
    for index in range(100):
        name = f"f{index:03d}.py"
        text = synthetic_text(300, f"FILE_{index}", index)
        files[name] = text.encode("utf-8")
        versions[name] = hashlib.sha256(files[name]).hexdigest()[:12]
    sandbox = LocalSandboxClient()
    sid = sandbox.create_sandbox(image="mock", timeout_seconds=300, env={}, network_policy="deny_all")
    sandbox.upload_files(sid, files)
    store = None
    manager = None
    ctx = None
    actual_reads = []
    turns = []
    for index in range(50):
        if index < 20:
            turns.append(("read_file", {"path": f"f{index % 10:03d}.py"}))
        elif index < 35:
            turns.append(("read_file", {"path": f"f{index:03d}.py"}))
        elif index < 45:
            turns.append(("search_text", {"query": "NO_SUCH_SYMBOL"}))
        elif index < 49:
            turns.append(("write_file", {"path": "f000.py",
                                         "content": files["f000.py"].decode() + f"# edit {index}\n"}))
            versions["f000.py"] = hashlib.sha256(
                (files["f000.py"].decode() + f"# edit {index}\n").encode()).hexdigest()[:12]
        else:
            turns.append(None)
    raw_replies = [reply_tool(turn, turn=i) if turn else reply_text("done", turn=i)
                   for i, turn in enumerate(turns)]
    scripted = [lambda messages, index, reply=reply: reply for reply in raw_replies]
    try:
        registry = create_tool_registry()
        ctx = make_context(
            task_id=f"locality-{int(enabled)}", sandbox_id=sid, sandbox_client=sandbox,
            permissions={"workspace.read", "workspace.write", "commands.run"},
            deadline=time.monotonic() + 600, cancelled=lambda: False,
            heartbeat=lambda **kw: None, baseline_files=files,
        )
        if enabled:
            store = ContextStore.sqlite(case / "context.sqlite")
            manager = JITContextManager(store, ContextSettings(tool_preview_chars=4000),
                                        task_id=f"locality-{int(enabled)}", owner="locality")
            manager.start_task(task_id=f"locality-{int(enabled)}", goal="locality", constraints=[],
                               acceptance=[], user_prompt="read files",
                               instruction_event_id=f"loc-{int(enabled)}",
                               first_step={"id": "S1", "objective": "read"})
            register_context_tools(registry, manager=manager, context=ctx)
        tools = registry.get_tool_schemas(ctx)
        client = ScriptedClient(scripted)

        def invoke(name, args):
            if name == "read_file":
                actual_reads.append({"path": args.get("path"), "version": versions.get(args.get("path"))})
            return dm.serialize_for_model(registry.execute(name, args, ctx))

        result = run_tool_loop(
            client=client, system_prompt=dm._build_system_prompt(tools, writable=True),
            user_prompt="locality probe", tools=tools, execute_tool=invoke,
            max_steps=50, deadline=time.monotonic() + 600, context_manager=manager,
        )
        model_reads = []
        for request in client.requests:
            for message in request["messages"]:
                if message.get("role") == "assistant":
                    for call in message.get("tool_calls") or []:
                        if call["function"]["name"] == "read_file":
                            try:
                                args = json.loads(call["function"]["arguments"])
                            except ValueError:
                                continue
                            model_reads.append({"path": args.get("path"),
                                                "version": versions.get(args.get("path"))})
        keys = [(r["path"], r["version"]) for r in model_reads]
        repeated = len(keys) - len(set(keys))
        recall_calls = sum(
            1 for request in client.requests for message in request["messages"]
            if message.get("role") == "assistant"
            for call in (message.get("tool_calls") or [])
            if call["function"]["name"] == "memory_search"
        )
        rows = token_breakdown(client.requests)
        return {
            "mode": "jit_on" if enabled else "jit_off",
            "files": 100, "turns": result["steps"], "status": result["status"],
            "model_read_requests": len(model_reads),
            "actual_file_reads": len(actual_reads),
            "repeated_reads_same_path_version": repeated,
            "repeated_after_version_change": sum(1 for i, k in enumerate(keys) if k in keys[:i] and k[0] == "f000.py"),
            "memory_search_calls": recall_calls,
            "invalid_recall_calls": recall_calls if recall_calls and enabled else None,
            "cumulative_input_tokens": sum(r["total_input_tokens"] for r in rows),
            "input_bytes": sum(r["input_bytes"] for r in rows),
            "per_turn": rows,
        }
    finally:
        if ctx:
            close_artifacts(ctx)
        if store:
            store.close()
        sandbox.close()


def main():
    rows = [one(False), one(True)]
    (RUN / "raw" / "t09-locality.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    write_jsonl(RUN / "raw" / "locality-events.jsonl", [
        {"mode": row["mode"], "event": "read", **item}
        for row in rows for item in row["per_turn"]
    ])
    print([(r["mode"], r["turns"], r["repeated_reads_same_path_version"],
            r["cumulative_input_tokens"]) for r in rows])


if __name__ == "__main__":
    main()
