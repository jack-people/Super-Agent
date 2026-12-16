"""Round-2 T11/T12 acceptance: real two-process crash takeover + storage evidence.

Requires an isolated PostgreSQL test database in ACCEPTANCE_PG_DSN; the schema
is dropped and recreated before every scenario (no reliance on leftovers).
Writes raw/after/t11-takeover.json and raw/after/t12-storage.json.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = Path(os.environ.get("JIT_RUN_DIR", str(HERE.parent)))
RAW = RUN / "raw" / "after"
CASES = RUN / "cases" / "takeover"
for directory in (RAW, CASES):
    directory.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(HERE))

from common import ContextSettings, ContextStore, JITContextManager  # noqa: E402
from round2_common import completed_manager, make_evidence, write_json  # noqa: E402
from super_agent.bootstrap.application import Application  # noqa: E402
from super_agent.infrastructure.store_factory import create_store  # noqa: E402
from super_agent.runtime.context.config import settings_from_config  # noqa: E402

WORKER = HERE / "r2_takeover_worker.py"
DSN = os.environ.get("ACCEPTANCE_PG_DSN", "")
LEASE_SECONDS = 3.0
WAIT_SECONDS = 3.8


# ------------------------------------------------------------------ helpers
def reset_pg() -> None:
    import psycopg
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def pg_state(task_id: str) -> dict:
    import psycopg
    import psycopg.rows
    out: dict[str, Any] = {"task_id": task_id}
    with psycopg.connect(DSN, autocommit=True) as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            cur.execute("SELECT id,status,attempt,error FROM tasks WHERE id=%s", (task_id,))
            out["task"] = cur.fetchone()
            cur.execute("SELECT id,status,attempt_no,worker_id FROM assignments WHERE ticket_id=%s ORDER BY created_at",
                        (task_id,))
            out["assignments"] = cur.fetchall()
            cur.execute("SELECT lease_owner,lease_until,revision,instruction_version,state_json "
                        "FROM ctx_task_states WHERE task_id=%s", (task_id,))
            row = cur.fetchone()
            if row:
                state = _json_value(row.pop("state_json")) or {}
                row["completed_steps"] = [item.get("step_id") for item in state.get("completed_steps") or []]
                row["latest_step"] = (state.get("completed_steps") or [{}])[-1] if state.get("completed_steps") else {}
                row["pending_completion"] = state.get("pending_completion") or {}
                row["finished"] = bool(state.get("finished"))
                row["readonly"] = bool(state.get("readonly"))
                row["constraints"] = list(state.get("constraints") or [])
            out["ctx_task_state"] = row
            cur.execute("SELECT snapshot_ref,snapshot_sha256,revision,lease_owner,lease_until,budget_ref,evidence_json "
                        "FROM ctx_checkpoints WHERE task_id=%s", (task_id,))
            cp = cur.fetchone()
            if cp:
                cp["evidence"] = _json_value(cp.pop("evidence_json"))
            out["checkpoint"] = cp
            cur.execute("SELECT intent_key,status,payload_json,result_json FROM ctx_intents WHERE task_id=%s "
                        "ORDER BY created_at,intent_key", (task_id,))
            intents = []
            for item in cur.fetchall():
                intents.append({
                    "intent_key": item["intent_key"], "status": item["status"],
                    "payload": _json_value(item["payload_json"]),
                    "result": _json_value(item["result_json"]),
                })
            out["intents"] = intents
            cur.execute("SELECT seq,event_id,applied FROM ctx_instructions WHERE task_id=%s ORDER BY seq",
                        (task_id,))
            out["instructions"] = cur.fetchall()
            counts = {}
            for table in ("ctx_task_states", "ctx_instructions", "ctx_info", "ctx_dependencies",
                          "ctx_workset", "ctx_checkpoints", "ctx_events", "ctx_intents", "ctx_candidates"):
                cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE task_id=%s", (task_id,))
                counts[table] = int(cur.fetchone()["n"])
            out["counts"] = counts
    return out


def run_worker(mode: str, root: Path, shared: Path, tag: str, out: Path, **kwargs: Any) -> dict:
    use_dsn = kwargs.pop("use_dsn", True)
    cmd = [
        sys.executable, "-B", str(WORKER), "--mode", mode, "--root", str(root),
        "--shared", str(shared), "--tag", tag, "--out", str(out),
        "--lease-seconds", str(kwargs.pop("lease_seconds", LEASE_SECONDS)),
    ]
    if DSN and use_dsn:
        cmd += ["--dsn", DSN]
    for key, value in kwargs.items():
        if value is True:
            cmd.append("--" + key.replace("_", "-"))
        elif value not in (None, ""):
            cmd += ["--" + key.replace("_", "-"), str(value)]
    started = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    payload: dict[str, Any] = {"returncode": proc.returncode, "elapsed_s": round(time.time() - started, 3)}
    if out.is_file():
        try:
            payload.update(json.loads(out.read_text(encoding="utf-8")))
        except Exception as exc:
            payload["parse_error"] = f"{type(exc).__name__}: {exc}"
    else:
        payload["missing_out"] = True
    payload["stdout_tail"] = (proc.stdout or "")[-600:]
    payload["stderr_tail"] = (proc.stderr or "")[-900:]
    return payload


def _compact_evidence(evidence: dict) -> dict:
    if not evidence:
        return {}
    raw_state = evidence.get("state") or {}
    raw_steps = raw_state.get("completed_steps") or []
    return {
        "task_status": evidence.get("task_status"),
        "task_row": evidence.get("task_row"),
        "assignments": evidence.get("assignments"),
        "state": {
            k: raw_state.get(k)
            for k in ("revision", "instruction_version", "pending_completion",
                      "finished", "readonly", "constraints", "current_step", "budget_ref")
        } | {
            "completed_steps": [s.get("step_id") for s in raw_steps if isinstance(s, dict)],
            "latest_step": raw_steps[-1] if raw_steps else {},
        },
        "checkpoint": {
            k: (evidence.get("checkpoint") or {}).get(k)
            for k in ("revision", "cursor", "lease_owner", "lease_until", "snapshot_sha256",
                      "snapshot_ref", "budget_ref")
        } if evidence.get("checkpoint") else None,
        "lease": evidence.get("lease"),
        "intents": evidence.get("intents"),
        "instructions": evidence.get("instructions"),
        "instruction_cursor": evidence.get("instruction_cursor"),
        "events_count": evidence.get("events_count"),
        "table_counts": evidence.get("table_counts"),
        "worktree": {k: evidence.get("worktree", {}).get(k) for k in ("exists", "files", "app_py", "note_txt")},
        "budget": evidence.get("budget"),
        "snapshots": evidence.get("snapshots"),
        "context_backend": evidence.get("context_backend"),
        "context_store_class": evidence.get("context_store_class"),
        "main_store_backend": evidence.get("main_store_backend"),
    }


def run_scenario(spec: dict) -> dict:
    tag = spec["tag"]
    case = CASES / tag
    if case.exists():
        shutil.rmtree(case)
    case.mkdir(parents=True, exist_ok=True)
    shared = case / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    reset_pg()
    lease_seconds = float(spec.get("lease_seconds", LEASE_SECONDS))
    a_out = case / "a-out.json"
    a_evidence_path = case / "a-evidence.json"
    a = run_worker(
        "a", case / "a", shared, tag, a_out,
        crash_point=spec["crash_point"], crash_step=spec.get("crash_step", "S3"),
        evidence=str(a_evidence_path), lease_seconds=lease_seconds,
    )
    a_evidence = {}
    if a_evidence_path.is_file():
        try:
            a_evidence = json.loads(a_evidence_path.read_text(encoding="utf-8"))
        except Exception:
            a_evidence = {}
    task_id = a.get("task_id") or a_evidence.get("task_id") or ""
    phase_a = pg_state(task_id) if task_id else {}
    wait_seconds = spec.get("wait_seconds", lease_seconds + 0.8)
    if wait_seconds:
        time.sleep(wait_seconds)
    forced: dict[str, Any] = {}
    if spec.get("forced") == "snapshot_missing":
        ref = str((phase_a.get("checkpoint") or {}).get("snapshot_ref") or "")
        if ref.startswith("workspace_snapshot:"):
            snap_id = ref.split(":", 1)[1]
            target = shared / "snapshots" / f"{snap_id}.json"
            forced["deleted_snapshot"] = str(target)
            forced["existed"] = target.is_file()
            if target.is_file():
                target.unlink()
    elif spec.get("forced") == "ledger_missing":
        ledger = shared / "worker-budget.sqlite"
        forced["deleted_ledger"] = str(ledger)
        forced["existed"] = ledger.is_file()
        if ledger.is_file():
            ledger.unlink()
    elif spec.get("forced") == "ledger_corrupt":
        ledger = shared / "worker-budget.sqlite"
        ledger.write_bytes(b"this is not a valid sqlite ledger")
        forced["corrupted_ledger"] = str(ledger)
    elif spec.get("forced") == "missing_state":
        import psycopg
        with psycopg.connect(DSN, autocommit=True) as conn:
            cur = conn.execute("DELETE FROM ctx_task_states WHERE task_id=%s", (task_id,))
            forced["deleted_state_rows"] = cur.rowcount
    b_out = case / "b-out.json"
    b = run_worker(
        "b", case / "b", shared, tag, b_out,
        task_id=task_id,
        old_owner=a.get("assignment_id", "") if spec.get("expect") not in (
            "blocked_lease", "blocked_missing_state") else "",
        turns_profile=spec["b_profile"],
        lease_seconds=lease_seconds,
    )
    phase_b = pg_state(task_id) if task_id else {}
    result = {
        "tag": tag,
        "crash_point": spec["crash_point"],
        "crash_step": spec.get("crash_step", "S3"),
        "b_profile": spec["b_profile"],
        "forced": forced,
        "a_process": {
            "pid": a.get("pid"), "returncode": a.get("returncode"),
            "task_id": a.get("task_id"), "assignment_id": a.get("assignment_id"),
            "attempt": a.get("attempt"), "context_backend": a.get("context_backend"),
            "context_store_class": a.get("context_store_class"),
            "main_store_backend": a.get("main_store_backend"),
            "completed_without_crash": a.get("completed_without_crash", False),
            "dispatch_counts": a.get("dispatch_counts"),
            "commands_run": a.get("commands_run"),
            "local_context_dbs": a.get("local_context_dbs"),
            "stderr_tail": a.get("stderr_tail"),
        },
        "a_crash": a_evidence.get("crash"),
        "a_evidence": _compact_evidence(a_evidence),
        "b_process": {
            "pid": b.get("pid"), "returncode": b.get("returncode"),
            "task_id": b.get("task_id"),
            "error": b.get("error"), "requests": b.get("requests"),
            "commands_run": b.get("commands_run"),
            "claimed_task_id": b.get("claimed_task_id"),
            "assignment_id": b.get("assignment_id"),
            "attempt": b.get("attempt"),
            "task_status": b.get("task_status"),
            "dispatch_counts": b.get("dispatch_counts"),
            "dispatch_calls": b.get("dispatch_calls"),
            "context_backend": b.get("context_backend"),
            "context_store_class": b.get("context_store_class"),
            "main_store_backend": b.get("main_store_backend"),
            "local_context_dbs": b.get("local_context_dbs"),
            "report": b.get("report"),
            "worktree": {k: (b.get("worktree") or {}).get(k) for k in ("exists", "files", "app_py", "note_txt")},
            "working_states": b.get("working_states"),
            "requirement_in_requests": b.get("requirement_in_requests"),
            "old_holder_attempt": b.get("old_holder_attempt"),
            "stderr_tail": b.get("stderr_tail"),
        },
        "b_evidence": _compact_evidence(b.get("evidence") or {}),
        "phase_a_pg": phase_a,
        "phase_b_pg": phase_b,
    }
    result["conditions"] = evaluate_scenario(spec, result)
    result["passed"] = all(result["conditions"].values())
    write_json(case / "scenario.json", result)
    return result


def _intent_matches(intents: list[dict], needle: str, status: str | None = None) -> list[dict]:
    out = []
    for item in intents or []:
        if needle in str(item.get("intent_key") or ""):
            if status is None or item.get("status") == status:
                out.append(item)
    return out


def evaluate_scenario(spec: dict, result: dict) -> dict:
    a = result["a_process"]
    b = result["b_process"]
    pa = result["phase_a_pg"]
    pb = result["phase_b_pg"]
    aev = result["a_evidence"]
    bev = result["b_evidence"]
    state_b = bev.get("state") or {}
    checkpoint_b = bev.get("checkpoint") or {}
    state_a = aev.get("state") or {}
    conditions: dict[str, bool] = {}
    conditions["a_real_process_crashed"] = (
        bool(a.get("pid")) and a.get("returncode") not in (0, None)
        and bool(result.get("a_crash"))
        and not a.get("completed_without_crash")
    )
    conditions["a_crash_evidence_persisted"] = bool(
        aev.get("lease") and aev.get("table_counts") and (aev.get("budget") or {}).get("task")
    )
    conditions["postgres_main_store"] = (
        a.get("context_backend") == "postgresql"
        and a.get("main_store_backend") == "postgresql"
        and a.get("context_store_class") == "PostgresStore"
        and b.get("context_backend") == "postgresql"
        and b.get("main_store_backend") == "postgresql"
        and b.get("context_store_class") == "PostgresStore"
        and not a.get("local_context_dbs") and not b.get("local_context_dbs")
    )
    a_assign = a.get("assignment_id")
    b_assign = b.get("assignment_id")
    forced_kind = spec.get("forced", "")
    if forced_kind == "missing_state":
        conditions["pg_business_rows_changed"] = bool(
            pa.get("task") and pb.get("task")
            and pa["task"]["attempt"] == 1 and pb["task"]["attempt"] == 2
            and a_assign and b_assign and a_assign != b_assign
            and any(x["id"] == a_assign and x["status"] == "interrupted" for x in pb.get("assignments") or [])
            and any(x["id"] == b_assign for x in pb.get("assignments") or [])
            and pb.get("ctx_task_state") is None
        )
    elif forced_kind == "lease_held":
        conditions["pg_business_rows_changed"] = bool(
            pa.get("task") and pb.get("task")
            and pa["task"]["attempt"] == 1 and pb["task"]["attempt"] == 2
            and a_assign and b_assign and a_assign != b_assign
            and any(x["id"] == a_assign and x["status"] == "interrupted" for x in pb.get("assignments") or [])
            and any(x["id"] == b_assign for x in pb.get("assignments") or [])
            and (pa.get("ctx_task_state") or {}).get("revision") == (pb.get("ctx_task_state") or {}).get("revision")
            and (pa.get("ctx_task_state") or {}).get("lease_owner") == (pb.get("ctx_task_state") or {}).get("lease_owner")
        )
    else:
        conditions["pg_business_rows_changed"] = bool(
            pa.get("task") and pb.get("task")
            and pa["task"]["attempt"] == 1 and pb["task"]["attempt"] == 2
            and a_assign and b_assign and a_assign != b_assign
            and any(x["id"] == a_assign and x["status"] == "interrupted" for x in pb.get("assignments") or [])
            and any(x["id"] == b_assign for x in pb.get("assignments") or [])
            and (pa.get("ctx_task_state") or {}).get("revision", 0) < (pb.get("ctx_task_state") or {}).get("revision", 0)
            and (pa.get("ctx_task_state") or {}).get("lease_owner") != (pb.get("ctx_task_state") or {}).get("lease_owner")
        )
    a_budget = ((aev.get("budget") or {}).get("task") or {}).get("tokens") or 0
    b_budget = ((bev.get("budget") or {}).get("task") or {}).get("tokens") or 0
    if forced_kind in ("ledger_missing", "ledger_corrupt"):
        conditions["budget_continuous_not_reset"] = bool(
            a_budget > 0 and int(b.get("requests") or 0) == 0
            and "budget_unavailable" in str(b.get("error") or "")
        )
    else:
        grows = spec.get("expect") in ("complete", "complete_from_s1")
        conditions["budget_continuous_not_reset"] = bool(
            a_budget > 0
            and (b_budget > a_budget if grows else b_budget == a_budget)
            and (bev.get("budget") or {}).get("exists")
            and len([r for r in (bev.get("budget") or {}).get("rows") or [] if r.get("task") == a.get("task_id")]) == 1
        )
    old = b.get("old_holder_attempt") or {}
    if spec.get("expect") in ("blocked_lease", "blocked_missing_state"):
        conditions["old_holder_attempt_skipped"] = old == {}
    else:
        conditions["old_holder_rejected"] = bool(
            (old.get("update_state") or {}).get("error") == "LEASE_LOST"
            and (old.get("mutate") or {}).get("error") == "LEASE_LOST"
            and (old.get("save_checkpoint") or {}).get("ok") is False
            and (old.get("save_checkpoint") or {}).get("error") == "LEASE_CONFLICT"
        )
    tag = spec["tag"]
    mode = spec.get("expect", "complete")
    if mode == "complete":
        expected_value = "VALUE = 33" if tag == "instruction_unconfirmed" else "VALUE = 4"
        conditions["b_completed_remaining_steps"] = bool(
            b.get("task_status") == "ready_for_review"
            and (b.get("report") or {}).get("final_gate", {}).get("ok")
            and (b.get("report") or {}).get("verification", {}).get("status") == "passed"
            and state_b.get("completed_steps") == ["S1", "S2", "S3"]
            and state_b.get("finished") is True
            and expected_value in str((b.get("worktree") or {}).get("app_py") or "")
        )
        conditions["no_pending_intents_after_b"] = not any(
            item.get("status") != "confirmed" for item in bev.get("intents") or [])
        if tag in ("before_side_effect", "after_side_effect"):
            pending_a = _intent_matches(pa.get("intents") or [], "|S3|write_file|", "pending")
            conditions["intent_persisted_before_crash"] = len(pending_a) == 1
            s3_intents = _intent_matches(bev.get("intents") or [], "|S3|write_file|")
            conditions["dedupe_single_intent_key"] = (
                len(s3_intents) == 1 and s3_intents[0].get("status") == "confirmed"
                and (s3_intents[0].get("result") or {}).get("applied") is True
            )
            conditions["b_executed_side_effect_once"] = int((b.get("dispatch_counts") or {}).get("write_file", 0)) == 1
        if tag == "after_step_complete":
            conditions["pending_completion_was_uncommitted"] = bool(
                (state_a.get("pending_completion") or {}).get("step_id") == "S3"
                and state_a.get("completed_steps") == ["S1", "S2"]
            )
            s3_intents = _intent_matches(bev.get("intents") or [], "|S3|write_file|")
            conditions["side_effect_reapplied_after_restore"] = (
                len(s3_intents) == 1 and s3_intents[0].get("status") == "confirmed"
                and int((b.get("dispatch_counts") or {}).get("write_file", 0)) == 1
            )
            conditions["b_has_blocked_then_committed_verification"] = bool(
                any(t.get("reason_code") == "CHECK_MISSING" and not t.get("ok")
                    for t in (b.get("report") or {}).get("step_transitions") or [])
            )
        if tag == "during_checkpoint":
            conditions["state_committed_before_checkpoint_crash"] = bool(
                state_a.get("finished") is True and state_a.get("completed_steps") == ["S1", "S2", "S3"]
                and (pa.get("checkpoint") or {}).get("snapshot_sha256") != (state_a.get("latest_step") or {}).get("snapshot_sha256")
            )
            conditions["b_restored_committed_snapshot_without_redo"] = bool(
                int((b.get("dispatch_counts") or {}).get("write_file", 0)) == 0
                and int((b.get("dispatch_counts") or {}).get("run_check", 0)) == 0
                and str((state_b.get("latest_step") or {}).get("snapshot_ref", "")).startswith("workspace_snapshot:")
                and checkpoint_b.get("snapshot_sha256") == (state_b.get("latest_step") or {}).get("snapshot_sha256")
                and int(b.get("requests") or 0) == 1
            )
        if tag == "instruction_unconfirmed":
            event_id = f"{a.get('task_id')}:inbox:t11-instr-{tag}"
            rows_a = [r for r in pa.get("instructions") or [] if r.get("event_id") == event_id]
            rows_b = [r for r in pb.get("instructions") or [] if r.get("event_id") == event_id]
            conditions["instruction_persisted_unapplied_at_crash"] = bool(
                len(rows_a) == 1 and int(rows_a[0].get("applied") or 0) == 0)
            conditions["instruction_applied_once_on_resume"] = bool(
                len(rows_b) == 1 and int(rows_b[0].get("applied") or 0) == 1
                and int(pb["ctx_task_state"]["instruction_version"]) == int(pa["ctx_task_state"]["instruction_version"]) + 1
                and any("VALUE = 33" in str(item) for item in state_b.get("constraints") or [])
                and any("VALUE = 33" in json.dumps(ws, ensure_ascii=False)
                        for ws in b.get("working_states") or [])
            )
            conditions["new_requirement_honored"] = bool(
                "VALUE = 33" in str((b.get("worktree") or {}).get("app_py") or "")
                and "DONE" in str((b.get("worktree") or {}).get("note_txt") or "")
                and b.get("requirement_in_requests")
            )
    elif mode == "complete_from_s1":
        conditions["no_reinitialization"] = bool(
            state_a.get("completed_steps") == []
            and aev.get("checkpoint") is None
            and len(pa.get("instructions") or []) == 1
            and len(pb.get("instructions") or []) == 1
            and b.get("task_id") == a.get("task_id")
            and b.get("claimed_task_id") == a.get("task_id")
        )
        conditions["b_completed_all_steps"] = bool(
            b.get("task_status") == "ready_for_review"
            and (b.get("report") or {}).get("final_gate", {}).get("ok")
            and (b.get("report") or {}).get("verification", {}).get("status") == "passed"
            and state_b.get("completed_steps") == ["S1", "S2", "S3"]
            and "VALUE = 4" in str((b.get("worktree") or {}).get("app_py") or "")
            and int((b.get("dispatch_counts") or {}).get("write_file", 0)) == 3
        )
        conditions["pending_intent_verified_then_retried"] = bool(
            len(_intent_matches(pa.get("intents") or [], "|S1|write_file|", "pending")) == 1
            and len(_intent_matches(bev.get("intents") or [], "|S1|write_file|")) == 1
            and _intent_matches(bev.get("intents") or [], "|S1|write_file|")[0].get("status") == "confirmed"
        )
    elif mode == "blocked_unverified":
        conditions["b_blocked_intent_unverified"] = bool(
            "context_resume_blocked[INTENT_UNVERIFIED]" in str(b.get("error") or "")
            and int(b.get("requests") or 0) == 0
            and int(b.get("commands_run") or 0) == 0
            and not (b.get("dispatch_counts") or {})
            and b.get("task_status") == "failed"
        )
        conditions["non_idempotent_effect_not_repeated"] = bool(
            len(_intent_matches(pa.get("intents") or [], "|S3|run_command|", "pending")) == 1
            and len(_intent_matches(pb.get("intents") or [], "|S3|run_command|", "pending")) == 1
            and state_b.get("completed_steps") == ["S1", "S2"]
        )
    elif mode == "blocked_lease":
        conditions["b_blocked_lease_held"] = bool(
            "context_resume_blocked[lease_held]" in str(b.get("error") or "")
            and int(b.get("requests") or 0) == 0
            and not (b.get("dispatch_counts") or {})
            and pb["ctx_task_state"]["revision"] == pa["ctx_task_state"]["revision"]
            and pb["ctx_task_state"]["lease_owner"] == pa["ctx_task_state"]["lease_owner"]
        )
    elif mode == "blocked_snapshot":
        conditions["b_blocked_snapshot_mismatch"] = bool(
            "context_resume_blocked[snapshot_mismatch]" in str(b.get("error") or "")
            and int(b.get("requests") or 0) == 0
            and not (b.get("dispatch_counts") or {})
            and state_b.get("completed_steps") == ["S1", "S2"]
        )
    elif mode == "blocked_budget":
        conditions["b_blocked_budget_unavailable"] = bool(
            "context_resume_blocked[budget_unavailable]" in str(b.get("error") or "")
            and int(b.get("requests") or 0) == 0
            and not (b.get("dispatch_counts") or {})
            and state_b.get("completed_steps") == ["S1", "S2"]
        )
    elif mode == "blocked_missing_state":
        conditions["b_blocked_missing_state"] = bool(
            "context_resume_blocked[missing_state]" in str(b.get("error") or "")
            and int(b.get("requests") or 0) == 0
            and pb.get("ctx_task_state") is None
        )
    return conditions


# ------------------------------------------------------- T11 branch matrix
def resume_branch_matrix() -> dict:
    case = CASES / "branches"
    if case.exists():
        shutil.rmtree(case)
    case.mkdir(parents=True, exist_ok=True)
    db_path = case / "ctx.sqlite"
    store, manager = completed_manager(
        "BR1", db_path, required_checks=["python_compile"],
        snapshot="a" * 64, scope_hashes={"app.py": "f" * 64},
    )
    observed: dict[str, Any] = {}
    try:
        fresh = JITContextManager(store, ContextSettings(), task_id="NO-SUCH-TASK", owner="owner-x")
        observed["no_checkpoint"] = fresh.resume().get("status")
        other = JITContextManager(store, ContextSettings(), task_id="BR1", owner="owner-b")
        observed["lease_held"] = other.resume().get("status")
        same = JITContextManager(store, ContextSettings(), task_id="BR1", owner="owner-a")
        observed["unauthorized"] = same.resume(authorize=lambda task_id, checkpoint: False).get("status")
        observed["snapshot_mismatch"] = same.resume(expected_snapshot_sha256="0" * 64).get("status")
        observed["resumed"] = same.resume().get("status")
        store.record_intent("BR1", "matrix-pending-intent", {"tool": "write_file", "step_id": "S1"})
        observed["needs_verification"] = same.resume().get("status")
        store.confirm_intent("BR1", "matrix-pending-intent", {"applied": True})
        checkpoint = store.get_checkpoint("BR1")
        checkpoint.lease_owner = "owner-a"
        checkpoint.lease_until = "2000-01-01T00:00:00.000+00:00"
        store.save_checkpoint(checkpoint)
        observed["resumed_after_expired_lease"] = other.resume().get("status")
        store2, _ = completed_manager(
            "BR2", db_path, required_checks=["python_compile"],
            snapshot="b" * 64, scope_hashes={"app.py": "e" * 64},
        )
        try:
            with store2.tx() as db:
                db.execute("DELETE FROM ctx_task_states WHERE task_id=?", ("BR2",))
            missing = JITContextManager(store2, ContextSettings(), task_id="BR2", owner="owner-a")
            observed["missing_state"] = missing.resume().get("status")
        finally:
            store2.close()
    finally:
        store.close()
    expected = {
        "no_checkpoint": "no_checkpoint",
        "lease_held": "lease_held",
        "unauthorized": "unauthorized",
        "snapshot_mismatch": "snapshot_mismatch",
        "resumed": "resumed",
        "needs_verification": "needs_verification",
        "resumed_after_expired_lease": "resumed",
        "missing_state": "missing_state",
    }
    return {
        "observed": observed,
        "expected": expected,
        "all_match": all(observed.get(key) == value for key, value in expected.items()),
    }


# ------------------------------------------------------------------ T11
SCENARIOS = [
    {"tag": "before_side_effect", "crash_point": "before_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "complete"},
    {"tag": "after_side_effect", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "complete"},
    {"tag": "after_step_complete", "crash_point": "after_step_complete", "crash_step": "S3",
     "b_profile": "redo_pending", "expect": "complete"},
    {"tag": "during_checkpoint", "crash_point": "during_checkpoint", "crash_step": "S3",
     "b_profile": "resume_final", "expect": "complete"},
    {"tag": "instruction_unconfirmed", "crash_point": "instruction_unconfirmed", "crash_step": "S3",
     "b_profile": "instruction", "expect": "complete"},
    {"tag": "after_run_command", "crash_point": "after_run_command", "crash_step": "S3",
     "b_profile": "blocked", "expect": "blocked_unverified"},
    {"tag": "before_side_effect_s1", "crash_point": "before_side_effect", "crash_step": "S1",
     "b_profile": "complete_from_s1", "expect": "complete_from_s1"},
    {"tag": "forced_lease_held", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "blocked_lease", "forced": "lease_held",
     "wait_seconds": 0, "lease_seconds": 15.0},
    {"tag": "forced_snapshot_missing", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "blocked_snapshot", "forced": "snapshot_missing"},
    {"tag": "forced_ledger_missing", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "blocked_budget", "forced": "ledger_missing"},
    {"tag": "forced_ledger_corrupt", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "blocked_budget", "forced": "ledger_corrupt"},
    {"tag": "forced_missing_state", "crash_point": "after_side_effect", "crash_step": "S3",
     "b_profile": "complete_s3", "expect": "blocked_missing_state", "forced": "missing_state"},
]


def run_t11() -> dict:
    if not DSN:
        result = {"ran": False, "reason": "ACCEPTANCE_PG_DSN not configured", "passed": False}
        write_json(RAW / "t11-takeover.json", result)
        return result
    started = time.time()
    scenarios = {}
    for spec in SCENARIOS:
        scenarios[spec["tag"]] = run_scenario(spec)
    branches = resume_branch_matrix()
    result = {
        "ran": True,
        "lease_seconds": LEASE_SECONDS,
        "wait_seconds": WAIT_SECONDS,
        "scenarios": scenarios,
        "resume_branches": branches,
        "conditions": {
            "all_scenarios_passed": all(item["passed"] for item in scenarios.values()),
            "resume_branches_complete": bool(branches["all_match"]),
        },
        "elapsed_s": round(time.time() - started, 2),
    }
    result["passed"] = all(result["conditions"].values())
    write_json(RAW / "t11-takeover.json", result)
    return result


# ------------------------------------------------------------------ T12
def _main_store_counts(state_dir: Path, dsn: str) -> dict:
    store = create_store(state_dir, dsn or None)
    try:
        with store.tx(write=False) as db:
            tables = ["tasks", "assignments", "ctx_task_states", "ctx_instructions", "ctx_info",
                      "ctx_dependencies", "ctx_workset", "ctx_checkpoints", "ctx_events",
                      "ctx_intents", "ctx_candidates"]
            counts = {}
            for table in tables:
                try:
                    row = db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                    counts[table] = int(row["n"])
                except Exception:
                    counts[table] = -1
        return counts
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def run_t12(t11: dict | None = None) -> dict:
    if not DSN:
        result = {"ran": False, "reason": "ACCEPTANCE_PG_DSN not configured", "passed": False}
        write_json(RAW / "t12-storage.json", result)
        return result
    result: dict[str, Any] = {"ran": True, "runs": {}}
    # Full task on PostgreSQL.
    reset_pg()
    case = CASES / "t12-pg"
    if case.exists():
        shutil.rmtree(case)
    shared = case / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    pg_run = run_worker("full", case / "worker", shared, "t12-pg", case / "out.json",
                        lease_seconds=1.5)
    pg_task = pg_run.get("task_id", "")
    result["runs"]["postgresql"] = {
        "worker": {k: pg_run.get(k) for k in (
            "task_id", "claimed_task_id", "worker_id", "task_status", "context_backend",
            "context_store_class", "main_store_backend", "local_context_dbs", "requests",
            "final_gate", "verification_status", "steps", "dispatch_counts", "counts_before_execute",
            "phase_counts", "working_states", "error")},
        "evidence": _compact_evidence(pg_run.get("evidence") or {}),
        "pg_after": pg_state(pg_task) if pg_task else {},
    }
    # Full task on local SQLite.
    case_sqlite = CASES / "t12-sqlite"
    if case_sqlite.exists():
        shutil.rmtree(case_sqlite)
    shared_sqlite = case_sqlite / "shared"
    shared_sqlite.mkdir(parents=True, exist_ok=True)
    sqlite_run = run_worker("full", case_sqlite / "worker", shared_sqlite, "t12-sqlite",
                            case_sqlite / "out.json", lease_seconds=1.0, use_dsn=False)
    sqlite_task = sqlite_run.get("task_id", "")
    result["runs"]["sqlite"] = {
        "worker": {k: sqlite_run.get(k) for k in (
            "task_id", "claimed_task_id", "worker_id", "task_status", "context_backend",
            "context_store_class", "main_store_backend", "local_context_dbs", "requests",
            "final_gate", "verification_status", "steps", "dispatch_counts", "counts_before_execute",
            "phase_counts", "working_states", "error")},
        "evidence": _compact_evidence(sqlite_run.get("evidence") or {}),
        "main_store_counts": _main_store_counts(case_sqlite / "worker" / "state", ""),
    }
    # Legacy jit-context.sqlite import regression (SQLite main store).
    case_legacy = CASES / "t12-legacy"
    if case_legacy.exists():
        shutil.rmtree(case_legacy)
    legacy_root = case_legacy / "worker"
    (legacy_root / "state" / "workspaces").mkdir(parents=True, exist_ok=True)
    legacy_path = legacy_root / "state" / "workspaces" / "jit-context.sqlite"
    legacy_store = ContextStore.sqlite(legacy_path)
    try:
        legacy_mgr = JITContextManager(legacy_store, ContextSettings(), task_id="LEGACY-1", owner="legacy-owner")
        legacy_mgr.start_task(
            task_id="LEGACY-1", goal="legacy imported goal", constraints=["keep API"],
            acceptance=["done"], user_prompt="legacy task", instruction_event_id="LEGACY-1:start",
            first_step={"id": "S1", "objective": "legacy step", "requires": [], "checks": ["python_compile"]},
            required_checks=["python_compile"],
        )
        legacy_mgr.sync_instructions()
        state = legacy_mgr.state
        legacy_mgr.step_complete(step_id="S1", revision=state.revision,
                                 artifact_refs=["app.py"], pending_checks=["python_compile"])
        legacy_mgr.finalize_step(
            verification=make_evidence(
                task_id="LEGACY-1", step_id="S1", required_checks=["python_compile"],
                snapshot="c" * 64, instruction_version=state.instruction_version,
                scope_hashes={"app.py": "d" * 64},
            ),
            snapshot_sha256="c" * 64,
        )
        legacy_counts = {
            "state": bool(legacy_store.get_state("LEGACY-1")),
            "instructions": len(legacy_store.instructions("LEGACY-1")),
            "checkpoint": legacy_store.get_checkpoint("LEGACY-1") is not None,
        }
    finally:
        legacy_store.close()
    shared_legacy = case_legacy / "shared"
    shared_legacy.mkdir(parents=True, exist_ok=True)
    legacy_run = run_worker("full", legacy_root, shared_legacy, "t12-legacy",
                            case_legacy / "out.json", lease_seconds=1.0,
                            legacy_task="LEGACY-1", use_dsn=False)
    main_store = create_store(legacy_root / "state", None)
    main_ctx = ContextStore(main_store)
    try:
        imported_state = main_ctx.get_state("LEGACY-1")
        imported_instructions = len(main_ctx.instructions("LEGACY-1"))
        second_import = main_ctx.import_legacy_sqlite(legacy_path)
        after_second_state = main_ctx.get_state("LEGACY-1") is not None
        after_second_instructions = len(main_ctx.instructions("LEGACY-1"))
    finally:
        main_ctx.close()
        close = getattr(main_store, "close", None)
        if callable(close):
            close()
    result["runs"]["legacy_import"] = {
        "legacy_file": str(legacy_path),
        "legacy_counts": legacy_counts,
        "worker": {k: legacy_run.get(k) for k in (
            "task_id", "task_status", "context_backend", "local_context_dbs",
            "legacy_state_imported", "final_gate", "verification_status", "error")},
        "imported_state": imported_state is not None,
        "imported_instructions": imported_instructions,
        "second_import": second_import,
        "after_second_import": {"state": after_second_state, "instructions": after_second_instructions},
        "legacy_file_still_present": legacy_path.is_file(),
    }
    # Repeated start on the same local state dir after the SQLite task finished.
    time.sleep(1.2)
    sqlite_root = case_sqlite / "worker"
    main_store2 = create_store(sqlite_root / "state", None)
    main_ctx2 = ContextStore(main_store2)
    try:
        before_state = main_ctx2.get_state(sqlite_task)
        before_instructions = len(main_ctx2.instructions(sqlite_task))
        restart_mgr = JITContextManager(main_ctx2, ContextSettings(), task_id=sqlite_task,
                                        owner="restart-owner", lease_seconds=1.0)
        resume_result = restart_mgr.resume()
        after_state = main_ctx2.get_state(sqlite_task)
        after_instructions = len(main_ctx2.instructions(sqlite_task))
    finally:
        main_ctx2.close()
        close = getattr(main_store2, "close", None)
        if callable(close):
            close()
    app2 = Application(sqlite_root / "state", _restart_config(sqlite_root / "repo"))
    try:
        app2.engine.recover()
        recovered_status = app2.store.task(sqlite_task)["task"]["status"]
        recovered_steps = [s.get("step_id") for s in (app2.context_store.get_state(sqlite_task).completed_steps or [])]
    finally:
        app2.close()
    result["runs"]["repeated_start"] = {
        "resume_status": resume_result.get("status"),
        "state_preserved": bool(
            before_state is not None and after_state is not None
            and before_state.to_dict() == after_state.to_dict()
            and before_instructions == after_instructions
        ),
        "task_status_after_recover": recovered_status,
        "completed_steps_after_recover": recovered_steps,
    }
    cross = {}
    if t11 and t11.get("scenarios"):
        for tag in ("after_side_effect", "during_checkpoint", "before_side_effect_s1"):
            item = t11["scenarios"].get(tag) or {}
            cross[tag] = {
                "passed": item.get("passed"),
                "a_pid": (item.get("a_process") or {}).get("pid"),
                "b_pid": (item.get("b_process") or {}).get("pid"),
                "b_claimed_task_id": (item.get("b_process") or {}).get("claimed_task_id"),
                "a_assignment": (item.get("a_process") or {}).get("assignment_id"),
                "b_assignment": (item.get("b_process") or {}).get("assignment_id"),
                "a_state_dir": str(CASES / tag / "a" / "state"),
                "b_state_dir": str(CASES / tag / "b" / "state"),
                "checkpoint_a": (item.get("phase_a_pg") or {}).get("checkpoint"),
                "checkpoint_b": (item.get("phase_b_pg") or {}).get("checkpoint"),
                "context_backend": (item.get("b_process") or {}).get("context_backend"),
            }
    result["runs"]["cross_worker_postgres"] = cross
    pg_w = result["runs"]["postgresql"]["worker"]
    sq_w = result["runs"]["sqlite"]["worker"]
    leg = result["runs"]["legacy_import"]
    rep = result["runs"]["repeated_start"]
    conditions = {
        "pg_full_task_complete": bool(
            pg_w.get("task_status") == "ready_for_review"
            and pg_w.get("context_backend") == "postgresql"
            and pg_w.get("context_store_class") == "PostgresStore"
            and pg_w.get("main_store_backend") == "postgresql"
            and not pg_w.get("local_context_dbs")
            and (pg_w.get("final_gate") or {}).get("ok")
            and pg_w.get("verification_status") == "passed"
            and int(pg_w.get("steps") or 0) == 10
            and bool(pg_w.get("phase_counts"))
        ),
        "sqlite_full_task_complete": bool(
            sq_w.get("task_status") == "ready_for_review"
            and sq_w.get("context_backend") == "sqlite"
            and sq_w.get("context_store_class") == "Store"
            and sq_w.get("main_store_backend") == "sqlite"
            and not sq_w.get("local_context_dbs")
            and (sq_w.get("final_gate") or {}).get("ok")
            and sq_w.get("verification_status") == "passed"
            and int(sq_w.get("steps") or 0) == 10
            and bool(sq_w.get("phase_counts"))
        ),
        "pg_business_rows_present": bool(
            (result["runs"]["postgresql"]["pg_after"].get("ctx_task_state") or {}).get("completed_steps") == ["S1", "S2", "S3"]
            and (result["runs"]["postgresql"]["pg_after"].get("task") or {}).get("status") == "ready_for_review"
            and all((result["runs"]["postgresql"]["pg_after"].get("counts") or {}).get(t, 0) > 0
                    for t in ("ctx_task_states", "ctx_instructions", "ctx_checkpoints", "ctx_events", "ctx_intents"))
        ),
        "legacy_import_works_and_is_idempotent": bool(
            leg["legacy_counts"]["state"] and leg["legacy_counts"]["instructions"] >= 1
            and leg["worker"].get("legacy_state_imported")
            and leg["imported_state"]
            and leg["imported_instructions"] == leg["legacy_counts"]["instructions"]
            and leg["second_import"].get("states") == 0
            and leg["second_import"].get("instructions") == 0
            and leg["after_second_import"]["instructions"] == leg["imported_instructions"]
            and leg["legacy_file_still_present"]
        ),
        "repeated_start_preserves_task": bool(
            rep.get("resume_status") == "resumed"
            and rep.get("state_preserved")
            and rep.get("task_status_after_recover") == "ready_for_review"
            and rep.get("completed_steps_after_recover") == ["S1", "S2", "S3"]
        ),
        "cross_worker_postgres_resume": bool(
            cross and all(item.get("passed") and item.get("a_assignment") != item.get("b_assignment")
                          and item.get("a_state_dir") != item.get("b_state_dir")
                          and item.get("context_backend") == "postgresql"
                          for item in cross.values())
        ),
    }
    result["conditions"] = conditions
    result["passed"] = all(conditions.values())
    write_json(RAW / "t12-storage.json", result)
    return result


def _restart_config(repo: Path):
    from common import config_for
    return config_for(repo, enabled=True, max_steps=30, timeout=120)


def main() -> int:
    targets = [item.upper() for item in sys.argv[1:]] or ["T11", "T12"]
    t11 = None
    if "T11" in targets or "T12" in targets:
        t11 = run_t11()
        print(f"T11 passed={t11.get('passed')} ran={t11.get('ran')}")
        for tag, item in (t11.get("scenarios") or {}).items():
            failed = [k for k, v in item["conditions"].items() if not v]
            print(f"  {tag}: passed={item['passed']} failed={failed}")
        print(f"  resume_branches: {t11.get('resume_branches', {}).get('observed')}")
    if "T12" in targets:
        t12 = run_t12(t11)
        print(f"T12 passed={t12.get('passed')} ran={t12.get('ran')}")
        for key, value in (t12.get("conditions") or {}).items():
            print(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
