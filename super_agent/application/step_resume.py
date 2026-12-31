"""Durable, single-use transfer of a verified step to the ordinary worker queue."""
import hashlib
import json
from pathlib import Path
import re
from uuid import uuid4

from ..infrastructure import execution_lease
from . import execution_book as book

# Flow confirmations use positive stages, paused flows use -1.
RECHECK_STAGE = -2


def verified_step(review, plan, identity):
    step = book.step_by_id(plan, review.get("step_id"))
    if (not step or review.get("approved") is not False or review.get("status") != "step_passed"
            or review.get("plan") != plan or review.get("snapshot_sha256") != identity
            or not identity or review.get("stage") == "startup"):
        return False
    checks = review.get("checks", [])
    if "verifier" in review and not book.verifier_records_valid(
            review["verifier"], checks + review["worker_checks"], plan["version"], identity):
        return False
    cases = {c["id"]: c for c in plan["cases"]}
    return (sorted(r.get("case_id", "") for r in checks) == sorted(step["case_ids"])
            and all(r.get("executor") == "independent_verifier" and r.get("profile") == cases[r["case_id"]]["profile"]
                    and not r.get("cleanup_failed") and not r.get("counterexample") for r in checks)
            and all(r.get("status") == "passed" and r.get("snapshot_sha256") == identity
                    for r in review["worker_checks"])
            and book.verify_case_set(plan, step, identity, {"case_results": checks})["passed"] == step["case_ids"])


def prepare(report, review, files):
    """Seal only the original completion request, never instructions from a test."""
    transition = report["context_step_transitions"][-1]
    request = transition.get("request") or {}
    evidence = transition["evidence"]
    state = (report.get("context") or {}).get("state") or {}
    refs = request.get("artifact_refs", [])
    scope = evidence.get("scope_hashes", {})
    step = review["step_id"]
    required = evidence.get("required_checks", [])
    passed = {r.get("check_id") or r.get("profile") for r in review["worker_checks"] if r["status"] == "passed"}
    if (not state or request.get("step_id") != step or state.get("current_step", {}).get("id") != step
            or evidence.get("source") != "trusted_check_runner" or evidence.get("reason_code")
            or request.get("instruction_version") != state.get("instruction_version")
            or evidence.get("instruction_version") != state["instruction_version"]
            or not isinstance(scope, dict) or not isinstance(refs, list)
            or any(not isinstance(ref, str) or (ref not in scope and
                   sum(path.endswith("/" + ref) for path in files) != 1) for ref in refs)
            or not set(request.get("pending_checks") or []) <= set(required) <= passed
            or any(r.get("profile") in ("implementation", "project_test_records") and r.get("status") != "passed"
                   for r in evidence.get("checks", []))
            or any(p not in files or hashlib.sha256(files[p]).hexdigest() != digest for p, digest in scope.items())):
        return
    # A later step can require cases already executed by an earlier step.
    # Retain their scripts to rerun on the new files, never transfer their verdicts.
    scripts = {}
    for earlier in report["context_step_transitions"][:-1]:
        proof = earlier.get("evidence") or {}
        if (proof.get("source") != "trusted_check_runner" or proof.get("task_id") != report["task_id"]
                or proof.get("step_id") not in state["completed_refs"] or not (earlier.get("finalized") or {}).get("ok")):
            continue
        for row in proof.get("case_results") or []:
            if (row.get("executor") == "independent_verifier" and row.get("status") == "passed"
                    and row.get("test_code") and row.get("snapshot_sha256") == proof.get("snapshot_sha256")):
                scripts["case:" + row["case_id"]] = row["test_code"]
    review["resume"] = dict(revision=state["revision"], instruction_version=state["instruction_version"],
                            completed=state["completed_refs"], artifact_refs=refs, scope_hashes=scope,
                            required_checks=required, scripts=scripts,
                            snapshot_id=report["snapshot_id"], attempt=report["attempt"])


