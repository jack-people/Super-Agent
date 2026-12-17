"""Run isolated synthetic Worker samples using the project test doubles."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_direct_model_executor as dm


def sample(case, context, readonly=False):
    with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        traces = root / "traces"
        fixture = dm.DirectModelExecutorTests()
        old = os.environ.get("SA_TIMING_DIR")
        os.environ["SA_TIMING_DIR"] = str(traces)
        try:
            if case == "repair":
                fixture.test_independent_failure_repaired_in_same_worktree()
            else:
                config = fixture._config(root / "repo", context_management_enabled=context,
                                         mandate_permissions=("workspace.read",) if readonly else
                                         ("workspace.read", "workspace.write", "checks.run"))
                calls = {"answer": [], "read": [("read_file", {"path": "app.py"})],
                         "write": [("write_file", {"path": "new.py", "content": "x = 1"}),
                                   ("run_check", {"profile": "python_compile"})]}[case]
                chat = dm.FakeChatClient([dm._reply_tool(call) for call in calls] + [dm._reply_text("Done")])
                fixture._run(root, config, chat)
        finally:
            if old is None:
                del os.environ["SA_TIMING_DIR"]
            else:
                os.environ["SA_TIMING_DIR"] = old
        path, = traces.glob("*.json")
        events = json.loads(path.read_text())["events"]
        names = [e["event"] for e in events]
        if not names.index("sandbox_ready") < names.index("model_request") < names.index("model_response"):
            raise RuntimeError("unexpected startup order")
        if names[-1] != "finish_done" or names.count("sandbox_created") != names.count("sandbox_released"):
            raise RuntimeError("incomplete sample")
        return {"case": case, "readonly": readonly, "events": events}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--cases", nargs="+", default=["answer", "read", "write", "repair"])
    parser.add_argument("--context", action="store_true")
    parser.add_argument("--readonly", action="store_true")
    args = parser.parse_args()
    os.environ.update(GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")
    if args.readonly and set(args.cases) - {"answer", "read"} or args.context and "repair" in args.cases:
        parser.error("select compatible cases with --cases")
    from super_agent.application.engine import Engine
    original = Engine.claim

    def claim(*a, **kw):
        task = original(*a, **kw)
        if task:
            task["_timing_claim"] = time.perf_counter()
        return task

    with patch.object(Engine, "claim", claim):
        for i in range(args.samples):
            for case in args.cases:
                print(json.dumps(sample(case, args.context, args.readonly)), flush=True)
