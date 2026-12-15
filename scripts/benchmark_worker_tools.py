"""Run from a trusted source checkout, with the same driver for each revision."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path.cwd()))
from super_agent.runtime import direct_model_executor as dm
from super_agent.runtime.model_worker import run_tool_loop

MODERN = hasattr(dm, "create_tool_registry")
FILES = {
    "calc.py": "def add(a, b):\n    return a - b\n",
    "settings.py": "".join(f"OPTION_{i} = {i}\n" for i in range(90)) + "LIMIT = 3\n",
    "api.py": "VERSION = 1\n", "client.py": "VERSION = 1\n",
    "catalog.py": "class Catalog:\n    def lookup(self, key):\n        return key\n",
    "untouched.txt": "unchanged\n",
}
CASES = {
    "bug": ("In calc.py change only the subtraction in add to addition.", {"calc.py": ("a - b", "a + b")}),
    "local": ("In settings.py change only LIMIT from 3 to 5.", {"settings.py": ("LIMIT = 3", "LIMIT = 5")}),
    "multi": ("In api.py and client.py change only VERSION from 1 to 2.",
              {p: ("VERSION = 1", "VERSION = 2") for p in ("api.py", "client.py")}),
    "inspect": ("Locate the lookup definition. Answer only filename:line using 1-based line numbers.", {}),
}
# Fixed JIT samples: same files, same driver and same order for OFF/ON runs.
_LONG_NOISE = "CONSTRAINT: keep repository API stable. " * 420
JIT_CASES = {
    "jit_short": ("In calc.py change only the subtraction in add to addition.", {"calc.py": ("a - b", "a + b")}),
    "jit_cross_file": ("In api.py and client.py change only VERSION from 1 to 2.",
                       {p: ("VERSION = 1", "VERSION = 2") for p in ("api.py", "client.py")}),
    "jit_long": ("Locate the lookup definition. Answer only filename:line using 1-based line numbers. "
                 + _LONG_NOISE, {}),
    "jit_midchange": ("Locate the lookup definition. Then only analyse; do not modify any file. "
                      + _LONG_NOISE, {}),
}


def _case_prompt(case):
    return (CASES if case in CASES else JIT_CASES)[case][0]


def _case_edits(case):
    return (CASES if case in CASES else JIT_CASES)[case][1]


class Replay:
    """Deterministic strategy, not a simulation of model quality or provider token counts."""
    def __init__(self, edits):
        self.turns = []
        self.input_bytes = self.output_bytes = 0
        if not edits:
            self.turns = [[("find_symbol", {"name": "lookup"})]] if MODERN else [
                [("list_files", {})], [("read_file", {"path": "catalog.py"})]]
            return
        self.turns.append([("read_file", {"path": p}) for p in edits])
        updates = []
        for path, (old, new) in edits.items():
            if MODERN:
                updates.append(dict(path=path, expected_sha256=hashlib.sha256(FILES[path].encode()).hexdigest(),
                                    old_text=old, new_text=new))
            else:
                updates.append(dict(path=path, content=FILES[path].replace(old, new)))
        if MODERN and len(edits) > 1:
            changes = [{"op": "edit", "path": u["path"], "expected_sha256": u["expected_sha256"],
                        "edits": [{"old_text": u["old_text"], "new_text": u["new_text"]}]} for u in updates]
            self.turns.append([("apply_patch", {"changes": changes})])
        else:
            self.turns.append([("edit_file" if MODERN else "write_file", u) for u in updates])

    def complete(self, messages, tools):
        self.input_bytes += len(json.dumps([messages, tools], ensure_ascii=False).encode())
        calls = self.turns.pop(0) if self.turns else []
        locate = any("Locate" in str(m.get("content") or "") for m in messages)
        response = {"content": "" if calls else "catalog.py:2" if locate else "Done",
                    "tool_calls": [{"id": f"{len(messages)}_{i}", "name": name, "arguments": json.dumps(args)}
                                   for i, (name, args) in enumerate(calls)]}
        self.output_bytes += len(json.dumps(response).encode())
        return response


def run_case(case, live=None, budget=None, jit=None):
    prompt, edits = _case_prompt(case), _case_edits(case)
    writable = bool(edits)
    files = {p: text.encode() for p, text in FILES.items()}
    if live:
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient
        sandbox = OpenSandboxSdkClient(domain=live.opensandbox_domain,
                                        api_key=os.environ.get(live.opensandbox_api_key_env, ""))
        model = dm.OpenAICompatibleChatClient(endpoint=live.evaluator_endpoint, model=live.executor_model,
                    api_key=os.environ[live.evaluator_api_key_env], thinking=True, max_tokens=1536, timeout=60)
    else:
        from tests.test_direct_model_executor import LocalSandboxClient
        sandbox = LocalSandboxClient()
        model = Replay(edits)
    sid = ctx = None
    jit_tmp = jit_store = jit_manager = None
    if jit and MODERN:
        from super_agent.runtime.context.config import ContextSettings
        from super_agent.runtime.context.manager import JITContextManager
        from super_agent.runtime.context.storage import ContextStore
        from super_agent.runtime.context.tools import register_context_tools

        jit_tmp = TemporaryDirectory(prefix="sa-jit-bench-")
        jit_store = ContextStore.sqlite(Path(jit_tmp.name) / "context.sqlite")
        jit_manager = JITContextManager(jit_store, ContextSettings(), task_id=case, project="benchmark",
                                        owner=f"replay-{case}")
        jit_manager.start_task(
            task_id=case, goal=prompt, constraints=["keep repository API stable"],
            acceptance=["replay assertions pass"], user_prompt=prompt,
            instruction_event_id=f"bench:{case}",
            first_step={"id": "S1", "objective": prompt, "requires": [], "checks": []},
        )
    try:
        sid = sandbox.create_sandbox(image=live.opensandbox_image if live else "mock", timeout_seconds=240,
                                     env={}, network_policy="deny_all")
        sandbox.upload_files(sid, files)
        deadline = time.monotonic() + 180
        if MODERN:
            registry = dm.create_tool_registry()
            grants = {"workspace.read"}
            if writable:
                grants.update({"workspace.write", "commands.run", "checks.run"})
            ctx = dm.make_context(task_id=case, sandbox_id=sid, sandbox_client=sandbox, permissions=grants,
                                  deadline=deadline, cancelled=lambda: False, heartbeat=lambda **kw: None,
                                  baseline_files=files, extras={"check_image": live.opensandbox_image if live else "mock"})
            if jit_manager is not None:
                register_context_tools(registry, manager=jit_manager, context=ctx)
            tools = registry.get_tool_schemas(ctx)
            system = dm._build_system_prompt(tools, writable=writable)
            def invoke(name, args):
                return dm.serialize_for_model(registry.execute(name, args, ctx))
        else:
            executor = object.__new__(dm.DirectModelExecutor)
            executor.client = sandbox
            tools = dm._tool_specs(writable)
            system = dm._SYSTEM_PROMPT_WRITABLE if writable else dm._SYSTEM_PROMPT_READONLY
            invoke = executor._tool_executor(sid, writable=writable, deadline=deadline)
        started = time.monotonic()
        result = run_tool_loop(client=model, system_prompt=system, user_prompt=prompt, tools=tools,
                               execute_tool=invoke, max_steps=8, deadline=deadline, budget=budget,
                               context_manager=jit_manager)
        elapsed = round(time.monotonic() - started, 3)
        actual = {p: base64.b64decode(b) for p, b in sandbox.download_changes(sid)["files"].items()}
        expected = dict(files)
        for p, pair in edits.items():
            expected[p] = FILES[p].replace(*pair).encode()
        stray = sum(actual.get(p) != files.get(p) for p in (actual.keys() | files.keys()) - edits.keys())
        def evidence_text(raw):
            try:
                parsed = json.loads(raw)
                return str(parsed.get("preview", raw)) if isinstance(parsed, dict) else raw
            except ValueError:
                return raw

        evidence = [evidence_text(m["content"]) for m in result["messages"] if m["role"] == "tool"]
        located = any("lookup" in s and ("2: " in s or '"line":2' in s) for s in evidence)
        checks = [actual.get(p) == expected[p] for p in edits] or [located and result["final_text"].strip() == "catalog.py:2"]
        return {"case": case, "accepted": result["status"] == "completed" and all(checks) and not stray,
                "status": result["status"], "assertions": len(checks), "passed": sum(checks),
                "steps": result["steps"], "calls": result["tool_calls"], "elapsed_s": elapsed,
                "unexpected_files": stray, "input_bytes": getattr(model, "input_bytes", None),
                "output_bytes": getattr(model, "output_bytes", None),
                "input_tokens": result["prompt_tokens"] if live else None,
                "output_tokens": result["completion_tokens"] if live else None,
                "estimated_usd": budget.snapshot()["task_estimated_usd"] if budget else None,
                "jit_enabled": jit_manager is not None,
                "estimated_input_tokens": sum(m.get("estimated_input_tokens", 0)
                                              for m in result.get("context_metrics") or []) or None,
                "context_turns": len(result.get("context_metrics") or []) or None,
                "loaded_refs": sorted({i for m in result.get("context_metrics") or []
                                       for i in m.get("loaded", [])}),
                "released_refs": sorted({i for m in result.get("context_metrics") or []
                                         for i in m.get("released", [])}),
                "tool_pairing_ok": (result.get("tool_pairing") or {}).get("ok")}
    finally:
        if jit_store is not None:
            jit_store.close()
        if jit_tmp is not None:
            jit_tmp.cleanup()
        if ctx:
            dm.close_artifacts(ctx)
        try:
            if sid:
                sandbox.delete_sandbox(sid)
        finally:
            sandbox.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-config", type=Path, help="Opt into paid model calls with real OpenSandbox")
    parser.add_argument("--ledger", type=Path, help="Shared budget ledger for both revisions")
    parser.add_argument("--suite", choices=("core", "jit"), default="core",
                        help="core = original four cases; jit = four long/context samples")
    parser.add_argument("--jit", action="store_true", help="Enable the context manager for this run")
    args = parser.parse_args()
    config = None
    if args.live_config:
        from super_agent.config import Config
        from super_agent.runtime.worker_budget import WorkerBudget
        if not args.ledger:
            parser.error("Live evaluation requires a shared --ledger")
        raw = json.loads(args.live_config.read_text(encoding="utf-8-sig"))
        config = Config(**{k: raw[k] for k in ("executor_model", "evaluator_endpoint", "evaluator_api_key_env",
            "opensandbox_domain", "opensandbox_image", "opensandbox_api_key_env")},
            executor_task_tokens=25000, executor_task_usd=0.0125, executor_daily_usd=0.10,
            executor_input_usd_per_million=0.30, executor_output_usd_per_million=1.20)
        if config.executor_model != "deepseek-v4-flash" or config.evaluator_endpoint != "https://api.deepseek.com":
            parser.error("Live price assumptions require the Flash configuration")
    label = "registry" if MODERN else "legacy"
    samples = sorted(CASES if args.suite == "core" else JIT_CASES)
    rows = []
    for case in samples:
        budget = WorkerBudget(args.ledger, label + "-" + case, config) if config else None
        rows.append(run_case(case, config, budget, jit=args.jit))
    print(json.dumps({"mode": "live" if config else "replay", "variant": label,
                      "suite": args.suite, "jit_enabled": bool(args.jit), "results": rows}, indent=2))
