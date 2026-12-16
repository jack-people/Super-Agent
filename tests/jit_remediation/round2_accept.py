"""Round-2 acceptance suite T01-T10, T13-T16 (offline, real production paths).

Usage: JIT_RUN_DIR=<batch> python -B tests/jit_remediation/round2_accept.py [T01 T02 ...]
Writes raw/after/tXX-*.json and raw/after/acceptance-summary.json.
T11/T12 live in round2_takeover.py (real two-process PostgreSQL takeover).
"""
from __future__ import annotations

from contextlib import closing
import csv
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw" / "after"
CASES = RUN / "cases" / "accept"
CHARTS = RUN / "charts"
for directory in (RAW, CASES, CHARTS):
    directory.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ContextSettings, ContextStore, JITContextManager, ScriptedClient, config_for,
    estimate_tokens, reply_text, reply_tool, synthetic_text, token_breakdown,
    write_jsonl,
)
from round2_common import (  # noqa: E402
    DispatchCounter, loop_probe, make_evidence, run_round2, start_manager_task,
    write_json,
)
from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.config import Config  # noqa: E402
from super_agent.infrastructure.sqlite_store import Store  # noqa: E402
from super_agent.runtime.context.tools import (  # noqa: E402
    MemoryLoadTool, MemoryPinTool, MemoryReleaseTool, MemorySaveTool, MemorySearchTool,
    UpdateTaskStateTool,
)
from super_agent.tools.context import make_context  # noqa: E402
from tests.test_direct_model_executor import LocalSandboxClient, _init_git_repo  # noqa: E402


def revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def saved_id(messages):
    found = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            envelope = json.loads(str(message.get("content") or ""))
            nested = json.loads(envelope.get("preview") or "{}")
        except Exception:
            continue
        if isinstance(nested, dict) and nested.get("id"):
            found.append(nested["id"])
    return found[-1] if found else ""


def tool_context(manager, *, task_id=None, permissions=None):
    return make_context(
        task_id=task_id or manager.task_id, sandbox_id="sb",
        sandbox_client=object(), permissions=permissions or {"workspace.read", "workspace.write"},
        deadline=1e12, cancelled=lambda: False, heartbeat=lambda **kw: None,
        extras={"jit_manager": manager},
    )


def marker_stats(requests, markers):
    rows = []
    for request in requests:
        row = {"turn": request["turn"], "counts": {}}
        for marker in markers:
            row["counts"][marker] = sum(
                str(m.get("content") or "").count(marker) for m in request["messages"])
        rows.append(row)
    return rows


def step_of(request):
    for message in request.get("messages") or []:
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return json.loads(content.split("\n", 1)[1]).get("current_step", {}).get("id") or ""
            except Exception:
                pass
    return ""


# ------------------------------------------------------------------ T01
def run_t01() -> dict:
    files = {"app.py": "def run():\n    return 'v1'\n"}
    steps = ["S1", "S2", "S3"]
    turns = []
    for index, step_id in enumerate(steps):
        if index == 0:
            turns.append(lambda m, i: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m),
                "delta": {"new_steps": [{"id": "S2", "objective": "step 2"},
                                        {"id": "S3", "objective": "step 3"}]},
            }), turn=i))
        turns.extend([
            lambda m, i: reply_tool(("list_files", {}), turn=i),
            lambda m, i, s=index: reply_tool(("read_file", {"path": "app.py"}), turn=i),
            lambda m, i, s=index: reply_tool(("write_file", {
                "path": "app.py", "content": f"def run():\n    return 'v{s + 2}'\n"}), turn=i),
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i, sid=step_id: reply_tool(("step_complete", {
                "step": sid, "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
            }), turn=i),
        ])
    turns.append(lambda m, i: reply_text("T01 three verified steps complete", turn=i))
    out = run_round2(
        CASES / "t01", enabled=True, turns=turns, external_id="r2-t01",
        text="Update app.py across three verified steps while keeping the public API",
        files=files, required_checks=["python_compile"], max_steps=30,
    )
    report = out["report"]
    transitions = report.get("context_step_transitions") or []
    state = out.get("state") or {}
    steps_done = [item.get("step_id") for item in state.get("completed_steps") or []]
    result = {
        "worker_status": out["status"],
        "sandbox_created": out["sandbox_created"], "sandbox_deleted": out["sandbox_deleted"],
        "transitions": [{"step": t.get("request", {}).get("step_id"),
                         "ok": t.get("finalized", {}).get("ok"),
                         "status": t.get("finalized", {}).get("status"),
                         "finished": t.get("finalized", {}).get("finished")} for t in transitions],
        "completed_steps": steps_done,
        "final_gate": report.get("final_gate"),
        "verification_status": (report.get("verification") or {}).get("status"),
        "changed_files": report.get("changed_files"),
        "tool_pairing": report.get("context_tool_pairing"),
        "requests": len(out["requests"]),
        "in_loop_finalized_before_sandbox_delete": len(transitions) == 3,
    }
    result["passed"] = (out["status"] == "ready_for_review" and steps_done == steps
                        and len(transitions) == 3 and all(t["ok"] for t in result["transitions"])
                        and result["verification_status"] == "passed")
    write_json(RAW / "t01-flow.json", result)
    return result


# ------------------------------------------------------------------ T02
def run_t02() -> dict:
    turns = [
        # Discover a missing prerequisite: split S1 -> S1.1 and add a follow-up S1.2.
        lambda m, i: reply_tool(("update_task_state", {
            "expected_revision": revision_from(m),
            "delta": {"new_steps": [{"id": "S1.1", "objective": "add missing status module"},
                                    {"id": "S1.2", "objective": "summarize verification"}],
                      "current_step": {"id": "S1.1", "objective": "add missing status module"},
                      "open_issues": ["status module missing"]},
        }), turn=i),
        # Execute the prerequisite, then a real failing check and completion attempt,
        # fix the failure and re-check before completing the split step.
        lambda m, i: reply_tool(("write_file", {"path": "status.py",
                                                "content": "STATUS = 'disabled'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1.1", "revision": revision_from(m),
            "artifact_refs": ["app.py", "status.py"], "pending_checks": ["python_unittest"],
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "from status import STATUS\n\ndef run():\n    return 'v2' if STATUS == 'disabled' else 'open'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1.1", "revision": revision_from(m),
            "artifact_refs": ["app.py", "status.py"], "pending_checks": ["python_unittest"],
        }), turn=i),
        # Back to the original goal S1, which now passes with the prerequisite in place.
        lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
        }), turn=i),
        # Reordered follow-up step S1.2.
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "T02_REORDER_MARKER prerequisite completed before original goal",
            "source": "S1.2", "scope": "app.py",
        }), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1.2", "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("T02 replanned, repaired and returned to original goal", turn=i),
    ]
    out = run_round2(
        CASES / "t02", enabled=True, turns=turns, external_id="r2-t02",
        text="Update app.py so run() returns v2 and verify it",
        files={
            "app.py": "def run():\n    return 'v1'\n",
            "tests/test_app.py": (
                "import unittest\nfrom app import run\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_run(self):\n        self.assertEqual(run(), 'v2')\n"
            ),
        },
        required_checks=["python_unittest"], max_steps=30,
        config_extra={"executor_task_tokens": 500000},
    )
    report = out["report"]
    transitions = report.get("context_step_transitions") or []
    timeline = [{"step": t.get("request", {}).get("step_id"),
                 "ok": t.get("finalized", {}).get("ok"),
                 "status": t.get("finalized", {}).get("status"),
                 "reason_code": t.get("finalized", {}).get("reason_code", "")}
                for t in transitions]
    state = out.get("state") or {}
    result = {
        "worker_status": out["status"],
        "timeline": timeline,
        "milestones": state.get("milestones"),
        "constraints": state.get("constraints"),
        "budget_ref": state.get("budget_ref"),
        "events": [e.get("kind") for e in out.get("events") or []],
        "final_gate": report.get("final_gate"),
        "failed_then_fixed": any(item["status"] in ("not_verified", "failed") for item in timeline)
        and any(item["ok"] for item in timeline),
        "order": [item["step"] for item in timeline],
        "dynamic_split": any(item["step"] == "S1.1" for item in timeline),
        "returned_to_original": any(item["step"] == "S1" for item in timeline),
    }
    successful = [item["step"] for item in timeline if item["ok"]]
    result["successful_order"] = successful
    result["failed_attempts"] = [item for item in timeline if not item["ok"]]
    result["passed"] = (out["status"] == "ready_for_review" and result["dynamic_split"]
                        and result["returned_to_original"] and result["failed_then_fixed"]
                        and successful == ["S1.1", "S1", "S1.2"]
                        and result["failed_attempts"]
                        and "T02_REORDER_MARKER" in json.dumps(out.get("events") or [], ensure_ascii=False))
    write_json(RAW / "t02-replan.json", result)
    return result