def matches(state, resume, plan, step_id, event_id):
    step_ids = [s["id"] for s in plan["steps"]]
    before = step_ids[:step_ids.index(step_id)]
    flow = state.get("workflow") or {}
    return (state.get("revision") == resume["revision"]
            and state.get("instruction_version") == resume["instruction_version"]
            and flow.get("plan") == plan and flow.get("approval_event") == event_id
            and flow.get("phase") == "executing" and not state.get("finished") and not state.get("suspended")
            and not state.get("pending_completion") and state.get("current_step", {}).get("id") == step_id
            and [m["id"] for m in state["milestones"]] == step_ids
            and [s["step_id"] for s in state["completed_steps"]] == before
            and state["completed_refs"] == resume["completed"] == before)


def enqueue(db, config, task, result, plan, review, stamp):
    """Called under thread + ticket locks, in the transaction persisting the recheck."""
    resume = review.get("resume")
    if not resume or not config.context_management_enabled:
        return "原执行缺少可核验的步骤检查点，已保留快照。"
    ticket = task["id"]
    owner = result["snapshot_request_id"].split(":", 1)[1]
    row = db.execute("SELECT state_json,lease_owner FROM ctx_task_states WHERE task_id=?", (ticket,)).fetchone()
    cp = db.execute("SELECT revision,epoch,assignment,snapshot_sha256 FROM ctx_checkpoints WHERE task_id=?",
                    (ticket,)).fetchone()
    state = json.loads(row["state_json"]) if row else {}
    if (not cp or not row or row["lease_owner"] not in ("", owner) or cp["assignment"] != owner
            or state.get("assignment") != owner or cp["epoch"] != state["epoch"]
            or not set(state.get("required_checks") or []) <= set(resume["required_checks"])
            or cp["revision"] != resume["revision"] or cp["snapshot_sha256"] != review["snapshot_sha256"]
            or not matches(state, resume, plan, review["step_id"], task["event_id"])
            or task["actor"] not in config.allowed_actors
            or db.execute("SELECT 1 FROM task_pauses WHERE ticket_id=?", (ticket,)).fetchone()
            or db.execute("SELECT 1 FROM assignments WHERE ticket_id=? AND status='running'", (ticket,)).fetchone()
            or db.execute("SELECT 1 FROM ctx_instructions WHERE task_id=? AND applied=0", (ticket,)).fetchone()
            or db.execute("SELECT 1 FROM task_directives WHERE task_id=? AND applied_at IS NULL", (ticket,)).fetchone()
            or db.execute("SELECT 1 FROM ctx_intents WHERE task_id=? AND status<>'confirmed'", (ticket,)).fetchone()):
        return "检查点或授权已变化，无法安全续跑，已保留原任务。"
    # A local executor can still have the old lease stamped on its checkpoint.
    # Only relinquish the exact finished assignment authenticated by _ticket.
    execution_lease.release_context(db, ticket, owner)
    cursor = db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM thread_events WHERE thread_id=?",
                        (task["thread_id"],)).fetchone()["seq"]
    db.execute("INSERT INTO task_pauses(ticket_id,outcome,cursor_seq,stage) VALUES(?,'queued',?,?)",
               (ticket, cursor, RECHECK_STAGE))
    db.execute("UPDATE tasks SET status='queued',error=NULL,failure_category=NULL,next_retry_at=NULL,"
               "updated_at=? WHERE id=?", (stamp, ticket))
    db.execute("UPDATE tickets SET status='queued',updated_at=? WHERE id=?", (stamp, ticket))
    db.execute("UPDATE threads SET status='active',updated_at=? WHERE id=?", (stamp, task["thread_id"]))
    db.execute("INSERT INTO outbox(id,topic,aggregate_id,payload,status,created_at) VALUES(?,?,?,?,?,?)",
               (uuid4().hex, "ticket.status_changed", ticket,
                json.dumps(dict(ticket_id=ticket, status="queued", reason="step_rechecked")), "pending", stamp))
    last = result["rechecks"][-1]
    last.update(continuation="queued", epoch=cp["epoch"])
    result.update(block_reason=None, summary=f"{review['step_id']} 复验通过，已排队继续原任务。")
    return ""


