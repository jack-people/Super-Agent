"""Round-2 P0-A/B/C + P1 reproduction probes (run before and after fixes).

Usage:  JIT_RUN_DIR=<batch> R2_MODE=before|after python -B tests/jit_remediation/round2_probe.py
Every sub-probe returns {passed, expected, observed}; the same script and
assertions run against the unfixed and fixed source.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
MODE = os.environ.get("R2_MODE", "after")
RAW = RUN / "raw" / MODE
CASES = RUN / "cases" / f"{MODE}-probe"
RAW.mkdir(parents=True, exist_ok=True)
CASES.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    ContextSettings, ContextStore, JITContextManager, reply_text, reply_tool,
    synthetic_text,
)
from round2_common import (  # noqa: E402
    completed_manager, loop_probe, make_evidence, run_round2, safe_call,
    start_manager_task, write_json,
)


def _revision_from(messages):
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message.get("role") == "system" and content.startswith("WORKING STATE"):
            try:
                return int(json.loads(content.split("\n", 1)[1])["revision"])
            except Exception:
                pass
    return 1


def _text_contains(messages, marker):
    return any(marker in str(m.get("content") or "") for m in messages)


# --------------------------------------------------------------------- P0-A
def probe_a1_manager_compile_only() -> dict:
    store = ContextStore.sqlite(CASES / "a1" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(), task_id="A1", owner="owner-a")
        start_manager_task(
            mgr, required_checks=["python_unittest"], task_id="A1", goal="fix login",
            constraints=["keep API"], acceptance=["login works"], user_prompt="fix login",
            instruction_event_id="A1:start",
            first_step={"id": "S1", "objective": "fix", "requires": [], "checks": ["python_unittest"]},
        )
        snap = "a" * 64
        req = mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                                artifact_refs=["app.py"], pending_checks=["python_unittest"])
        evidence = make_evidence(task_id="A1", step_id="S1", required_checks=["python_unittest"],
                                 snapshot=snap, instruction_version=mgr.state.instruction_version,
                                 passed_checks=["python_compile"], status="passed")
        finalized = mgr.finalize_step(verification=evidence, snapshot_sha256=snap)
        gate = mgr.final_gate(snapshot_sha256=snap)
        state = mgr.state
        observed = {"request": req, "finalized": finalized, "gate": gate,
                    "finished": state.finished, "completed": [x.get("step_id") for x in state.completed_steps],
                    "verification": state.verification}
        passed = (not finalized.get("ok")) and (not gate.get("ok")) and (not state.finished) \
            and not state.completed_steps
        return {"passed": passed, "expected": "compile-only evidence must not satisfy required python_unittest",
                "observed": observed}
    finally:
        store.close()


def probe_a2_two_required_one_passed() -> dict:
    store = ContextStore.sqlite(CASES / "a2" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(), task_id="A2", owner="owner-a")
        checks = ["python_unittest", "python_compile"]
        start_manager_task(
            mgr, required_checks=checks, task_id="A2", goal="fix login", constraints=[],
            acceptance=["login works"], user_prompt="fix login", instruction_event_id="A2:start",
            first_step={"id": "S1", "objective": "fix", "requires": [], "checks": checks},
        )
        snap = "b" * 64
        mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                          artifact_refs=["app.py"], pending_checks=checks)
        evidence = make_evidence(task_id="A2", step_id="S1", required_checks=checks,
                                 snapshot=snap, instruction_version=mgr.state.instruction_version,
                                 passed_checks=["python_compile"], status="passed")
        finalized = mgr.finalize_step(verification=evidence, snapshot_sha256=snap)
        gate = mgr.final_gate(snapshot_sha256=snap)
        passed = (not finalized.get("ok")) and (not gate.get("ok")) and not mgr.state.finished
        return {"passed": passed, "expected": "two required checks, only one passed -> blocked",
                "observed": {"finalized": finalized, "gate": gate,
                             "finished": mgr.state.finished,
                             "missing": finalized.get("missing")}}
    finally:
        store.close()


def probe_a3_both_required_passed_control() -> dict:
    store = ContextStore.sqlite(CASES / "a3" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(), task_id="A3", owner="owner-a")
        checks = ["python_unittest", "python_compile"]
        start_manager_task(
            mgr, required_checks=checks, task_id="A3", goal="fix login", constraints=[],
            acceptance=["login works"], user_prompt="fix login", instruction_event_id="A3:start",
            first_step={"id": "S1", "objective": "fix", "requires": [], "checks": checks},
        )
        mgr.sync_instructions()
        snap = "c" * 64
        mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                          artifact_refs=["app.py"], pending_checks=checks)
        evidence = make_evidence(task_id="A3", step_id="S1", required_checks=checks,
                                 snapshot=snap, instruction_version=mgr.state.instruction_version,
                                 passed_checks=checks, status="passed")
        finalized = mgr.finalize_step(verification=evidence, snapshot_sha256=snap)
        gate = mgr.final_gate(snapshot_sha256=snap)
        passed = bool(finalized.get("ok")) and bool(gate.get("ok")) and mgr.state.finished
        return {"passed": passed, "expected": "both required checks passed -> deliverable",
                "observed": {"finalized": finalized, "gate": gate, "finished": mgr.state.finished}}
    finally:
        store.close()


def probe_a4_empty_request_compile_evidence() -> dict:
    store = ContextStore.sqlite(CASES / "a4" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(), task_id="A4", owner="owner-a")
        start_manager_task(
            mgr, required_checks=["python_unittest"], task_id="A4", goal="fix", constraints=[],
            acceptance=["ok"], user_prompt="fix", instruction_event_id="A4:start",
            first_step={"id": "S1", "objective": "fix", "requires": [], "checks": ["python_unittest"]},
        )
        snap = "d" * 64
        mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                          artifact_refs=["app.py"], pending_checks=[])
        evidence = make_evidence(task_id="A4", step_id="S1", required_checks=["python_unittest"],
                                 snapshot=snap, instruction_version=mgr.state.instruction_version,
                                 passed_checks=["python_compile"], status="passed")
        finalized = mgr.finalize_step(verification=evidence, snapshot_sha256=snap)
        gate = mgr.final_gate(snapshot_sha256=snap)
        passed = (not finalized.get("ok")) and (not gate.get("ok"))
        return {"passed": passed, "expected": "empty pending_checks cannot cancel mandatory python_unittest",
                "observed": {"finalized": finalized, "gate": gate}}
    finally:
        store.close()


def probe_a5_failure_classification() -> dict:
    store = ContextStore.sqlite(CASES / "a5" / "ctx.sqlite")
    results = {}
    try:
        for index, fail_status in enumerate(("failed", "zero_tests", "timeout", "dependency_missing")):
            task_id = f"A5-{fail_status}"
            mgr = JITContextManager(store, ContextSettings(), task_id=task_id, owner="owner-a")
            start_manager_task(
                mgr, required_checks=["python_unittest"], task_id=task_id, goal="fix", constraints=[],
                acceptance=["ok"], user_prompt="fix", instruction_event_id=f"{task_id}:start",
                first_step={"id": "S1", "objective": "fix", "requires": [], "checks": ["python_unittest"]},
            )
            mgr.sync_instructions()
            snap = f"{index}" * 64
            mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                              artifact_refs=["app.py"], pending_checks=["python_unittest"])
            evidence = make_evidence(task_id=task_id, step_id="S1", required_checks=["python_unittest"],
                                     snapshot=snap, instruction_version=mgr.state.instruction_version,
                                     passed_checks=[], failed_checks={"python_unittest": fail_status},
                                     status=fail_status)
            finalized = mgr.finalize_step(verification=evidence, snapshot_sha256=snap)
            results[fail_status] = finalized
    finally:
        store.close()
    codes = {status: str(item.get("reason_code") or "") for status, item in results.items()}
    expected_codes = {"failed": "CHECK_FAILED", "zero_tests": "ZERO_TESTS",
                      "timeout": "CHECK_TIMEOUT", "dependency_missing": "DEPENDENCY_MISSING"}
    passed = all(not results[s].get("ok") and codes[s] == expected_codes[s] for s in expected_codes)
    return {"passed": passed, "expected": "distinct reason_code per failure class",
            "observed": {"reason_codes": codes, "results": results}}


def probe_a6_full_chain_compile_only() -> dict:
    snap_box = {}
    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
        }), turn=i),
        lambda m, i: reply_text("done after compile only", turn=i),
    ]
    out = run_round2(
        CASES / "a6-chain", enabled=True, turns=turns, external_id="r2-p0a-chain",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"}, required_checks=["python_unittest"],
    )
    state = out.get("state") or {}
    report = out.get("report") or {}
    verification = report.get("verification") or {}
    statuses = [t.get("finalized", {}).get("status") for t in report.get("context_step_transitions") or []]
    passed = (out["status"] != "ready_for_review" and not state.get("finished")
              and not (report.get("final_gate") or {}).get("ok")
              and verification.get("status") not in ("passed", "not_applicable")
              and "python_unittest" in json.dumps(out.get("events") or [], ensure_ascii=False))
    return {"passed": passed,
            "expected": "full chain: required python_unittest missing -> blocked, not ready_for_review",
            "observed": {"worker_status": out["status"], "finished": state.get("finished"),
                         "final_gate": report.get("final_gate"),
                         "verification": verification, "transitions": statuses,
                         "dispatch_counts": out.get("dispatch_counts"),
                         "completion_error": report.get("completion_error")}}


def probe_a7_full_chain_both_checks_consistent() -> dict:
    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_unittest", "python_compile"],
        }), turn=i),
        lambda m, i: reply_text("both checks passed", turn=i),
    ]
    out = run_round2(
        CASES / "a7-chain", enabled=True, turns=turns, external_id="r2-p0a-both",
        text="Update app.py so run() returns v2 and verify it",
        files={
            "app.py": "def run():\n    return 'v1'\n",
            "tests/test_app.py": (
                "import unittest\nfrom app import run\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_run(self):\n        self.assertEqual(run(), 'v2')\n"
            ),
        },
        required_checks=["python_unittest", "python_compile"],
    )
    report = out.get("report") or {}
    verification = report.get("verification") or {}
    state = out.get("state") or {}
    gate = report.get("final_gate") or {}
    steps = (state.get("completed_steps") or [])
    step_evidence = (steps[0].get("evidence") or {}) if steps else {}
    consistent = (out["status"] == "ready_for_review" and gate.get("ok")
                  and verification.get("status") in ("passed", "exempt")
                  and verification.get("status") == state.get("verification", {}).get("status")
                  and step_evidence.get("status") == "passed")
    passed = consistent
    return {"passed": passed,
            "expected": "positive delivery with consistent manager/executor/report/DB verification",
            "observed": {"worker_status": out["status"], "final_gate": gate,
                         "report_verification": verification, "state_verification": state.get("verification"),
                         "step_evidence_status": step_evidence.get("status"),
                         "completion_error": report.get("completion_error")}}


def probe_a8_full_chain_readonly_required_test() -> dict:
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": [],
        }), turn=i),
        lambda m, i: reply_text("read-only done", turn=i),
    ]
    out = run_round2(
        CASES / "a8-chain", enabled=True, turns=turns, external_id="r2-p0a-readonly-required",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        instructions=["现在只分析，不再修改"],
        required_checks=["python_unittest"],
    )
    report = out.get("report") or {}
    state = out.get("state") or {}
    passed = (out["status"] != "ready_for_review" and not state.get("finished")
              and not (report.get("final_gate") or {}).get("ok"))
    return {"passed": passed,
            "expected": "readonly task that still requires python_unittest must not deliver",
            "observed": {"worker_status": out["status"], "readonly": state.get("readonly"),
                         "finished": state.get("finished"), "final_gate": report.get("final_gate"),
                         "verification": report.get("verification")}}


def probe_a9_full_chain_readonly_exempt_consistent() -> dict:
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "app.py"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": [],
        }), turn=i),
        lambda m, i: reply_text("read-only diagnosis complete", turn=i),
    ]
    out = run_round2(
        CASES / "a9-chain", enabled=True, turns=turns, external_id="r2-p0a-readonly-exempt",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        instructions=["现在只分析，不再修改"], required_checks=[],
    )
    report = out.get("report") or {}
    state = out.get("state") or {}
    verification = report.get("verification") or {}
    gate = report.get("final_gate") or {}
    passed = (out["status"] == "ready_for_review" and gate.get("ok")
              and verification.get("status") in ("exempt", "not_applicable", "passed")
              and verification.get("status") != "not_verified"
              and state.get("verification", {}).get("status") in ("exempt", "not_applicable", "passed"))
    return {"passed": passed,
            "expected": "legal readonly exemption is reported consistently as exempt, never not_verified",
            "observed": {"worker_status": out["status"], "final_gate": gate,
                         "report_verification": verification, "state_verification": state.get("verification")}}


def probe_a10_full_chain_check_then_write() -> dict:
    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_unittest"}), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v3'\n"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_unittest"],
        }), turn=i),
        lambda m, i: reply_text("done after post-check write", turn=i),
    ]
    out = run_round2(
        CASES / "a10-chain", enabled=True, turns=turns, external_id="r2-p0a-check-write",
        text="Update app.py so run() returns v2 and verify it",
        files={
            "app.py": "def run():\n    return 'v1'\n",
            "tests/test_app.py": (
                "import unittest\nfrom app import run\n\n"
                "class AppTest(unittest.TestCase):\n"
                "    def test_run(self):\n        self.assertEqual(run(), 'v2')\n"
            ),
        },
        required_checks=["python_unittest"],
    )
    report = out.get("report") or {}
    passed = out["status"] != "ready_for_review" and not (out.get("state") or {}).get("finished")
    return {"passed": passed, "expected": "file changed after check -> evidence stale, blocked",
            "observed": {"worker_status": out["status"], "final_gate": report.get("final_gate"),
                         "verification": report.get("verification"),
                         "completion_error": report.get("completion_error")}}


# --------------------------------------------------------------------- P0-B
def _race_update_state(store: ContextStore, on_race):
    original = store.update_state
    fired = {"done": False}

    def wrapped(state, expected_revision):
        if not fired["done"] and state.final_gate.get("ok"):
            fired["done"] = True
            on_race()
        return original(state, expected_revision)

    store.update_state = wrapped


def probe_b1_instruction_during_gate_commit() -> dict:
    task_id = "B1"
    store, mgr = completed_manager(task_id, CASES / "b1" / "ctx.sqlite",
                                   required_checks=["python_compile"], snapshot="a" * 64)
    try:
        race_info = {}

        def second_writer():
            writer = JITContextManager(store, ContextSettings(), task_id=task_id, owner="owner-a")
            writer.append_instruction(event_id="race-inst-1", text="调整要求：现在只分析，不再修改")
            race_info["sync"] = writer.sync_instructions()

        _race_update_state(store, second_writer)
        gate = mgr.final_gate(snapshot_sha256="a" * 64)
        state = mgr.state
        stored_gate = state.final_gate or {}
        passed = (not gate.get("ok")) and not stored_gate.get("ok")
        return {"passed": passed,
                "expected": "new instruction committed between read and persist -> gate must not succeed",
                "observed": {"gate": gate, "state_final_gate": stored_gate,
                             "state_instruction_version": state.instruction_version,
                             "state_revision": state.revision, "race": race_info}}
    finally:
        store.close()


def probe_b2_state_change_during_gate_commit() -> dict:
    task_id = "B2"
    store, mgr = completed_manager(task_id, CASES / "b2" / "ctx.sqlite",
                                   required_checks=["python_compile"], snapshot="b" * 64)
    try:
        def second_writer():
            writer = JITContextManager(store, ContextSettings(), task_id=task_id, owner="owner-a")
            writer.mutate(lambda s: (
                setattr(s, "finished", False),
                s.milestones.append({"id": "S2", "status": "pending", "objective": "extra work"}),
            ), expected_revision=writer.state.revision)

        _race_update_state(store, second_writer)
        gate = mgr.final_gate(snapshot_sha256="b" * 64)
        state = mgr.state
        passed = (not gate.get("ok")) and not (state.final_gate or {}).get("ok") and not state.finished
        return {"passed": passed,
                "expected": "task reopened during gate commit -> no stale ready_for_review",
                "observed": {"gate": gate, "state_final_gate": state.final_gate,
                             "finished": state.finished, "revision": state.revision}}
    finally:
        store.close()


def probe_b3_lease_lost() -> dict:
    task_id = "B3"
    store, mgr = completed_manager(task_id, CASES / "b3" / "ctx.sqlite",
                                   required_checks=["python_compile"], snapshot="c" * 64)
    try:
        until = (datetime.now(timezone.utc) + timedelta(seconds=3600)).isoformat(timespec="milliseconds")
        # Simulate lease expiry, then a real takeover by another owner.
        with store.tx() as db:
            db.execute("UPDATE ctx_task_states SET lease_until=? WHERE task_id=?",
                       ("2000-01-01T00:00:00.000+00:00", task_id))
        acquired = store.acquire_lease(task_id, "other-owner", until)
        gate = mgr.final_gate(snapshot_sha256="c" * 64)
        passed = (not gate.get("ok")) and bool(acquired) and gate.get("reason_code") == "LEASE_LOST"
        return {"passed": passed,
                "expected": "lease held by another owner -> gate blocked with lease reason",
                "observed": {"gate": gate, "lease_acquired_by_other": acquired,
                             "state_final_gate": mgr.state.final_gate}}
    finally:
        store.close()


def probe_b4_full_chain_cached_gate() -> dict:
    def on_delete(sandbox_id, context):
        app = context["app"]
        main = (app.workers.executor.client.created_sandboxes or [{}])[0].get("id")
        if sandbox_id != main:
            return  # ignore disposable check sandboxes; race only after the main sandbox gate
        if context.get("race_done"):
            return
        context["race_done"] = True
        writer = JITContextManager(app.context_store, ContextSettings(),
                                   task_id=context["task_id"], owner=str(context["owner"]))
        writer.append_instruction(event_id="late-after-gate", text="调整要求：现在只分析，不再修改")
        context["late_sync"] = writer.sync_instructions()

    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("verified v2", turn=i),
    ]
    out = run_round2(
        CASES / "b4-chain", enabled=True, turns=turns, external_id="r2-p0b-cache",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        required_checks=["python_compile"], on_sandbox_delete=on_delete,
    )
    report = out.get("report") or {}
    state = out.get("state") or {}
    gate = report.get("final_gate") or {}
    passed = (out["status"] != "ready_for_review" and not gate.get("ok")
              and not (state.get("final_gate") or {}).get("ok")
              and not out.get("candidates"))
    return {"passed": passed,
            "expected": "new instruction after in-loop gate -> cached gate must not deliver or submit candidate",
            "observed": {"worker_status": out["status"], "report_final_gate": gate,
                         "state_final_gate": state.get("final_gate"),
                         "state_instruction_version": state.get("instruction_version"),
                         "candidates": len(out.get("candidates") or []),
                         "completion_error": report.get("completion_error")}}


def probe_b5_full_chain_final_answer_race() -> dict:
    def on_request(index, context):
        if index == 3:
            app = context["app"]
            app.context_store.append_instruction(
                context["task_id"], "late-before-final-gate", "调整要求：现在只分析，不再修改", "user")

    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("verified v2", turn=i),
    ]
    out = run_round2(
        CASES / "b5-chain", enabled=True, turns=turns, external_id="r2-p0b-final-race",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        required_checks=["python_compile"], on_request=on_request,
    )
    report = out.get("report") or {}
    state = out.get("state") or {}
    passed = (out["status"] != "ready_for_review"
              and not (report.get("final_gate") or {}).get("ok")
              and not (state.get("final_gate") or {}).get("ok")
              and not out.get("candidates"))
    return {"passed": passed,
            "expected": "instruction arriving before final answer -> gate syncs and blocks",
            "observed": {"worker_status": out["status"], "report_final_gate": report.get("final_gate"),
                         "state_final_gate": state.get("final_gate"),
                         "state_instruction_version": state.get("instruction_version"),
                         "completion_error": report.get("completion_error")}}


def probe_b6_full_chain_before_verification_write() -> dict:
    def on_request(index, context):
        if index == 2:
            context["app"].context_store.append_instruction(
                context["task_id"], "late-before-verify", "调整要求：现在只分析，不再修改", "user")

    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["app.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("verified v2", turn=i),
    ]
    out = run_round2(
        CASES / "b6-chain", enabled=True, turns=turns, external_id="r2-p0b-before-verify",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        required_checks=["python_compile"], on_request=on_request,
    )
    report = out.get("report") or {}
    state = out.get("state") or {}
    passed = (out["status"] != "ready_for_review"
              and not (report.get("final_gate") or {}).get("ok")
              and not (state.get("final_gate") or {}).get("ok"))
    return {"passed": passed,
            "expected": "instruction arrives before verification write -> finalize sees version change and blocks",
            "observed": {"worker_status": out["status"], "report_final_gate": report.get("final_gate"),
                         "state_final_gate": state.get("final_gate"),
                         "state_instruction_version": state.get("instruction_version"),
                         "transitions": [t.get("finalized") for t in report.get("context_step_transitions") or []]}}


# --------------------------------------------------------------------- P0-C
def probe_c1_loop_payload_shape_a() -> dict:
    out = loop_probe(
        task_id="C1", db_path=CASES / "c1" / "ctx.sqlite",
        poll_batches=[[{"id": "evt-a", "seq": 2, "payload": "{\"text\":\"只分析，不再修改\"}"}]],
        turns=[
            lambda m, i: reply_tool(("write_file", {"path": "x.py", "content": "x = 1\n"}), turn=i),
            lambda m, i: reply_text("done", turn=i),
        ],
    )
    state = out["state"]
    writes = [c for c in out["spy_calls"] if c["name"] == "write_file"]
    inbox_rows = [r for r in out["instructions"] if "只分析" in str(r.get("text") or "")]
    passed = (state.get("readonly") is True and not writes and len(inbox_rows) == 1
              and state.get("instruction_version", 0) >= 3)
    return {"passed": passed,
            "expected": "serialized payload shape enters readonly before write; no write dispatch",
            "observed": {"readonly": state.get("readonly"), "write_dispatches": len(writes),
                         "inbox_rows": inbox_rows, "instruction_version": state.get("instruction_version"),
                         "spy_calls": out["spy_calls"]}}


def probe_c2_loop_shape_b_control() -> dict:
    out = loop_probe(
        task_id="C2", db_path=CASES / "c2" / "ctx.sqlite",
        poll_batches=[[{"id": "evt-b", "seq": 2, "text": "只分析，不再修改"}]],
        turns=[
            lambda m, i: reply_tool(("write_file", {"path": "x.py", "content": "x = 1\n"}), turn=i),
            lambda m, i: reply_text("done", turn=i),
        ],
    )
    state = out["state"]
    writes = [c for c in out["spy_calls"] if c["name"] == "write_file"]
    passed = state.get("readonly") is True and not writes
    return {"passed": passed, "expected": "top-level text shape works (control)",
            "observed": {"readonly": state.get("readonly"), "write_dispatches": len(writes)}}


def probe_c3_loop_mid_batch_shrink() -> dict:
    out = loop_probe(
        task_id="C3", db_path=CASES / "c3" / "ctx.sqlite",
        poll_batches=[[], [{"id": "evt-a2", "seq": 3, "payload": "{\"text\":\"只分析，不再修改\"}"}]],
        turns=[
            lambda m, i: reply_tool(("read_file", {"path": "a.py"}),
                                    ("write_file", {"path": "x.py", "content": "x = 1\n"}), turn=i),
            lambda m, i: reply_text("done", turn=i),
        ],
    )
    state = out["state"]
    names = [c["name"] for c in out["spy_calls"]]
    passed = (state.get("readonly") is True and "write_file" not in names and names.count("read_file") == 1)
    return {"passed": passed,
            "expected": "instruction arriving mid-batch stops later write tool in the same batch",
            "observed": {"readonly": state.get("readonly"), "spy_calls": names}}


def probe_c4_full_chain_real_router_shape_a() -> dict:
    follow = {"result": None}
    thread_key = "r2-probe-c4-thread"

    def on_request(index, context):
        if index != 0:
            return
        app = context["app"]
        payload = {
            "source": "manual", "external_id": "r2-follow-1", "repository": "example/demo",
            "actor": "local-user", "kind": "issue", "text": "调整要求：现在只分析，不再修改",
            "addressed": True, "thread_key": thread_key,
        }
        follow["result"] = app.engine.receive(payload)
        follow["task_id"] = context["task_id"]

    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_text("readonly after real followup", turn=i),
    ]
    out = run_round2(
        CASES / "c4-chain", enabled=True, turns=turns, external_id="r2-p0c-router",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        event_thread_key=thread_key, on_request=on_request,
    )
    state = out.get("state") or {}
    inbox_rows = [r for r in out.get("instructions") or [] if "只分析" in str(r.get("text") or "")]
    write_count = int((out.get("dispatch_counts") or {}).get("write_file", 0))
    passed = (state.get("readonly") is True and write_count == 0
              and len(inbox_rows) == 1
              and (follow.get("result") or {}).get("decision") == "continued")
    return {"passed": passed,
            "expected": "real Router follow-up (payload JSON string) -> readonly, zero write dispatch, one row",
            "observed": {"readonly": state.get("readonly"), "write_dispatches": write_count,
                         "inbox_rows": inbox_rows, "follow_up": follow.get("result"),
                         "dispatch_counts": out.get("dispatch_counts"),
                         "instruction_version": state.get("instruction_version")}}


def probe_c5_full_chain_duplicate_shape_b() -> dict:
    turns = [
        lambda m, i: reply_tool(("write_file", {"path": "app.py",
                                                "content": "def run():\n    return 'v2'\n"}), turn=i),
        lambda m, i: reply_text("done", turn=i),
    ]
    out = run_round2(
        CASES / "c5-chain", enabled=True, turns=turns, external_id="r2-p0c-dup",
        text="Update app.py so run() returns v2 and verify it",
        files={"app.py": "def run():\n    return 'v1'\n"},
        synthetic_events=[{"id": "evt-b", "seq": 2, "text": "只分析，不再修改"}],
    )
    state = out.get("state") or {}
    inbox_rows = [r for r in out.get("instructions") or [] if "只分析" in str(r.get("text") or "")]
    passed = (state.get("readonly") is True and len(inbox_rows) == 1
              and int((out.get("dispatch_counts") or {}).get("write_file", 0)) == 0)
    return {"passed": passed,
            "expected": "single durable ingress: one instruction row, one version bump, no duplicate injection",
            "observed": {"readonly": state.get("readonly"), "inbox_rows": inbox_rows,
                         "instruction_rows_total": len(out.get("instructions") or []),
                         "instruction_version": state.get("instruction_version"),
                         "write_dispatches": int((out.get("dispatch_counts") or {}).get("write_file", 0)),
                         "open_issues": state.get("open_issues")}}


def probe_c6_loop_cross_thread_same_seq() -> dict:
    events = [
        {"seq": 2, "thread_id": "T1", "payload": "{\"text\":\"只分析，不再修改\"}"},
        {"seq": 2, "thread_id": "T2",
         "payload": "{\"text\":\"补充：导出 CSV\",\"delta\":{\"constraints\":{\"add\":[\"CSV 导出\"]}}}"},
    ]
    out = loop_probe(
        task_id="C6", db_path=CASES / "c6" / "ctx.sqlite",
        poll_batches=[events],
        turns=[
            lambda m, i: reply_tool(("write_file", {"path": "x.py", "content": "x = 1\n"}), turn=i),
            lambda m, i: reply_text("done", turn=i),
        ],
    )
    state = out["state"]
    constraints = state.get("constraints") or []
    inbox_rows = [r for r in out["instructions"] if str(r.get("event_id") or "").find("start") < 0
                  and r.get("seq", 0) > 1]
    passed = (state.get("readonly") is True and any("CSV 导出" in c for c in constraints)
              and len(inbox_rows) == 2
              and int((state.get("instruction_version") or 0)) >= 4)
    return {"passed": passed,
            "expected": "same seq from two threads -> distinct stable IDs, both applied once",
            "observed": {"readonly": state.get("readonly"), "constraints": constraints,
                         "inbox_rows": inbox_rows, "instruction_version": state.get("instruction_version")}}


def probe_c7_loop_malformed_retained() -> dict:
    out = loop_probe(
        task_id="C7", db_path=CASES / "c7" / "ctx.sqlite",
        poll_batches=[[{"id": "bad-1", "seq": 9, "payload": "{not-json"}]],
        turns=[lambda m, i: reply_text("done", turn=i)],
    )
    rows = out["instructions"]
    events = out["events"]
    retained = [r for r in rows if "not-json" in str(r.get("text") or "")] or [
        e for e in events if "malformed" in str(e.get("kind") or "")]
    passed = bool(retained) and out["result"].get("status") == "completed"
    return {"passed": passed,
            "expected": "malformed payload retained for review, not silently dropped",
            "observed": {"retained": retained, "instruction_rows": rows,
                         "result_status": out["result"].get("status")}}


def probe_c8_ack_crash_recovery() -> dict:
    from common import event
    from super_agent.bootstrap.application import Application
    from super_agent.config import Config
    from tests.test_direct_model_executor import _init_git_repo

    root = CASES / "c8"
    repo = root / "repo"
    _init_git_repo(repo)
    app = Application(root / "state", Config(
        executor_mode="direct_model", workspace_root=str(repo),
        evaluator_endpoint="http://127.0.0.1:9/v1", evaluator_model="fake",
        executor_model="fake", evaluator_api_key_env="SA_UNUSED",
        opensandbox_domain="http://127.0.0.1:8080", step_delay=0, task_timeout=30,
        mandate_permissions=("workspace.read", "workspace.write"),
        context_management_enabled=True,
    ))
    try:
        thread_key = "r2-probe-c8"
        created = app.engine.receive({**event("Update app.py so run() returns v2 and verify it", "r2-c8-1"),
                                     "thread_key": thread_key})
        task_id = created["task_id"]
        claimed = app.engine.claim(worker_id="probe")
        follow = app.engine.receive({**event("调整要求：只分析，不再修改", "r2-c8-2"),
                                     "thread_key": thread_key})
        assignment_id = claimed["assignment_id"]
        store = app.store
        polled = store.poll_assignment_events(assignment_id, acknowledge=False)
        again = store.poll_assignment_events(assignment_id, acknowledge=False)
        if polled:
            store.ack_assignment_events(assignment_id, polled[0].get("thread_id"), polled[0]["seq"])
        after_ack = store.poll_assignment_events(assignment_id, acknowledge=False)
        passed = (follow.get("decision") == "continued" and len(polled) >= 1
                  and len(again) == len(polled) and after_ack == []
                  and "payload" in polled[0])
        return {"passed": passed,
                "expected": "peek does not advance cursor; ack after durable ingestion clears; crash re-delivers",
                "observed": {"decision": follow.get("decision"), "polled": polled, "again": again,
                             "after_ack": after_ack, "task_id": task_id}}
    finally:
        app.close()


def probe_c9_readonly_covers_tools_control() -> dict:
    out = loop_probe(
        task_id="C9", db_path=CASES / "c9" / "ctx.sqlite",
        poll_batches=[[{"id": "evt-b", "seq": 2, "text": "只分析，不再修改"}]],
        turns=[
            lambda m, i: reply_tool(
                ("run_command", {"argv": ["python3", "-c", "print(1)"]}),
                ("apply_patch", {"patch": "*** Begin Patch\n*** End Patch\n"}),
                ("edit_file", {"path": "a.py", "old": "a", "new": "b"}),
                turn=i),
            lambda m, i: reply_text("done", turn=i),
        ],
    )
    names = [c["name"] for c in out["spy_calls"]]
    passed = out["state"].get("readonly") is True and not names
    return {"passed": passed,
            "expected": "readonly blocks command/patch/edit tools (control)",
            "observed": {"spy_calls": names, "readonly": out["state"].get("readonly")}}


# ------------------------------------------------------------- P1 reproduction
def probe_t03_pin_expiry() -> dict:
    store = ContextStore.sqlite(CASES / "t03" / "ctx.sqlite")
    try:
        mgr = JITContextManager(store, ContextSettings(), task_id="T03", owner="owner-a")
        checks = ["python_compile"]
        start_manager_task(
            mgr, required_checks=checks, task_id="T03", goal="pin expiry", constraints=["keep API"],
            acceptance=["ok"], user_prompt="pin expiry probe", instruction_event_id="T03:start",
            first_step={"id": "S1", "objective": "S1", "requires": [], "checks": checks},
        )
        mgr.update_state({"new_steps": [{"id": "S2", "objective": "S2"},
                                        {"id": "S3", "objective": "S3"}]},
                         expected_revision=mgr.state.revision)
        info = mgr.memory.save("T03", info_type="source", content="PIN_MARKER_001 must stay through S2",
                               content_ref="pin.txt", source_version="v1")["id"]
        pin = mgr.memory.pin("T03", info, expires_step="S2", reason="PIN_REASON keep through S2",
                             step_id="S1")
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "pin expiry probe"}]
        s1 = mgr.before_request(list(messages), [], 1)
        s1_present = _text_contains(s1.messages, "PIN_MARKER_001")
        snap1 = "1" * 64
        mgr.step_complete(step_id="S1", revision=mgr.state.revision,
                          artifact_refs=["app.py"], pending_checks=checks)
        ev1 = make_evidence(task_id="T03", step_id="S1", required_checks=checks, snapshot=snap1,
                            instruction_version=mgr.state.instruction_version,
                            scope_hashes={"app.py": "a" * 64})
        f1 = mgr.finalize_step(verification=ev1, snapshot_sha256=snap1)
        s2 = mgr.before_request(list(messages), [], 2)
        s2_present = _text_contains(s2.messages, "PIN_MARKER_001")
        snap2 = "2" * 64
        mgr.step_complete(step_id="S2", revision=mgr.state.revision,
                          artifact_refs=["app.py"], pending_checks=checks)
        ev2 = make_evidence(task_id="T03", step_id="S2", required_checks=checks, snapshot=snap2,
                            instruction_version=mgr.state.instruction_version,
                            scope_hashes={"app.py": "a" * 64})
        f2 = mgr.finalize_step(verification=ev2, snapshot_sha256=snap2)
        s3 = mgr.before_request(list(messages), [], 3)
        s3_present = _text_contains(s3.messages, "PIN_MARKER_001")
        passed = bool(pin.get("ok")) and s1_present and s2_present and not s3_present \
            and bool(f1.get("ok")) and bool(f2.get("ok"))
        return {"passed": passed,
                "expected": "pin expires_step='S2' visible in S1/S2 requests, absent in S3",
                "observed": {"pin": pin, "s1_present": s1_present, "s2_present": s2_present,
                             "s3_present": s3_present, "f1": f1.get("status"), "f2": f2.get("status"),
                             "current_step": mgr.state.current_step.get("id"),
                             "workset": [w.to_dict() for w in store.workset("T03", "S1")]}}
    finally:
        store.close()


def probe_t05_write_invalidation() -> dict:
    turns = [
        lambda m, i: reply_tool(("read_file", {"path": "models.py"}), turn=i),
        lambda m, i: reply_tool(("memory_save", {
            "conclusion": "MODEL_DEP_CONCLUSION status depends on models.py",
            "source": "models.py", "scope": "models.py",
        }), turn=i),
        lambda m, i: reply_tool(("write_file", {"path": "models.py",
                                                "content": "STATUS = 'active'\n"}), turn=i),
        lambda m, i: reply_tool(("run_check", {"profile": "python_compile"}), turn=i),
        lambda m, i: reply_tool(("step_complete", {
            "step": "S1", "revision": _revision_from(m),
            "artifact_refs": ["models.py"], "pending_checks": ["python_compile"],
        }), turn=i),
        lambda m, i: reply_text("done", turn=i),
    ]
    out = run_round2(
        CASES / "t05-chain", enabled=True, turns=turns, external_id="r2-t05-invalidation",
        text="Update models.py so STATUS is active and verify it",
        files={"models.py": "STATUS = 'disabled'\n"}, required_checks=["python_compile"],
    )
    events = out.get("events") or []
    invalidation = [e for e in events if e.get("kind") == "version_invalidated"]
    stale_conclusions = [e for e in events if e.get("kind") == "dependency_added"
                         and "MODEL_DEP_CONCLUSION" in json.dumps(e.get("payload") or {}, ensure_ascii=False)]
    # The conclusion info status is inspected through the context store snapshot in report.
    report_state = (out.get("report") or {}).get("context", {}).get("state", {})
    passed = bool(invalidation) and bool(stale_conclusions)
    return {"passed": passed,
            "expected": "real write_file triggers version invalidation of dependency on models.py",
            "observed": {"invalidation_events": invalidation, "conclusion_deps": stale_conclusions,
                         "worker_status": out["status"],
                         "context_events": [e.get("kind") for e in events],
                         "final_gate": (out.get("report") or {}).get("final_gate")}}


def probe_t06_fixed_budget_metrics() -> dict:
    store = ContextStore.sqlite(CASES / "t06" / "ctx.sqlite")
    try:
        settings = ContextSettings(target_tokens=16000, soft_limit_tokens=12000, reserve_tokens=4096,
                                   tool_preview_chars=3000, max_pinned_tokens=200000)
        mgr = JITContextManager(store, settings, task_id="T06", owner="owner-a")
        start_manager_task(
            mgr, required_checks=[], task_id="T06", goal="capacity", constraints=["keep API"],
            acceptance=["ok"], user_prompt="capacity probe", instruction_event_id="T06:start",
            first_step={"id": "S1", "objective": "load", "requires": [], "checks": []},
        )
        raw_tokens = 64000
        content = synthetic_text(raw_tokens, "RAW_64K_MARKER", 7)
        saved = mgr.memory.save("T06", info_type="tool_output", content=content,
                                source_step="S1", source_version="v1")["id"]
        mgr.memory.pin("T06", saved, expires_step="S9", reason="capacity", step_id="S1")
        t0 = time.monotonic()
        try:
            assembly = mgr.before_request(
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "capacity probe"}], [], 1)
            metrics = assembly.metrics
            outcome = "assembled"
        except Exception as exc:
            metrics = getattr(exc, "metrics", {})
            outcome = f"blocked:{type(exc).__name__}"
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        required_keys = {"degradation_actions", "final_request_tokens", "raw_input_tokens",
                         "target_tokens", "soft_limit_tokens", "reserve_tokens"}
        passed = (outcome in ("assembled",) or outcome.startswith("blocked:ContextBudgetError")) \
            and required_keys <= set(metrics) and metrics.get("target_tokens") == 16000
        return {"passed": passed,
                "expected": "fixed 16K/12K/4096 budget metrics include raw size, truncation, final size, actions",
                "observed": {"outcome": outcome, "elapsed_ms": elapsed_ms,
                             "raw_tokens": raw_tokens, "metrics": metrics,
                             "estimated_tokens": metrics.get("estimated_input_tokens"),
                             "degraded": list(assembly.degraded) if outcome == "assembled" else []}}
    finally:
        store.close()


PROBES = {
    "P0-A1_manager_compile_only": probe_a1_manager_compile_only,
    "P0-A2_two_required_one_passed": probe_a2_two_required_one_passed,
    "P0-A3_both_required_passed_control": probe_a3_both_required_passed_control,
    "P0-A4_empty_request_compile_evidence": probe_a4_empty_request_compile_evidence,
    "P0-A5_failure_classification": probe_a5_failure_classification,
    "P0-A6_full_chain_compile_only": probe_a6_full_chain_compile_only,
    "P0-A7_full_chain_both_checks_consistent": probe_a7_full_chain_both_checks_consistent,
    "P0-A8_full_chain_readonly_required_test": probe_a8_full_chain_readonly_required_test,
    "P0-A9_full_chain_readonly_exempt_consistent": probe_a9_full_chain_readonly_exempt_consistent,
    "P0-A10_full_chain_check_then_write": probe_a10_full_chain_check_then_write,
    "P0-B1_instruction_during_gate_commit": probe_b1_instruction_during_gate_commit,
    "P0-B2_state_change_during_gate_commit": probe_b2_state_change_during_gate_commit,
    "P0-B3_lease_lost": probe_b3_lease_lost,
    "P0-B4_full_chain_cached_gate": probe_b4_full_chain_cached_gate,
    "P0-B5_full_chain_final_answer_race": probe_b5_full_chain_final_answer_race,
    "P0-B6_full_chain_before_verification_write": probe_b6_full_chain_before_verification_write,
    "P0-C1_loop_payload_shape_a": probe_c1_loop_payload_shape_a,
    "P0-C2_loop_shape_b_control": probe_c2_loop_shape_b_control,
    "P0-C3_loop_mid_batch_shrink": probe_c3_loop_mid_batch_shrink,
    "P0-C4_full_chain_real_router_shape_a": probe_c4_full_chain_real_router_shape_a,
    "P0-C5_full_chain_duplicate_shape_b": probe_c5_full_chain_duplicate_shape_b,
    "P0-C6_loop_cross_thread_same_seq": probe_c6_loop_cross_thread_same_seq,
    "P0-C7_loop_malformed_retained": probe_c7_loop_malformed_retained,
    "P0-C8_ack_crash_recovery": probe_c8_ack_crash_recovery,
    "P0-C9_readonly_covers_tools_control": probe_c9_readonly_covers_tools_control,
    "P1-T03_pin_expiry": probe_t03_pin_expiry,
    "P1-T05_write_invalidation": probe_t05_write_invalidation,
    "P1-T06_fixed_budget_metrics": probe_t06_fixed_budget_metrics,
}


def main():
    results = {}
    started = time.time()
    for name, fn in PROBES.items():
        t0 = time.time()
        result = safe_call(fn)
        result["elapsed_s"] = round(time.time() - t0, 3)
        results[name] = result
        print(f"{name}: {'PASS' if result.get('passed') else 'FAIL'}"
              + (f" ({result.get('error', '')[:120]})" if result.get("error") else ""))
    passed = sum(1 for item in results.values() if item.get("passed"))
    payload = {
        "run_id": RUN.name, "mode": MODE, "generated_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_s": round(time.time() - started, 2),
        "summary": {"total": len(results), "passed": passed, "failed": len(results) - passed},
        "probes": results,
    }
    write_json(RAW / "p0-probe.json", payload)
    write_json(RAW / "p0-probe-summary.json", {
        "mode": MODE, "summary": payload["summary"],
        "results": {k: {"passed": bool(v.get("passed")), "expected": v.get("expected"),
                        "error": v.get("error")} for k, v in results.items()},
    })
    print(f"mode={MODE} total={len(results)} passed={passed} failed={len(results) - passed}")


if __name__ == "__main__":
    main()