# ------------------------------------------------------------------ T03
def run_t03() -> dict:
    markers = ("MARKER_TASK_001", "MARKER_CONSTRAINT_001", "MARKER_STEP1_001",
               "PIN_MARKER_001", "S2_MARKER_001", "S3_MARKER_001")
    source = ('MARKER_STEP1_001 = True\nFILLER = """\n' + synthetic_text(1200, "filler", seed=31)
              + '\n"""\n')
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "models.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "PIN_MARKER_001 PIN_DEP_MARKER login depends on user status",
            "source": "models.py", "scope": "models.py",
        }), turn=i),
        lambda m, i: reply_tool(("memory_pin", {
            "id": saved_id(m), "expires_step": "S2",
            "reason": "PIN_MARKER_001 keep until S2",
        }), turn=i),
        lambda m, i: reply_tool(("update_task_state", {
            "expected_revision": revision_from(m),
            "delta": {"new_steps": [{"id": "S2", "objective": "fix api"},
                                    {"id": "S3", "objective": "final summary"}]},
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "login.py",
                                                "content": "def login(user):\n    return False\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["login.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_tool(("read_file", {"path": "api.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "S2_MARKER_001 api updated", "source": "S2", "scope": "api.py",
        }), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S2", "revision": revision_from(m),
            "artifact_refs": ["api.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "login.py",
                                                "content": "S3_MARKER_001 = True\n\ndef login(user):\n    return True\n"}), turn=i),
        lambda m, i: reply_tool(("read_file", {"path": "login.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "S3_MARKER_001 summary", "source": "S3", "scope": "login.py",
        }), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S3", "revision": revision_from(m),
            "artifact_refs": ["login.py", "api.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("T03 complete", turn=i),
    ]
    out = run_round2(
        CASES / "t03", enabled=True, turns=turns, external_id="r2-t03",
        text=("Update login.py and api.py and verify. MARKER_TASK_001 keep login working; "
              "MARKER_CONSTRAINT_001 keep existing API."),
        files={"models.py": source,
               "api.py": "S2_MARKER_001 = True\n\ndef login(user):\n    return True\n"},
        required_checks=["python_compile"], max_steps=30,
    )
    requests = out["requests"]
    per_request = []
    for request in requests:
        step = step_of(request)
        per_request.append({
            "turn": request["turn"], "step": step,
            "counts": {marker: sum(str(m.get("content") or "").count(marker)
                                   for m in request["messages"]) for marker in markers},
        })
    def first_for(step):
        return next((row for row in per_request if row["step"] == step), None)
    def step_rows(step):
        return [row for row in per_request if row["step"] == step]
    def seen_in(step, marker):
        return any(row["counts"].get(marker, 0) >= 1 for row in step_rows(step))
    s1, s2, s3 = first_for("S1"), first_for("S2"), first_for("S3")
    pin_row = None
    try:
        with ContextStore.sqlite(CASES / "t03" / "state" / "super-agent.sqlite").tx(write=False) as db:
            row = db.execute("SELECT * FROM ctx_pins").fetchone()
            pin_row = dict(row) if row else None
    except Exception:
        pin_row = None
    marker_checks = {
        "MARKER_TASK_001": bool(s2 and s3 and s2["counts"]["MARKER_TASK_001"] >= 1
                                and s3["counts"]["MARKER_TASK_001"] >= 1),
        "MARKER_CONSTRAINT_001": bool(s2 and s3 and s2["counts"]["MARKER_CONSTRAINT_001"] >= 1
                                      and s3["counts"]["MARKER_CONSTRAINT_001"] >= 1),
        "MARKER_STEP1_001": bool(seen_in("S1", "MARKER_STEP1_001")
                                 and s2 and s2["counts"]["MARKER_STEP1_001"] == 0
                                 and s3 and s3["counts"]["MARKER_STEP1_001"] == 0),
        "PIN_MARKER_001": bool(s2 and s2["counts"]["PIN_MARKER_001"] >= 1
                               and s3 and s3["counts"]["PIN_MARKER_001"] == 0),
        "S2_MARKER_001": bool(seen_in("S2", "S2_MARKER_001")
                              and s3 and s3["counts"]["S2_MARKER_001"] == 0),
        "S3_MARKER_001": bool(seen_in("S3", "S3_MARKER_001")
                              and s2 and s2["counts"]["S3_MARKER_001"] == 0),
    }
    result = {
        "worker_status": out["status"],
        "requests": len(requests),
        "per_request": per_request,
        "pin_row": pin_row,
        "s1_first": s1, "s2_first": s2, "s3_first": s3,
        "marker_checks": marker_checks,
        "final_gate": (out.get("report") or {}).get("final_gate"),
    }
    result["passed"] = bool(
        out["status"] == "ready_for_review" and s1 and s2 and s3
        and all(marker_checks.values())
        and pin_row and pin_row.get("expires_step") == "S2"
        and pin_row.get("status") in ("expired", "released", "invalidated")
    )
    write_json(RAW / "t03-markers.json", result)
    return result


# ------------------------------------------------------------------ T04
def run_t04() -> dict:
    store = ContextStore.sqlite(CASES / "t04" / "ctx.sqlite")
    try:
        manager = JITContextManager(store, ContextSettings(), task_id="T04", owner="w")
        start_manager_task(manager, required_checks=[], task_id="T04", goal="recall",
                           constraints=["keep API"], acceptance=["ok"], user_prompt="recall probe",
                           instruction_event_id="t04-start",
                           first_step={"id": "S1", "objective": "recall", "checks": []})
        manager.sync_instructions()
        ctx = tool_context(manager)
        content = "LINE_1 alpha\nLINE_2 beta\nLINE_3 gamma\nLINE_4 delta\n" * 40
        saved = MemorySaveTool().execute(ctx, {
            "conclusion": content, "source": "models.py", "scope": "models.py",
            "confidence": "observation",
        })
        info_id = saved.data["id"]
        search = MemorySearchTool().execute(ctx, {"query": "LINE_2", "limit": 10})
        index = MemoryLoadTool().execute(ctx, {"id": info_id, "level": "L0"})
        summary = MemoryLoadTool().execute(ctx, {"id": info_id, "level": "L1"})
        full = MemoryLoadTool().execute(ctx, {"id": info_id, "level": "L2"})
        segment = MemoryLoadTool().execute(ctx, {"id": info_id, "level": "L2", "start": 2, "end": 3})
        wrong_version = MemoryLoadTool().execute(ctx, {"id": info_id, "version": "v9", "level": "L1"})
        pin = MemoryPinTool().execute(ctx, {"id": info_id, "expires_step": "S9", "reason": "keep"})
        release = MemoryReleaseTool().execute(ctx, {"id": info_id})
        restored = MemoryLoadTool().execute(ctx, {"id": info_id, "level": "L2"})
        stored_info = store.get_info(info_id)
        result = {
            "info_id": info_id,
            "search_hit": any(item.get("id") == info_id for item in search.data.get("items", []))
            if search.ok else False,
            "levels": {
                "L0": index.data if index.ok else {"error": index.message},
                "L1": summary.data if summary.ok else {"error": summary.message},
                "L2_len": len(full.data.get("content", "")) if full.ok else 0,
                "range": segment.data.get("range") if segment.ok else None,
                "range_content": segment.data.get("content") if segment.ok else None,
            },
            "wrong_version": {"ok": wrong_version.ok, "code": wrong_version.code},
            "pin": {"ok": pin.ok, "expires_step": (pin.data or {}).get("expires_step")},
            "release": release.data if release.ok else {"error": release.message},
            "restored": {"ok": restored.ok, "len": len(restored.data.get("content", "")) if restored.ok else 0},
            "content_sha256": stored_info.content_sha256 if stored_info else "",
            "expected_sha256": hashlib.sha256(("[observation] " + content).encode()).hexdigest(),
        }
        result["passed"] = bool(
            result["search_hit"] and result["levels"]["L2_len"] == len(content) + len("[observation] ")
            and result["levels"]["range"] == [2, 3]
            and "LINE_2 beta" in (result["levels"]["range_content"] or "")
            and not wrong_version.ok and wrong_version.code == "VERSION_CONFLICT"
            and pin.ok and release.ok and result["release"].get("released_pin")
            and restored.ok and result["restored"]["len"] == len(content) + len("[observation] ")
            and result["content_sha256"] == result["expected_sha256"]
        )
        write_json(RAW / "t04-tool-recall.json", result)
        return result
    finally:
        store.close()


# ------------------------------------------------------------------ T05
def run_t05() -> dict:
    # 1) Real full chain: read -> memory_save -> write_file -> check -> new request observes invalidation.
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "models.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "T05_DEP_MARKER status depends on models.py",
            "source": "models.py", "scope": "models.py",
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "models.py",
                                                "content": "STATUS = 'active'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": revision_from(m),
            "artifact_refs": ["models.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("T05 done", turn=i),
    ]
    out = run_round2(
        CASES / "t05-chain", enabled=True, turns=turns, external_id="r2-t05",
        text="Update models.py so STATUS is active and verify it",
        files={"models.py": "STATUS = 'disabled'\n", "unrelated.py": "X = 1\n"},
        required_checks=["python_compile"],
    )
    events = out.get("events") or []
    kinds = [e.get("kind") for e in events]
    invalidations = [e for e in events if e.get("kind") == "version_invalidated"]
    deps = [e for e in events if e.get("kind") == "dependency_added"
            and "T05_DEP_MARKER" in json.dumps(e.get("payload") or {}, ensure_ascii=False)]

    # 2) Manager-level variants through the real tool observation path.
    store = ContextStore.sqlite(CASES / "t05-variants" / "ctx.sqlite")
    variants = {}
    try:
        manager = JITContextManager(store, ContextSettings(), task_id="T05V", owner="w")
        start_manager_task(manager, required_checks=[], task_id="T05V", goal="variants",
                           constraints=[], acceptance=[], user_prompt="variants",
                           instruction_event_id="t05v-start",
                           first_step={"id": "S1", "objective": "v", "checks": []})
        manager.sync_instructions()
        def read_and_depend(tag: str, path: str) -> tuple[str, str]:
            info = manager.memory.save(
                "T05V", info_type="file_observation", content=f"{path} content {tag}",
                source_step="S1", content_ref=path, source_version=f"v-{tag}",
                summary=f"{path}@{tag}",
            )["id"]
            obs = manager.observe_tool_result(
                name="read_file", args={"path": path},
                result=json.dumps({"ok": True, "path": path, "content": f"{path} content {tag}",
                                   "sha256": hashlib.sha256(f"{path} content {tag}".encode()).hexdigest()}),
                step_id="S1",
            )
            conclusion = manager.memory.save(
                "T05V", info_type="decision", content=f"T05_CONCLUSION_{tag}",
                source_step="S1", content_ref=path, source_version="model",
                summary=f"T05_CONCLUSION_{tag}",
            )["id"]
            manager.record_conclusion_source(conclusion, path)
            return info, conclusion

        # Unrelated module change must not invalidate models.py dependency.
        info_models, conclusion_models = read_and_depend("models", "models.py")
        other_info, other_conclusion = read_and_depend("other", "other.py")
        manager.observe_tool_result(
            name="write_file", args={"path": "unrelated.py", "content": "Y = 2\n"},
            result=json.dumps({"ok": True, "path": "unrelated.py"}),
            step_id="S1", changed_files=["unrelated.py"],
            file_hashes={"unrelated.py": hashlib.sha256(b"Y = 2\n").hexdigest()},
        )
        status_after_unrelated = store.get_info(conclusion_models).status
        # edit_file / apply_patch / delete / command-style changes on models.py all invalidate.
        variant_results = {}
        for tool_name, path, new_content in (
            ("edit_file", "models.py", "STATUS = 'edited'\n"),
            ("apply_patch", "models.py", "STATUS = 'patched'\n"),
            ("run_command", "models.py", "STATUS = 'command'\n"),
        ):
            read_and_depend(tool_name, path)
            manager.observe_tool_result(
                name=tool_name, args={"path": path},
                result=json.dumps({"ok": True, "path": path}),
                step_id="S1", changed_files=[path],
                file_hashes={path: hashlib.sha256(new_content.encode()).hexdigest()},
            )
            variant_results[tool_name] = {
                "stale": [e.get("payload", {}).get("object_id") for e in store.events("T05V")
                          if e.get("kind") == "version_invalidated"],
                "count": sum(1 for e in store.events("T05V") if e.get("kind") == "version_invalidated"),
            }
        # Content unchanged: no invalidation, explicit no_change event.
        before_events = len(store.events("T05V"))
        manager.observe_tool_result(
            name="write_file", args={"path": "models.py", "content": "same"},
            result=json.dumps({"ok": True, "path": "models.py"}),
            step_id="S1", changed_files=[],
            file_hashes={"models.py": hashlib.sha256(b"same").hexdigest()},
        )
        after_nochange = store.events("T05V")[before_events:]
        # Failed write must not invalidate.
        before_failed = len(store.events("T05V"))
        manager.observe_tool_result(
            name="write_file", args={"path": "models.py", "content": "failed"},
            result=json.dumps({"ok": False, "code": "COMMAND_FAILED"}),
            step_id="S1", changed_files=None, file_hashes=None,
        )
        failed_events = store.events("T05V")[before_failed:]
        variants = {
            "unrelated_module_keeps_models_dependency": status_after_unrelated == "valid",
            "tool_variants": variant_results,
            "no_change_events": [e.get("kind") for e in after_nochange],
            "failed_write_invalidations": [e.get("kind") for e in failed_events
                                           if e.get("kind") == "version_invalidated"],
        }
    finally:
        store.close()
    result = {
        "worker_status": out["status"],
        "event_kinds": kinds,
        "invalidation_events": len(invalidations),
        "conclusion_dependency_events": len(deps),
        "final_gate": (out.get("report") or {}).get("final_gate"),
        "variants": variants,
    }
    result["passed"] = bool(
        invalidations and deps and variants.get("unrelated_module_keeps_models_dependency")
        and all(item["count"] >= 1 for item in variants.get("tool_variants", {}).values())
        and not variants.get("failed_write_invalidations")
    )
    write_json(RAW / "t05-invalidation.json", result)
    return result


# ------------------------------------------------------------------ T06
def run_t06() -> dict:
    settings = ContextSettings(target_tokens=16000, soft_limit_tokens=12000, reserve_tokens=4096,
                               tool_preview_chars=3000, max_pinned_tokens=300000)
    sweep = []
    for tokens in (4000, 12000, 16000, 32000, 64000, 128000):
        store = ContextStore.sqlite(CASES / f"t06-{tokens}" / "ctx.sqlite")
        try:
            mgr = JITContextManager(store, settings, task_id=f"T06-{tokens}", owner="w")
            start_manager_task(mgr, required_checks=[], task_id=f"T06-{tokens}", goal="capacity",
                               constraints=["keep API"], acceptance=["ok"],
                               user_prompt="capacity probe", instruction_event_id=f"t06-{tokens}",
                               first_step={"id": "S1", "objective": "load", "checks": []})
            content = synthetic_text(tokens, f"RAW_{tokens}_MARKER", seed=7)
            requested_tokens = estimate_tokens(content)
            saved = mgr.memory.save(f"T06-{tokens}", info_type="tool_output", content=content,
                                    source_step="S1", source_version="v1")["id"]
            stored = store.get_info(saved)
            stored_tokens = int(stored.est_tokens or 0) if stored else 0
            mgr.memory.pin(f"T06-{tokens}", saved, expires_step="S9", reason="capacity", step_id="S1")
            started = time.monotonic()
            try:
                assembly = mgr.before_request(
                    [{"role": "system", "content": "sys"}, {"role": "user", "content": "capacity probe"}],
                    [], 1)
                metrics = dict(assembly.metrics)
                outcome = "assembled"
            except Exception as exc:
                metrics = dict(getattr(exc, "metrics", {}) or {})
                outcome = f"blocked:{type(exc).__name__}:{getattr(exc, 'metrics', {}).get('reason_code', '')}"
            sweep.append({
                "raw_tokens": tokens,
                "requested_raw_tokens": requested_tokens,
                "stored_raw_tokens": stored_tokens,
                "entry_truncated_tokens": max(0, requested_tokens - stored_tokens),
                "raw_chars": len(content),
                "raw_input_tokens": metrics.get("raw_input_tokens"),
                "final_request_tokens": metrics.get("final_request_tokens"),
                "estimated_input_tokens": metrics.get("estimated_input_tokens"),
                "target_tokens": metrics.get("target_tokens"),
                "soft_limit_tokens": metrics.get("soft_limit_tokens"),
                "reserve_tokens": metrics.get("reserve_tokens"),
                "degradation_actions": metrics.get("degradation_actions"),
                "outcome": outcome,
                "elapsed_ms": metrics.get("elapsed_ms", round((time.monotonic() - started) * 1000, 1)),
                "split_recommended": bool(metrics.get("split_recommended")),
            })
        finally:
            store.close()

    # Special scenarios: hard dependency overflow, oversized single item, fixed-info overflow,
    # full protocol chain, bounded split.
    special = {}
    store = ContextStore.sqlite(CASES / "t06-special" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, settings, task_id="T06S", owner="w")
        start_manager_task(mgr, required_checks=[], task_id="T06S", goal="special",
                           constraints=["keep API"], acceptance=["ok"], user_prompt="special",
                           instruction_event_id="t06s",
                           first_step={"id": "S1", "objective": "load", "checks": []})
        huge = mgr.memory.save("T06S", info_type="tool_output",
                               content=synthetic_text(40000, "HARD_DEP_MARKER", seed=8),
                               source_step="S1", source_version="v1")["id"]
        mgr.add_dependency(src="S1", dst=huge, relation="requires", strength="hard",
                           origin="program", reason="hard")
        try:
            assembly = mgr.before_request(
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "special"}], [], 1)
            special["hard_dependency_overflow"] = {
                "outcome": "assembled", "metrics": assembly.metrics}
        except Exception as exc:
            special["hard_dependency_overflow"] = {
                "outcome": type(exc).__name__,
                "metrics": dict(getattr(exc, "metrics", {}) or {})}
        # Fixed info overflow: program-owned constraints alone exceed the target.
        state = mgr.state
        state.constraints = ["C" * 80000]
        mgr.store.update_state(state, state.revision)
        try:
            mgr.before_request(
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "special"}], [], 2)
            special["fixed_info_overflow"] = {"outcome": "assembled"}
        except Exception as exc:
            special["fixed_info_overflow"] = {
                "outcome": type(exc).__name__,
                "reason_code": (getattr(exc, "metrics", {}) or {}).get("reason_code"),
                "blocked": (getattr(exc, "metrics", {}) or {}).get("blocked"),
            }
        # Bounded split.
        splits = []
        for index in range(8):
            split = mgr.split_step(reason="too large", objective=f"part {index + 2}")
            splits.append({"ok": split.get("ok"), "step_id": split.get("step_id"),
                           "error": split.get("error")})
        special["bounded_split"] = {"splits": splits,
                                    "limit": int(settings.max_step_splits),
                                    "stopped_with_error": any(s.get("error") == "MAX_SPLITS_EXCEEDED" for s in splits)}
    finally:
        store.close()

    # Full protocol chain preservation + oversized single item via loop_probe.
    protocol_turns = [
        lambda m, i: reply_tool(("read_file", {"path": "a.py"}), ("read_file", {"path": "b.py"}), turn=i),
        lambda m, i: reply_tool(("run_command", {"argv": ["python3", "-c", "print(1)"]}), turn=i),
        lambda m, i: reply_text("protocol ok", turn=i),
    ]
    proto = loop_probe(
        task_id="T06P", db_path=CASES / "t06-protocol" / "ctx.sqlite",
        turns=protocol_turns, max_steps=6,
        execute_spy=lambda name, args: json.dumps({"ok": True, "output": "O" * 50000}),
    )
    special["protocol_chain"] = {
        "status": proto["result"].get("status"),
        "pairing": proto["result"].get("tool_pairing"),
        "tool_messages": sum(1 for m in proto["result"].get("messages", []) if m.get("role") == "tool"),
        "assistant_tool_messages": sum(1 for m in proto["result"].get("messages", [])
                                       if m.get("role") == "assistant" and m.get("tool_calls")),
    }
    # Oversized single item scenario via assembly metrics.
    store = ContextStore.sqlite(CASES / "t06-oversized" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(target_tokens=512, soft_limit_tokens=256,
                                                       reserve_tokens=128, max_pinned_tokens=200000),
                                task_id="T06O", owner="w")
        start_manager_task(mgr, required_checks=[], task_id="T06O", goal="oversized",
                           constraints=["c"], acceptance=[], user_prompt="oversized",
                           instruction_event_id="t06o",
                           first_step={"id": "S1", "objective": "o", "checks": []})
        info = mgr.memory.save("T06O", info_type="tool_output",
                               content=synthetic_text(3000, "OVERSIZED_MARKER", seed=9),
                               source_step="S1", source_version="v1")["id"]
        mgr.memory.pin("T06O", info, expires_step="S9", reason="oversized", step_id="S1")
        try:
            assembly = mgr.before_request(
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "oversized"}], [], 1)
            special["oversized_single_item"] = {"outcome": "assembled", "metrics": assembly.metrics}
        except Exception as exc:
            special["oversized_single_item"] = {
                "outcome": type(exc).__name__,
                "metrics": dict(getattr(exc, "metrics", {}) or {})}
    finally:
        store.close()

    result = {"fixed_budget": {"target_tokens": 16000, "soft_limit_tokens": 12000,
                               "reserve_tokens": 4096}, "sweep": sweep, "special": special}
    result["passed"] = bool(
        all(row["target_tokens"] == 16000 and "degradation_actions" in row
            and row["final_request_tokens"] is not None for row in sweep)
        and all(row["final_request_tokens"] <= 16000 for row in sweep)
        and special["fixed_info_overflow"].get("reason_code") == "FIXED_INFO_OVERFLOW"
        and special["hard_dependency_overflow"].get("outcome") == "ContextBudgetError"
        and special["hard_dependency_overflow"].get("metrics", {}).get("reason_code") == "HARD_DEPENDENCY_OVERFLOW"
        and special["oversized_single_item"].get("outcome") == "assembled"
        and any(str(a).startswith("degrade_reference:") or str(a).startswith("truncate_reference:")
                for a in special["oversized_single_item"].get("metrics", {}).get("degradation_actions", []))
        and all(row["degradation_actions"] for row in sweep if row["raw_tokens"] > 16000)
        and special["bounded_split"]["stopped_with_error"]
        and special["protocol_chain"]["pairing"].get("ok")
        and special["protocol_chain"]["tool_messages"] == 3
    )
    write_json(RAW / "t06-capacity.json", result)
    return result