def claim(db, task, result):
    """Only the dispatcher can supply this capability, never a user event."""
    last = (result.get("rechecks") or [{}])[-1]
    if (last.get("continuation") != "queued" or last.get("status") != "step_passed"
            or not all(last.get(k) for k in ("sha256", "step_id", "epoch"))
            or not all(result.get(k) for k in ("snapshot_id", "snapshot_request_id", "sha256", "snapshot_sha256"))
            or last.get("digest") != result.get("snapshot_sha256")
            or not re.fullmatch("[0-9a-f]{32}", str(last.get("id", "")))
            or not db.execute("SELECT 1 FROM artifacts WHERE ticket_id=? AND id=? AND sha256=? "
                              "AND kind='verification-report'", (task["id"], last["id"], last["sha256"])).fetchone()):
        return False
    task["_rechecked"] = dict(run_id=last["id"], sha256=last["sha256"], step_id=last["step_id"],
                              epoch=last["epoch"], digest=last["digest"], snapshot_id=result["snapshot_id"],
                              request_id=result["snapshot_request_id"], original=result["sha256"])
    return True


def load(directory, task, manager, plan):
    """Validate before claiming a new epoch. No fallback to initialization or an earlier step."""
    key = task["_rechecked"]
    path = Path(directory) / "rechecks" / (key["run_id"] + ".json")
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or path.stat().st_size > 64000000:
        raise ValueError("复验报告不可用")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != key["sha256"]:
        raise ValueError("复验报告校验失败")
    review = json.loads(raw)
    resume = review["resume"]
    state = manager.store.get_state(task["id"])
    checkpoint = manager.store.get_checkpoint(task["id"])
    if (not state or not checkpoint or manager.store.lease_state(task["id"])["lease_owner"]
            or state.epoch != key["epoch"] or checkpoint.epoch != state.epoch
            or state.assignment != checkpoint.assignment or checkpoint.revision != resume["revision"]
            or key["request_id"] != task["id"] + ":" + state.assignment
            or review["task_id"] != task["id"] or review["run_id"] != key["run_id"]
            or review["manifest_sha256"] != key["digest"] or review["original_report_sha256"] != key["original"]
            or resume["snapshot_id"] != key["snapshot_id"] or resume["attempt"] != task["attempt"]
            or review["step_id"] != key["step_id"] or not verified_step(review, plan, checkpoint.snapshot_sha256)
            or not matches(state.to_dict(), resume, plan, key["step_id"], task["event_id"])):
        raise ValueError("复验报告与原任务检查点不一致")
    return review


def commit(manager, review, files, probes):
    """Submit the verified step through the normal gate, including its required checks."""
    from ..tools.cli.testing import snapshot
    resume = review["resume"]
    identity = snapshot(files)
    state = manager.state
    if (identity != review["snapshot_sha256"] or state.instruction_version != resume["instruction_version"]
            or manager.pending_intents() or state.suspended or state.workflow["plan"] != review["plan"]):
        raise ValueError("恢复内容或任务指令与复验不一致")
    step = review["step_id"]
    request = manager.step_complete(step_id=step, revision=state.revision,
                                    artifact_refs=resume["artifact_refs"], pending_checks=resume["required_checks"])
    if not request.get("ok"):
        raise ValueError("无法提交复验步骤")
    evidence = dict(status="passed", task_id=manager.task_id, step_id=step, scope=step,
                    instruction_version=state.instruction_version, source="trusted_check_runner",
                    snapshot_sha256=identity, scope_hashes=resume["scope_hashes"],
                    checks=review["worker_checks"], case_results=review["checks"], verifier=review.get("verifier"))
    result = manager.finalize_step(verification=evidence, snapshot_sha256=identity,
                                   snapshot_ref="workspace_snapshot:" + resume["snapshot_id"])
    if not result.get("ok") or result.get("status") != "completed":
        raise ValueError("复验步骤未满足提交条件")
    if review.get("verifier"):
        probes.remember(review)
        return result
    if not hasattr(probes, "scripts_for"):
        # Historical handoffs can resume, but their programs are never executed implicitly.
        return result
    scripts = probes.scripts_for(review["plan"])
    scripts.update(resume.get("scripts", {}))
    for row in review["checks"]:
        probes.restore(review["plan"], row, identity)
        if row.get("test_code"):
            scripts["case:" + row["case_id"]] = row["test_code"]
    return result