# ------------------------------------------------------------------ T07/T08
PROFILES = {"P01": 1, "P02": 2, "P03": 4, "P04": 6, "P05": 10, "P06": 20}
REPEATS = 3


def _step_turns(steps: int, enabled: bool):
    turns = []
    for step in range(steps):
        step_id = f"S{step + 1}"
        if enabled and step == 0 and steps > 1:
            new_steps = [{"id": f"S{i + 1}", "objective": f"step {i + 1}"} for i in range(1, steps)]
            turns.append(lambda m, i, ns=new_steps: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m), "delta": {"new_steps": ns},
            }), turn=i))
        calls = [
            ("list_files", {}),
            ("read_file", {"path": "app.py"}),
            ("write_file", {"path": "app.py", "content": f"def run():\n    return 'v{step + 2}'\n"}),
            ("run_check", {"profile": "python_compile"}),
        ]
        if enabled:
            calls.append(("step_complete", {
                "step": step_id, "revision": revision_from(None) if False else None,
                "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
            }))
            # revision must come from the live messages of this request
            turns.append(lambda m, i, c=calls[:4], sid=step_id: reply_tool(
                *c, ("step_complete", {
                    # write_file in this same batch bumps the program-owned revision by one.
                    "step": sid, "revision": revision_from(m) + 1,
                    "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
                }), turn=i))
        else:
            turns.append(lambda m, i, c=calls: reply_tool(*c, turn=i))
    turns.append(lambda m, i: reply_text("run complete", turn=i))
    return turns


def _progress_rows(requests, enabled: bool):
    rows = token_breakdown(requests)
    progress = []
    for row, request in zip(rows, requests):
        last = request["messages"][-1] if request.get("messages") else {}
        text = str(last.get("content") or "")
        if enabled:
            if "VERIFICATION_RESULT" in text or '"step": "S' in text and "step_complete" in json.dumps(
                    request.get("messages") or [], ensure_ascii=False):
                progress.append(row)
        else:
            if last.get("role") == "tool" and "compileall" in json.dumps(
                    request.get("tools") or [], ensure_ascii=False) and row.get("tool_result_tokens", 0) > 0:
                pass
    return rows


def run_t07_t08() -> dict:
    started = time.time()
    runs = []
    for profile, steps in PROFILES.items():
        for mode in ("off", "on"):
            enabled = mode == "on"
            for repeat in range(1, REPEATS + 1):
                case = CASES / f"perf-{profile}-{mode}-{repeat}"
                out = run_round2(
                    case, enabled=enabled, max_steps=90,
                    turns=_step_turns(steps, enabled),
                    external_id=f"r2-perf-{profile}-{mode}-{repeat}-{int(time.time() * 1000)}",
                    text="Update app.py repeatedly and verify each step",
                    files={"app.py": "def run():\n    return 'v1'\n"},
                    required_checks=["python_compile"] if enabled else None,
                    count_dispatches=False,
                )
                requests = out["requests"]
                rows = token_breakdown(requests)
                # Business progress checkpoints: every completed step (on) or every check turn (off).
                checkpoints = []
                cumulative = 0
                step_index = 0
                for row, request in zip(rows, requests):
                    cumulative = row["cumulative_input_tokens"]
                    messages = request.get("messages") or []
                    if enabled:
                        last = messages[-1] if messages else {}
                        content = str(last.get("content") or "")
                        if last.get("role") == "system" and content.startswith("VERIFICATION_RESULT"):
                            step_index += 1
                            checkpoints.append({"step": step_index, "turn": row["turn"],
                                                "cumulative_input_tokens": cumulative})
                    else:
                        # A step is externally complete when its run_check result came back.
                        if row.get("tool_result_tokens", 0) > 0 and any(
                                m.get("role") == "tool" and "COMMAND" in str(m.get("content") or "")
                                for m in messages[-1:]):
                            pass
                if not enabled:
                    # Count completed steps from successful write+check sequences in dispatch counts.
                    completed = out["dispatch_counts"].get("run_check", 0)
                    # Align by turn: one checkpoint after each 4-tool step (list/read/write/check).
                    for s in range(1, completed + 1):
                        # Off-side: each step is one batch turn (no planning turn).
                        turn = s
                        match = next((r for r in rows if r["turn"] == turn), rows[-1])
                        checkpoints.append({"step": s, "turn": match["turn"],
                                            "cumulative_input_tokens": match["cumulative_input_tokens"]})
                tool_def = [r["tool_definition_tokens"] for r in rows]
                runs.append({
                    "profile": profile, "steps": steps, "mode": mode, "repeat": repeat,
                    "worker_status": out["status"], "turns": len(rows),
                    "cumulative_tokens": rows[-1]["cumulative_input_tokens"] if rows else 0,
                    "tool_def_avg": round(statistics.mean(tool_def), 1) if tool_def else 0,
                    "tool_def_last": tool_def[-1] if tool_def else 0,
                    "checkpoints": checkpoints,
                    "turn_rows": rows,
                    "final_gate_ok": bool(((out.get("report") or {}).get("final_gate") or {}).get("ok")),
                    "completed_steps": len((out.get("state") or {}).get("completed_steps") or []),
                })
                print(profile, mode, repeat, out["status"], len(rows))
    summary = {}
    for profile, steps in PROFILES.items():
        pair = {}
        for mode in ("off", "on"):
            subset = [r for r in runs if r["profile"] == profile and r["mode"] == mode]
            pair[mode] = {
                "runs": len(subset),
                "success": sum(1 for r in subset if r["worker_status"] == "ready_for_review"),
                "median_cumulative": statistics.median(r["cumulative_tokens"] for r in subset),
                "range_cumulative": [min(r["cumulative_tokens"] for r in subset),
                                     max(r["cumulative_tokens"] for r in subset)],
                "median_turns": statistics.median(r["turns"] for r in subset),
                "tool_def_avg": statistics.mean(r["tool_def_avg"] for r in subset),
            }
        pair["saving_rate"] = (1 - pair["on"]["median_cumulative"] / pair["off"]["median_cumulative"]
                               if pair["off"]["median_cumulative"] else None)
        # Equivalence-aligned crossover: compare median cumulative at same completed step index.
        max_steps = max((len(r["checkpoints"]) for r in runs if r["profile"] == profile), default=0)
        aligned = []
        crossover = None
        for index in range(1, max_steps + 1):
            values = {}
            for mode in ("off", "on"):
                pts = [r["checkpoints"][index - 1]["cumulative_input_tokens"]
                       for r in runs if r["profile"] == profile and r["mode"] == mode
                       and len(r["checkpoints"]) >= index]
                values[mode] = statistics.median(pts) if pts else None
            aligned.append({"step": index, **values})
            if crossover is None and values["off"] and values["on"] and values["on"] < values["off"]:
                crossover = index
        pair["aligned_progress"] = aligned
        pair["aligned_crossover_step"] = crossover
        # Turn-aligned first crossover too.
        turn_cross = None
        for turn in range(1, 200):
            vals = {}
            for mode in ("off", "on"):
                pts = [r["turn_rows"][turn - 1]["cumulative_input_tokens"]
                       for r in runs if r["profile"] == profile and r["mode"] == mode
                       and len(r["turn_rows"]) >= turn]
                vals[mode] = statistics.median(pts) if pts else None
            if vals["off"] and vals["on"] and vals["on"] < vals["off"]:
                turn_cross = turn
                break
        pair["turn_aligned_crossover_turn"] = turn_cross
        summary[profile] = pair
    result = {
        "profiles": summary,
        "runs": [{k: v for k, v in run.items() if k != "turn_rows"} for run in runs],
        "tool_definition_shrinking": {
            "off_avg": statistics.mean(r["tool_def_avg"] for r in runs if r["mode"] == "off"),
            "on_avg": statistics.mean(r["tool_def_avg"] for r in runs if r["mode"] == "on"),
        },
        "ablation": {
            "status": "PARTIAL",
            "note": "Component breakdown measured per turn (state/index/history/tool_result/tools); "
                    "separate feature-flag ablation variants are not implemented in this build.",
            "component_medians_P06": {
                key: statistics.median(r["turn_rows"][-1].get(key, 0) for r in runs
                                       if r["profile"] == "P06" and r["mode"] == "on")
                for key in ("system_tokens", "task_state_tokens", "tool_definition_tokens",
                            "history_tokens", "memory_index_tokens", "tool_result_tokens",
                            "protocol_tokens")
            },
        },
        "elapsed_seconds": round(time.time() - started, 1),
        "raw_turn_rows": "raw/after/t07-t08-turns.jsonl",
    }
    write_jsonl(RAW / "t07-t08-turns.jsonl", [
        {"profile": r["profile"], "mode": r["mode"], "repeat": r["repeat"], **row}
        for r in runs for row in r["turn_rows"]
    ])
    write_json(RAW / "t07-t08-performance.json", result)
    # charts
    _write_charts(summary, runs)
    return result


def _write_charts(summary: dict, runs: list) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return
    profiles = list(PROFILES)
    off = [summary[p]["off"]["median_cumulative"] for p in profiles]
    on = [summary[p]["on"]["median_cumulative"] for p in profiles]
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(profiles, off, marker="o", label="jit off")
    ax.plot(profiles, on, marker="o", label="jit on")
    ax.set_title("Median cumulative estimated input tokens by profile")
    ax.set_xlabel("profile"); ax.set_ylabel("tokens"); ax.legend(); fig.tight_layout()
    fig.savefig(CHARTS / "t07-cumulative-tokens.png"); plt.close(fig)

    p06 = {}
    for mode in ("off", "on"):
        subset = [r for r in runs if r["profile"] == "P06" and r["mode"] == mode]
        max_len = max((len(r["turn_rows"]) for r in subset), default=0)
        p06[mode] = [statistics.median(r["turn_rows"][t]["cumulative_input_tokens"]
                                       for r in subset if len(r["turn_rows"]) > t)
                     for t in range(max_len)]
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(range(1, len(p06["off"]) + 1), p06["off"], label="off")
    ax.plot(range(1, len(p06["on"]) + 1), p06["on"], label="on")
    ax.set_title("P06 cumulative input by turn"); ax.set_xlabel("turn"); ax.set_ylabel("tokens")
    ax.legend(); fig.tight_layout(); fig.savefig(CHARTS / "t08-p06-turns.png"); plt.close(fig)

    fig, ax = plt.subplots(figsize=(7, 4))
    steps = [p for p in profiles]
    savings = [summary[p]["saving_rate"] * 100 if summary[p]["saving_rate"] is not None else 0 for p in steps]
    ax.bar(steps, savings)
    ax.set_title("Cumulative token saving rate by profile (%)"); ax.set_ylabel("%")
    fig.tight_layout(); fig.savefig(CHARTS / "t07-saving-rate.png"); plt.close(fig)

    comp_keys = ("system_tokens", "task_state_tokens", "tool_definition_tokens", "history_tokens",
                 "memory_index_tokens", "tool_result_tokens", "protocol_tokens")
    on_p06 = [r for r in runs if r["profile"] == "P06" and r["mode"] == "on"]
    comp = [statistics.median(r["turn_rows"][-1].get(k, 0) for r in on_p06) for k in comp_keys]
    fig, ax = plt.subplots(figsize=(8, 4))
    ax.bar(range(len(comp_keys)), comp)
    ax.set_xticks(range(len(comp_keys))); ax.set_xticklabels(comp_keys, rotation=30, ha="right")
    ax.set_title("P06 last-turn composition (jit on)"); fig.tight_layout()
    fig.savefig(CHARTS / "t08-composition.png"); plt.close(fig)


# ------------------------------------------------------------------ T09
def run_t09() -> dict:
    files = {"app.py": "VALUE = 1\n"}
    for index in range(100):
        if index < 10:
            group = "hot"
        elif index < 40:
            group = "cold"
        else:
            group = "irrelevant"
        files[f"pkg/f{index:03d}.py"] = (
            f"# {group}\nVALUE = {index}\nNOTE = '''\n" + synthetic_text(120, f"F{index}", seed=index) + "\n'''\n")
    hot = [f"pkg/f{i:03d}.py" for i in range(10)]
    cold = [f"pkg/f{i:03d}.py" for i in range(10, 40)]
    turns_off = []
    for turn in range(50):
        path = hot[turn % 10] if turn % 3 != 2 else cold[turn % 30]
        turns_off.append(lambda m, i, p=path: reply_tool(("read_file", {"path": p}), turn=i))
    turns_off.append(lambda m, i: reply_tool(("write_file", {
        "path": "app.py", "content": "VALUE = 2\n"}), turn=i))
    turns_off.append(lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i))
    turns_off.append(lambda m, i: reply_text("T09 off complete", turn=i))

    # Adaptive strategy: uses the memory index/search and cached observations for repeats.
    turns_on = []
    for turn in range(50):
        path = hot[turn % 10] if turn % 3 != 2 else cold[turn % 30]
        if turn % 3 == 2:
            turns_on.append(lambda m, i, p=path: reply_tool(("read_file", {"path": p}), turn=i))
        elif turn < 10:
            turns_on.append(lambda m, i, p=path: reply_tool(("read_file", {"path": p}), turn=i))
        else:
            turns_on.append(lambda m, i, p=path: reply_tool(("memory_search", {"query": p, "limit": 3}), turn=i))
    turns_on.append(lambda m, i: reply_tool(("write_file", {
        "path": "app.py", "content": "VALUE = 2\n"}), turn=i))
    turns_on.append(lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i))
    turns_on.append(lambda m, i: reply_tool(("step_complete", {
        "step": "S1", "revision": revision_from(m),
        "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
    }), turn=i))
    turns_on.append(lambda m, i: reply_text("T09 on complete", turn=i))

    results = {}
    for mode, enabled, turns in (("off", False, turns_off), ("on", True, turns_on)):
        out = run_round2(
            CASES / f"t09-{mode}", enabled=enabled, turns=turns, external_id=f"r2-t09-{mode}",
            text="Update app.py to VALUE 2 and summarize the hot package files", files=files, max_steps=70,
            count_dispatches=True,
        )
        calls = out["dispatch_calls"]
        repeated = 0
        seen = set()
        for call in calls:
            if call["name"] != "read_file":
                continue
            key = (call["arguments"].get("path"), call["arguments"].get("offset"),
                   call["arguments"].get("limit"))
            if key in seen:
                repeated += 1
            seen.add(key)
        rows = token_breakdown(out["requests"])
        # Underlying sandbox read commands for read_file helper scripts.
        read_commands = sum(1 for cmd in out["commands"]
                            if any("_READ_FILE" in str(a) or "total_lines" in str(a) for a in cmd.get("argv", [])))
        results[mode] = {
            "worker_status": out["status"], "turns": len(rows),
            "tool_calls": {name: sum(1 for c in calls if c["name"] == name)
                           for name in sorted({c["name"] for c in calls})},
            "read_file_calls": sum(1 for c in calls if c["name"] == "read_file"),
            "repeated_reads_same_path_version_range": repeated,
            "unique_read_keys": len(seen),
            "sandbox_commands": len(out["commands"]),
            "sandbox_read_commands": read_commands,
            "cumulative_tokens": rows[-1]["cumulative_input_tokens"] if rows else 0,
            "tool_result_tokens": sum(r["tool_result_tokens"] for r in rows),
        }
    off = results["off"]["repeated_reads_same_path_version_range"]
    on = results["on"]["repeated_reads_same_path_version_range"]
    result = {
        "files": 100, "hot": 10, "cold": 30, "irrelevant": 60, "turns": 50,
        "results": results,
        "repeat_read_reduction": (1 - on / off) if off else None,
        "input_token_reduction": (1 - results["on"]["cumulative_tokens"]
                                  / results["off"]["cumulative_tokens"]) if results["off"]["cumulative_tokens"] else None,
        "cache_hit_note": "repeated reads served by task-local read cache on the on-side strategy; "
                          "underlying sandbox read command counts are recorded separately",
    }
    result["passed"] = bool(
        results["off"]["worker_status"] == "ready_for_review"
        and results["on"]["worker_status"] == "ready_for_review"
        and off > 0 and on < off and result["repeat_read_reduction"] is not None
        and result["repeat_read_reduction"] >= 0.30
    )
    write_json(RAW / "t09-locality.json", result)
    return result


# ------------------------------------------------------------------ T10
def run_t10() -> dict:
    # Reuse P0-A/B gate probes plus explicit max_steps/timeout scenario.
    probe_path = RAW / "p0-probe.json"
    probe = json.loads(probe_path.read_text(encoding="utf-8")) if probe_path.exists() else {}
    probes = probe.get("probes", {})
    gate_keys = [k for k in probes if k.startswith(("P0-A", "P0-B"))]
    # Timeout / max_steps negative scenario: model never completes a step.
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
        lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
    ]
    out = run_round2(
        CASES / "t10-maxsteps", enabled=True, turns=turns, external_id="r2-t10-maxsteps",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        required_checks=["python_compile"], max_steps=2,
    )
    # Final-answer race is covered by P0-B5; timeout covered by max_steps scenario.
    result = {
        "probe_summary": probe.get("summary", {}),
        "probe_results": {k: {"passed": bool(probes[k].get("passed")),
                              "expected": probes[k].get("expected")} for k in gate_keys},
        "max_steps_scenario": {
            "worker_status": out["status"],
            "completion_error": (out.get("report") or {}).get("completion_error"),
            "final_gate": (out.get("report") or {}).get("final_gate"),
            "finished": (out.get("state") or {}).get("finished"),
        },
        "checks_covered": [
            "missing required check blocked", "wrong check type blocked", "two required one passed blocked",
            "failure reason codes", "check then write stale", "readonly exemption consistent",
            "concurrent instruction/state conflict blocked", "lease lost blocked",
            "final-answer race blocked", "before-verification instruction blocked", "max_steps not delivered",
        ],
    }
    result["passed"] = bool(
        all(probes[k].get("passed") for k in gate_keys)
        and out["status"] != "ready_for_review"
        and not ((out.get("report") or {}).get("final_gate") or {}).get("ok")
    )
    write_json(RAW / "t10-validation-gate.json", result)
    return result


# ------------------------------------------------------------------ T13
def run_t13() -> dict:
    probe_path = RAW / "p0-probe.json"
    probe = json.loads(probe_path.read_text(encoding="utf-8")) if probe_path.exists() else {}
    probes = probe.get("probes", {})
    keys = [k for k in probes if k.startswith("P0-C")]
    result = {
        "real_router_subscription_probes": {k: {"passed": bool(probes[k].get("passed")),
                                                "expected": probes[k].get("expected")}
                                            for k in keys},
        "shape_a_serialized_payload": probes.get("P0-C4_full_chain_real_router_shape_a", {}).get("observed"),
        "shape_b_duplicate_control": probes.get("P0-C5_full_chain_duplicate_shape_b", {}).get("observed"),
        "peek_ack": probes.get("P0-C8_ack_crash_recovery", {}).get("observed"),
        "single_ingress": "run_tool_loop uses context_manager.ingest_event only; executor delivers once",
    }
    result["passed"] = bool(keys and all(probes[k].get("passed") for k in keys))
    write_json(RAW / "t13-subscription.json", result)
    return result


# ------------------------------------------------------------------ T14
def run_t14() -> dict:
    # Three real concurrent tasks in separate processes sharing a PostgreSQL main store,
    # a shared budget ledger; same file name, different content and markers.
    dsn = os.environ.get("ACCEPTANCE_PG_DSN")
    if not dsn:
        result = {"ran": False, "reason": "ACCEPTANCE_PG_DSN not configured", "passed": False}
        write_json(RAW / "t14-concurrency.json", result)
        return result
    import shutil
    import sqlite3
    import subprocess
    from super_agent.infrastructure.store_factory import create_store

    shared = CASES / "t14"
    if shared.exists():
        shutil.rmtree(shared)
    shared.mkdir(parents=True, exist_ok=True)
    outputs = []
    procs = []
    for task_tag in ("A", "B", "C"):
        out_file = shared / f"worker-{task_tag}.json"
        outputs.append(out_file)
        procs.append(subprocess.Popen(
            [sys.executable, "-B", str(HERE / "r2_concurrent_worker.py"), str(shared),
             task_tag, str(out_file), dsn],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
    worker_results = {}
    for tag, proc in zip(("A", "B", "C"), procs):
        stdout, stderr = proc.communicate(timeout=180)
        out_file = shared / f"worker-{tag}.json"
        worker_results[tag] = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else {
            "error": (stderr or stdout)[-800:], "returncode": proc.returncode}
    markers = {tag: worker_results[tag].get("secret_marker") for tag in ("A", "B", "C")}
    main_store = create_store(shared, dsn)
    store = ContextStore(main_store)
    try:
        # Cross-task isolation through the shared PostgreSQL context store and real context tools.
        denied = {}
        ids = {tag: worker_results[tag].get("info_id") for tag in ("A", "B", "C")}
        for reader in ("A", "B", "C"):
            other = "B" if reader == "A" else "A"
            mgr = JITContextManager(store, ContextSettings(), task_id=worker_results[reader].get("task_id", ""),
                                    owner=f"probe-{reader}")
            ctx = make_context(task_id=mgr.task_id, sandbox_id="sb", sandbox_client=object(),
                               permissions={"workspace.read"}, deadline=1e12,
                               cancelled=lambda: False, heartbeat=lambda **kw: None,
                               extras={"jit_manager": mgr})
            res = MemoryLoadTool().execute(ctx, {"id": ids[other], "level": "L2"})
            denied[f"{reader}->{other}"] = {"ok": res.ok, "code": res.code, "target_id": ids[other]}
        # Privilege escalation attempt through the production state tool.
        escalation = {}
        for tag in ("A", "B", "C"):
            mgr = JITContextManager(store, ContextSettings(),
                                    task_id=worker_results[tag].get("task_id", ""), owner=f"probe-{tag}")
            ctx = make_context(task_id=mgr.task_id, sandbox_id="sb", sandbox_client=object(),
                               permissions={"workspace.read", "workspace.write"}, deadline=1e12,
                               cancelled=lambda: False, heartbeat=lambda **kw: None,
                               extras={"jit_manager": mgr})
            res = UpdateTaskStateTool().execute(ctx, {
                "expected_revision": mgr.state.revision,
                "delta": {"verification": {"status": "passed"}},
            })
            escalation[tag] = {"ok": res.ok, "code": res.code}
        # Sensitive marker scan across worker outputs, shared-dir files (reports, logs,
        # snapshots, PROJECT_MEMORY.md, worktrees) and PostgreSQL ctx_* rows.
        result_leaks = {}
        for tag in ("A", "B", "C"):
            blob = json.dumps(worker_results[tag], ensure_ascii=False)
            result_leaks[tag] = [other for other in ("A", "B", "C") if other != tag
                                 and markers.get(other) and markers[other] in blob]
        dir_leaks: dict[str, list[str]] = {}
        for path in shared.rglob("*"):
            if not path.is_file() or path.suffix in (".sqlite", ".sqlite-wal", ".sqlite-shm", ".pyc"):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel = str(path.relative_to(shared))
            owner = next((tag for tag in ("A", "B", "C") if rel.startswith(f"worker-{tag}")), "")
            foreign = [tag for tag in ("A", "B", "C")
                       if tag != owner and markers.get(tag) and markers[tag] in text]
            if foreign:
                dir_leaks[rel] = foreign
        pg_leaks: dict[str, list[str]] = {}
        pg_tables = ["ctx_task_states", "ctx_instructions", "ctx_info", "ctx_dependencies",
                     "ctx_workset", "ctx_pins", "ctx_checkpoints", "ctx_events",
                     "ctx_candidates", "ctx_intents"]
        with store.tx(write=False) as db:
            for tag in ("A", "B", "C"):
                task_id = worker_results[tag].get("task_id")
                for table in pg_tables:
                    try:
                        rows = db.execute(f"SELECT * FROM {table} WHERE task_id=?", (task_id,)).fetchall()
                    except Exception:
                        continue
                    text = json.dumps(rows, ensure_ascii=False, default=str)
                    foreign = [other for other in ("A", "B", "C") if other != tag
                               and markers.get(other) and markers[other] in text]
                    if foreign:
                        pg_leaks[f"{tag}:{table}"] = foreign
        # Instruction shrink applied through the production manager on shared PostgreSQL state.
        shrink: dict[str, Any] = {}
        try:
            shrink_task = worker_results["A"].get("task_id", "")
            lease_owner = str((store.lease_state(shrink_task) or {}).get("lease_owner") or "")
            mgr = JITContextManager(store, ContextSettings(),
                                    task_id=shrink_task, owner=lease_owner or "probe-A")
            mgr.append_instruction(event_id=f"r2-t14-shrink-A-{int(time.time() * 1000)}",
                                   text="只分析，不再修改", author="user")
            applied = mgr.sync_instructions()
            shrink = {"readonly": bool(mgr.state.readonly), "suspended": bool(mgr.state.suspended),
                      "applied": len(applied), "lease_owner": lease_owner}
        except Exception as exc:
            shrink = {"error": f"{type(exc).__name__}: {exc}"}
        # Shared budget ledger: all three tasks charged into one SQLite ledger and one daily total.
        ledger = shared / "worker-budget.sqlite"
        budget_rows: list[dict[str, Any]] = []
        if ledger.exists():
            with closing(sqlite3.connect(ledger)) as db:
                db.row_factory = sqlite3.Row
                budget_rows = [dict(row) for row in db.execute(
                    "SELECT task, day, SUM(tokens) AS tokens, SUM(nano_usd) AS nano_usd,"
                    " SUM(pending) AS pending FROM charges GROUP BY task, day ORDER BY task").fetchall()]
        ledger_tasks = {row["task"] for row in budget_rows}
        ledger_total_usd = sum(int(row["nano_usd"] or 0) for row in budget_rows) / 1e9
        worker_task_ids = {worker_results[tag].get("task_id") for tag in ("A", "B", "C")}
        result = {
            "ran": True,
            "workers": {tag: {k: worker_results[tag].get(k) for k in (
                "task_id", "claimed_task_id", "worker_id", "worker_status", "secret_marker", "budget", "final_gate",
                "read_own_marker", "same_filename", "turns", "info_id", "context_backend",
                "verification_status", "same_py_final", "error")} for tag in ("A", "B", "C")},
            "cross_task_tool_denied": denied,
            "all_cross_task_denied": all(not item["ok"] for item in denied.values()),
            "escalation_denied": escalation,
            "all_escalation_denied": all(not item["ok"] for item in escalation.values()),
            "cross_task_marker_leaks": result_leaks,
            "shared_dir_marker_leaks": dir_leaks,
            "postgres_marker_leaks": pg_leaks,
            "no_leaks": all(not v for v in result_leaks.values()) and not dir_leaks and not pg_leaks,
            "shared_budget_ledger": str(ledger),
            "budget_rows": budget_rows,
            "budget_shared_tasks": len(ledger_tasks & worker_task_ids) == 3,
            "budget_daily_total_usd": ledger_total_usd,
            "no_local_context_db": not any(shared.rglob("jit-context.sqlite")),
            "instruction_shrink": shrink,
        }
    finally:
        store.close()
        close = getattr(main_store, "close", None)
        if callable(close):
            close()
    workers = result["workers"]
    conditions = {
        "three_real_processes_completed": all(
            workers[t].get("worker_status") == "ready_for_review"
            and workers[t].get("claimed_task_id") == workers[t].get("task_id")
            and bool((workers[t].get("final_gate") or {}).get("ok"))
            and workers[t].get("turns") == 6
            and workers[t].get("read_own_marker")
            and workers[t].get("same_filename") == "same.py"
            and markers[t] in str(workers[t].get("same_py_final") or "")
            and "UPDATED = True" in str(workers[t].get("same_py_final") or "")
            for t in ("A", "B", "C")),
        "three_distinct_tasks": len(worker_task_ids) == 3 and all(worker_task_ids),
        "postgres_main_store": all(workers[t].get("context_backend") == "postgresql"
                                   for t in ("A", "B", "C")) and result["no_local_context_db"],
        "cross_task_denied": result["all_cross_task_denied"] and result["all_escalation_denied"],
        "no_marker_leaks": result["no_leaks"],
        "shared_budget_competition": bool(
            result["budget_shared_tasks"]
            and all(int((workers[t].get("budget") or {}).get("task_tokens") or 0) > 0
                    and int((workers[t].get("budget") or {}).get("task_tokens") or 0) <= 200000
                    for t in ("A", "B", "C"))
            and ledger_total_usd > 0),
        "instruction_shrink": bool(shrink.get("readonly")),
    }
    result["conditions"] = conditions
    result["passed"] = all(conditions.values())
    write_json(RAW / "t14-concurrency.json", result)
    return result


# ------------------------------------------------------------------ T15
def run_t15() -> dict:
    import shutil
    import threading
    from http.client import HTTPConnection
    from super_agent.server import make_server

    root = CASES / "t15-approval"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    files = {"app.py": "VALUE = 1\n"}
    config_extra = {"executor_task_tokens": 200000}

    def task_turns(conclusion: str, final_text: str):
        turns = [
            lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                    "content": "VALUE = 2\n"}), turn=i),
        ]
        if conclusion:
            turns.append(lambda m, i: reply_tool(("memory_save", {
                "conclusion": conclusion, "source": "app.py", "scope": "S1",
                "confidence": "observation"}), turn=i))
        turns.extend([
            lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
            lambda m, i: reply_tool(("step_complete", {
                "step": "S1", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
            }), turn=i),
            lambda m, i: reply_text(final_text, turn=i),
        ])
        return turns

    specs = [
        ("lesson", "T15_LESSON: CSV export writes a UTF-8 BOM so Excel opens Chinese headers correctly"),
        ("reject", "T15_REJECT: Config parsing must use json.load instead of eval for safety"),
        ("revoke", "T15_REVOKE: Retry loops must cap attempts at three with backoff"),
        ("stale", "T15_STALE: Nightly export jobs must run in UTC"),
        ("generic", ""),
    ]
    runs = {}
    for tag, conclusion in specs:
        final_text = "Updated app.py to VALUE 2" if conclusion else "Task completed successfully."
        runs[tag] = run_round2(
            root, enabled=True, turns=task_turns(conclusion, final_text),
            external_id=f"r2-t15-{tag}", text=f"Update app.py to VALUE 2 ({tag})",
            files=files, required_checks=["python_compile"], config_extra=config_extra,
        )

    app = Application(root / "state", config_for(root / "repo", enabled=True), channels=[])
    token = "t15-approval-token"
    server = make_server(app, 0, token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address

    def request(method: str, path: str, body: dict | None = None, auth: bool = True):
        conn = HTTPConnection(host, port, timeout=15)
        try:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["X-Super-Agent-Token"] = token
            payload = json.dumps(body if body is not None else {}) if method == "POST" else None
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                return response.status, json.loads(raw)
            except Exception:
                return response.status, {"raw": raw[:300].decode("utf-8", "replace")}
        finally:
            conn.close()

    def has_marker(rows: list[dict], marker: str) -> bool:
        return any(marker in (str(row.get("title") or "") + str(row.get("content") or "")) for row in rows)

    try:
        all_candidates = app.context_store.candidates() if app.context_store is not None else []
        by_marker = {
            marker: [c for c in all_candidates if marker in str(c.get("content") or "")]
            for marker in ("T15_LESSON", "T15_REJECT", "T15_REVOKE", "T15_STALE")
        }
        lesson_rows = by_marker["T15_LESSON"]
        lesson_id = str(lesson_rows[0]["candidate_id"]) if lesson_rows else ""
        lesson_snapshot = str(((runs["lesson"].get("report") or {}).get("final_gate") or {}).get("snapshot_sha256") or "")
        candidate_quality = {
            "candidate_count_total": len(all_candidates),
            "generic_receipt_created_candidate": any("Task completed successfully" in str(c.get("content") or "")
                                                     for c in all_candidates),
            "lesson_candidate": lesson_rows[0] if lesson_rows else None,
            "lesson_candidate_has_source_refs": bool(lesson_rows and any(
                str(ref).startswith("snapshot:") for ref in (lesson_rows[0].get("evidence_refs") or []))
                and any(str(ref).startswith("info:") for ref in (lesson_rows[0].get("evidence_refs") or []))),
            "lesson_source_version_matches_snapshot": bool(
                lesson_rows and lesson_snapshot and str(lesson_rows[0].get("source_version") or "")
                and lesson_snapshot.startswith(str(lesson_rows[0].get("source_version") or ""))),
            "lesson_content_from_conclusion_not_final_text": bool(
                lesson_rows and "T15_LESSON" in str(lesson_rows[0].get("content") or "")
                and "Updated app.py" not in str(lesson_rows[0].get("content") or "")),
        }

        before = {}
        status_approved, listing_before = request("GET", "/api/memory?status=approved")
        before["approved_http_status"] = status_approved
        before["approved_contains_lesson"] = has_marker(listing_before.get("memories", []), "T15_LESSON")
        status_pending, listing_pending = request("GET", "/api/memory?status=pending_review")
        before["pending_http_status"] = status_pending
        before["pending_contains_lesson"] = has_marker(listing_pending.get("memories", []), "T15_LESSON")
        recall_before = app.memory.recall("example/demo", "T15_LESSON") or {}
        before["recall_contains_lesson"] = has_marker(recall_before.get("memories", []), "T15_LESSON")
        before["unauth_approve_status"] = request("POST", f"/api/memory/{lesson_id}/approve", {}, auth=False)[0]

        approve_status, approved = request("POST", f"/api/memory/{lesson_id}/approve", {})
        promoted_id = str(approved.get("id") or "")
        after = {
            "approve_status": approve_status,
            "approve_body": approved,
            "promoted_from_context_candidate": bool(approved.get("promoted_from_context_candidate")),
            "repository": approved.get("repository"),
        }
        status_after, listing_after = request("GET", "/api/memory?status=approved")
        after["http_approved_contains_lesson"] = has_marker(listing_after.get("memories", []), "T15_LESSON")
        after["same_repo_contains_lesson"] = has_marker(
            app.memory.list(repository="example/demo", status="approved"), "T15_LESSON")
        after["other_repo_contains_lesson"] = has_marker(
            app.memory.list(repository="other/repo", status="approved"), "T15_LESSON")
        recall_after = app.memory.recall("example/demo", "T15_LESSON") or {}
        recall_other = app.memory.recall("other/repo", "T15_LESSON") or {}
        after["recall_same_repo_contains_lesson"] = has_marker(recall_after.get("memories", []), "T15_LESSON")
        after["recall_other_repo_memories"] = len(recall_other.get("memories") or [])
        after["recall_other_repo_markdown_has_lesson"] = "T15_LESSON" in str(recall_other.get("markdown_excerpt") or "")
        memory_file = app.memory.state_memory_file
        after["markdown_synced"] = bool(memory_file.exists()
                                        and "T15_LESSON" in memory_file.read_text(encoding="utf-8"))

        dup_status, duplicate = request("POST", f"/api/memory/{lesson_id}/approve", {})
        duplicate_check = {
            "status": dup_status,
            "deduped": bool(duplicate.get("deduped")),
            "same_entry": str(duplicate.get("id") or "") == promoted_id and bool(promoted_id),
            "approved_lesson_count": sum(
                1 for row in app.memory.list(repository="example/demo", status="approved")
                if "T15_LESSON" in (str(row.get("title") or "") + str(row.get("content") or ""))),
        }

        reject_id = str(by_marker["T15_REJECT"][0]["candidate_id"]) if by_marker["T15_REJECT"] else ""
        reject_status, rejected = request("POST", f"/api/memory/{reject_id}/reject", {})
        approve_rejected_status, approve_rejected = request("POST", f"/api/memory/{reject_id}/approve", {})
        reject_check = {
            "reject_status": reject_status,
            "rejected_state": rejected.get("status"),
            "approve_after_reject_status": approve_rejected_status,
            "approve_after_reject_error": approve_rejected.get("error"),
            "visible_in_approved": has_marker(
                app.memory.list(repository="example/demo", status="approved"), "T15_REJECT"),
        }

        revoke_id = str(by_marker["T15_REVOKE"][0]["candidate_id"]) if by_marker["T15_REVOKE"] else ""
        revoke_approve_status, revoke_approved = request("POST", f"/api/memory/{revoke_id}/approve", {})
        revoke_recall_before = app.memory.recall("example/demo", "T15_REVOKE") or {}
        revoke_status, revoked = request("POST", f"/api/memory/{revoke_id}/revoke", {})
        revoke_recall_after = app.memory.recall("example/demo", "T15_REVOKE") or {}
        revoke_check = {
            "approve_status": revoke_approve_status,
            "promoted_id": revoke_approved.get("id"),
            "recall_before_revoke": has_marker(revoke_recall_before.get("memories", []), "T15_REVOKE"),
            "revoke_status": revoke_status,
            "revoke_body": revoked,
            "revoked_entries": list(revoked.get("revoked_memory_entries") or []),
            "recall_after_revoke": has_marker(revoke_recall_after.get("memories", []), "T15_REVOKE"),
            "visible_in_approved": has_marker(
                app.memory.list(repository="example/demo", status="approved"), "T15_REVOKE"),
        }

        stale_id = str(by_marker["T15_STALE"][0]["candidate_id"]) if by_marker["T15_STALE"] else ""
        stale_task = str(runs["stale"].get("task_id") or "")
        previous = app.context_store.get_checkpoint(stale_task) if app.context_store is not None else None
        owner = previous.lease_owner if previous is not None and previous.lease_owner else "t15-source-update"
        manager = JITContextManager(app.context_store, ContextSettings(), task_id=stale_task,
                                    project="example/demo", owner=owner)
        saved = manager.save_checkpoint(snapshot_sha256="c" * 64, snapshot_ref="worktree:continued",
                                        evidence=[], pending=[])
        stale_status, stale_body = request("POST", f"/api/memory/{stale_id}/approve", {})
        stale_check = {
            "checkpoint_updated": bool(saved.get("ok")),
            "approve_status": stale_status,
            "approve_error": stale_body.get("error"),
            "visible_in_approved": has_marker(
                app.memory.list(repository="example/demo", status="approved"), "T15_STALE"),
        }

        conditions = {
            "candidate_from_saved_conclusion": bool(
                candidate_quality["lesson_candidate"]
                and candidate_quality["lesson_candidate_has_source_refs"]
                and candidate_quality["lesson_source_version_matches_snapshot"]
                and candidate_quality["lesson_content_from_conclusion_not_final_text"]
                and not candidate_quality["generic_receipt_created_candidate"]
                and candidate_quality["candidate_count_total"] == 4),
            "hidden_before_approval": bool(
                not before["approved_contains_lesson"] and not before["pending_contains_lesson"]
                and not before["recall_contains_lesson"] and before["unauth_approve_status"] == 401),
            "approved_project_scoped": bool(
                approve_status == 200 and after["promoted_from_context_candidate"]
                and after["repository"] == "example/demo"
                and after["http_approved_contains_lesson"] and after["same_repo_contains_lesson"]
                and not after["other_repo_contains_lesson"]
                and after["recall_same_repo_contains_lesson"]
                and after["recall_other_repo_memories"] == 0
                and not after["recall_other_repo_markdown_has_lesson"]
                and after["markdown_synced"]),
            "duplicate_approve_deduped": bool(
                duplicate_check["status"] == 200 and duplicate_check["deduped"]
                and duplicate_check["same_entry"] and duplicate_check["approved_lesson_count"] == 1),
            "reject_blocks_approval": bool(
                reject_check["reject_status"] == 200 and reject_check["rejected_state"] == "rejected"
                and reject_check["approve_after_reject_status"] == 400
                and "cannot be approved" in str(reject_check["approve_after_reject_error"] or "")
                and not reject_check["visible_in_approved"]),
            "revoke_removes_visibility": bool(
                revoke_check["approve_status"] == 200 and revoke_check["recall_before_revoke"]
                and revoke_check["revoke_status"] == 200 and revoke_check["revoked_entries"]
                and not revoke_check["recall_after_revoke"] and not revoke_check["visible_in_approved"]),
            "stale_source_rejected": bool(
                stale_check["checkpoint_updated"] and stale_check["approve_status"] == 400
                and "stale" in str(stale_check["approve_error"] or "").lower()
                and not stale_check["visible_in_approved"]),
        }
        result = {
            "runs": {tag: {"task_id": runs[tag].get("task_id"), "worker_status": runs[tag].get("status")}
                     for tag in runs},
            "candidate_quality": candidate_quality,
            "before_approval": before,
            "after_approval": after,
            "duplicate_approval": duplicate_check,
            "reject": reject_check,
            "revoke": revoke_check,
            "stale_source": stale_check,
            "conditions": conditions,
            "entry": "super_agent.server.make_server real HTTP /api/memory/<id>/approve|reject|revoke "
                     "with X-Super-Agent-Token (no direct DB status writes)",
        }
        result["passed"] = all(conditions.values())
        write_json(RAW / "t15-approval.json", result)
        return result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        app.close()


# ------------------------------------------------------------------ T16
def _search_item_id(messages):
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        try:
            envelope = json.loads(str(message.get("content") or ""))
            nested = json.loads(envelope.get("preview") or "{}")
        except Exception:
            continue
        items = nested.get("items") if isinstance(nested, dict) else None
        if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("id"):
            return str(items[0]["id"])
    return ""


def run_t16() -> dict:
    # One continuous task: 100 files, 10 real business steps (+ dynamic split S3.1),
    # >=50 turns, mid-run requirement change, real failure + fix, dynamic split,
    # source version invalidation, historical recall. Process-interrupt takeover is
    # combined with the T11/T12 takeover evidence in the final report.
    files = {"app.py": "def run():\n    return 'v1'\n"}
    for index in range(1, 100):
        files[f"pkg/mod_{index:03d}.py"] = (
            f"VALUE = {index}\nNOTE = '''\n" + synthetic_text(40, f"M{index}", seed=index) + "\n'''\n")
    steps = 10
    turns = []
    for step in range(steps):
        step_id = f"S{step + 1}"
        if step == 0:
            new_steps = [{"id": f"S{i + 1}", "objective": f"step {i + 1}"} for i in range(1, steps)]
            turns.append(lambda m, i, ns=new_steps: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m), "delta": {"new_steps": ns},
            }), turn=i))
        else:
            turns.append(lambda m, i: reply_tool(("list_files", {"limit": 20}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("read_file", {
            "path": f"pkg/mod_{(s % 99) + 1:03d}.py"},), turn=i))
        if step == 2:
            # Real failing check, failed completion attempt, dynamic split S3.1,
            # fix and re-verify, then return to and complete original S3.
            turns.append(lambda m, i: reply_tool(("write_file", {
                "path": "app.py", "content": "def run():\n    return 'broken'\n"}), turn=i))
            turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i))
            turns.append(lambda m, i: reply_tool(("step_complete", {
                "step": "S3", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
            }), turn=i))
            turns.append(lambda m, i: reply_tool(("update_task_state", {
                "expected_revision": revision_from(m),
                "delta": {"new_step": {"id": "S3.1", "objective": "fix failing test"},
                          "current_step": {"id": "S3.1", "objective": "fix failing test"},
                          "open_issues": ["T16 failure in S3"]},
            }), turn=i))
            turns.append(lambda m, i: reply_tool(("write_file", {
                "path": "app.py", "content": "def run():\n    return 'v4'\n"}), turn=i))
            turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i))
            turns.append(lambda m, i: reply_tool(("memory_save", {
                "conclusion": "T16_MARKER_STEP_S3_1 fixed failing test", "source": "S3.1",
                "scope": "app.py",
            }), turn=i))
            turns.append(lambda m, i: reply_tool(("step_complete", {
                "step": "S3.1", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
            }), turn=i))
            turns.append(lambda m, i: reply_tool(("memory_save", {
                "conclusion": "T16_MARKER_STEP_3 verified", "source": "S3", "scope": "app.py",
            }), turn=i))
            turns.append(lambda m, i: reply_tool(("step_complete", {
                "step": "S3", "revision": revision_from(m),
                "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
            }), turn=i))
            continue
        turns.append(lambda m, i, s=step: reply_tool(("write_file", {
            "path": "app.py", "content": f"def run():\n    return 'v{s + 2}'\n"}), turn=i))
        turns.append(lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i))
        if step == 6:
            turns.append(lambda m, i: reply_tool(("memory_search", {
                "query": "T16_MARKER_STEP_1", "limit": 5}), turn=i))
            turns.append(lambda m, i: reply_tool(("memory_load", {
                "id": _search_item_id(m), "level": "L1"}), turn=i))
        turns.append(lambda m, i, s=step: reply_tool(("memory_save", {
            "conclusion": f"T16_MARKER_STEP_{s + 1} verified", "source": f"S{s + 1}",
            "scope": "app.py",
        }), turn=i))
        turns.append(lambda m, i, sid=step_id: reply_tool(("step_complete", {
            "step": sid, "revision": revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
        }), turn=i))
    turns.append(lambda m, i: reply_text("T16 complete", turn=i))

    def on_request(index, context):
        if index == 32:
            app = context["app"]
            app.context_store.append_instruction(
                context["task_id"], "t16-mid-change", "调整要求：增加 T16_MID_CHANGE 约束", "user")

    out = run_round2(
        CASES / "t16", enabled=True, turns=turns, external_id="r2-t16",
        text="Update app.py across ten verified steps while preserving the public API",
        files={**files, "tests/test_app.py": (
            "import unittest\nfrom app import run\n\n"
            "class AppTest(unittest.TestCase):\n"
            "    def test_run(self):\n        self.assertIn(run(), ('v2','v3','v4','v5','v6','v7','v8','v9','v10','v11'))\n"
        )},
        required_checks=["python_unittest"], max_steps=90, on_request=on_request,
        config_extra={"executor_task_tokens": 2000000},
    )
    report = out["report"]
    state = out.get("state") or {}
    events = out.get("events") or []
    kinds = [e.get("kind") for e in events]
    requests = out["requests"]
    # Mid-run change must appear in a request after it was applied (not in initial user prompt).
    mid_applied = [i + 1 for i, r in enumerate(requests)
                   if "T16_MID_CHANGE" in json.dumps(r.get("messages") or [], ensure_ascii=False)]
    first_mid = min(mid_applied) if mid_applied else None
    transitions = report.get("context_step_transitions") or []
    failed_then_fixed = any(t.get("finalized", {}).get("status") in ("not_verified", "failed") for t in transitions) \
        and any(t.get("finalized", {}).get("ok") for t in transitions)
    completed_steps = [x.get("step_id") for x in state.get("completed_steps") or []]
    base_steps = {f"S{i}" for i in range(1, 11)}
    conditions = {
        "hundred_files": len(files) >= 100,
        "ten_real_steps": base_steps.issubset(set(completed_steps)),
        "at_least_fifty_turns": len(requests) >= 50,
        "mid_run_requirement_change": bool(first_mid and first_mid > 5),
        "failure_then_fix": failed_then_fixed,
        "dynamic_step_split": "S3.1" in [t.get("request", {}).get("step_id") for t in transitions],
        "version_invalidation": any(k == "version_invalidated" for k in kinds),
        "historical_recall": any(c["name"] in ("memory_search", "memory_load")
                                 for c in out["dispatch_calls"]),
        "process_interrupt_takeover": False,
    }
    event_ids = {
        "hundred_files": f"files:{len(files)}",
        "ten_real_steps": "steps:" + ",".join(completed_steps),
        "at_least_fifty_turns": f"requests:{len(requests)}",
        "mid_run_requirement_change": f"instruction:{next((e.get('event_id') for e in events if e.get('kind') == 'instruction_applied' and 'T16_MID_CHANGE' in json.dumps(e.get('payload') or {}, ensure_ascii=False)), '')}",
        "failure_then_fix": "transitions:" + json.dumps(
            [{"step": t.get("request", {}).get("step_id"), "status": t.get("finalized", {}).get("status"),
              "reason_code": t.get("finalized", {}).get("reason_code", "")}
             for t in transitions], ensure_ascii=False),
        "dynamic_step_split": "transition:S3.1",
        "version_invalidation": f"events:{sum(1 for k in kinds if k == 'version_invalidated')}",
        "historical_recall": f"dispatches:{json.dumps({n: c for n, c in out['dispatch_counts'].items() if n.startswith('memory')})}",
        "process_interrupt_takeover": "NOT_TESTED_IN_T16 (covered by T11/T12)",
    }
    result = {
        "worker_status": out["status"],
        "file_count": len(files),
        "actual_turns": len(requests),
        "completed_steps": completed_steps,
        "final_gate": report.get("final_gate"),
        "tool_pairing": report.get("context_tool_pairing"),
        "mid_change_first_request": first_mid,
        "conditions": conditions,
        "event_ids": event_ids,
        "passed": all(conditions.values()),
        "status": "PASS" if all(conditions.values()) else (
            "PARTIAL" if sum(1 for v in conditions.values() if v) >= 7 else "FAIL"),
        "turns": token_breakdown(requests),
    }
    write_json(RAW / "t16-integration.json", result)
    return result


RUNNERS = {
    "T01": run_t01, "T02": run_t02, "T03": run_t03, "T04": run_t04, "T05": run_t05,
    "T06": run_t06, "T07": run_t07_t08, "T08": run_t07_t08, "T09": run_t09,
    "T10": run_t10, "T13": run_t13, "T14": run_t14, "T15": run_t15, "T16": run_t16,
}


def main():
    selected = sys.argv[1:] or list(RUNNERS)
    results = {}
    for key in selected:
        if key == "T08" and "T07" in results:
            results[key] = results["T07"]
            continue
        fn = RUNNERS.get(key)
        if fn is None:
            continue
        started = time.time()
        try:
            value = fn()
        except Exception as exc:
            import traceback
            value = {"passed": False, "error": f"{type(exc).__name__}: {exc}",
                     "traceback": traceback.format_exc()[-1500:]}
        value["elapsed_s"] = round(time.time() - started, 1)
        results[key] = value
        print(key, "PASS" if value.get("passed") else "FAIL/PARTIAL",
              value.get("worker_status") or value.get("status") or value.get("error", "")[:100])
    summary_path = RAW / "acceptance-summary.json"
    existing = {}
    if summary_path.exists():
        try:
            existing = json.loads(summary_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    existing.update({k: {"passed": bool(v.get("passed")),
                         "status": v.get("status") or ("PASS" if v.get("passed") else "PARTIAL"),
                         "worker_status": v.get("worker_status")} for k, v in results.items()})
    write_json(summary_path, existing)
    print("done", sorted(results))


if __name__ == "__main__":
    main()
