"""Versioned, advisory-only failure evidence. No body lookups, model calls or task actions."""
import json
import re

from ..application.execution_book import digest
from . import incidents

VERSION = "failure-v3"
FAILURES = ("failed", "blocked", "rejected", "interrupted", "stale")
# The vocabulary is also the output allowlist. Descriptions are fixed investigation hints.
REASONS = {
    "base_mismatch": ("workspace", "核对新任务的基线和快照归属，保留归属校验。"),
    "sandbox_prepare_failed": ("workspace", "核对沙箱准备及清理回执。"),
    "model_error": ("model", "核对模型调用回执与计量，未确认原因前不自动重试。"),
    "lease_held": ("resume", "核对原分配与检查点释放记录，禁止清除活跃租约。"),
    "takeover_disabled": ("resume", "核对上下文来源与接管策略，保留禁止接管。"),
    "snapshot_mismatch": ("resume", "核对检查点与工作区快照是否匹配。"),
    "missing_implementation": ("startup", "对照交付要求检查运行入口，排除纯文档交付。"),
    "startup_unsupported": ("startup", "检查可用的启动验证环境，不能用语法通过替代。"),
    "startup_failed": ("startup", "在相同快照复现启动失败，区分程序和环境错误。"),
    "max_steps_exceeded": ("step", "核对剩余轮次及步骤提交记录。"),
    "no_file_changes": ("step", "对照任务类型检查交付物与真实差异。"),
    "EVIDENCE_STALE": ("final_gate", "比较实际改动与已验收范围，刷新失效证据。"),
    "scope_changed": ("final_gate", "检查验收后文件变化和步骤摘要是否一致。"),
    "NOT_FINISHED": ("final_gate", "核对未完成的业务步骤和返修提交。"),
    "signed_zero": ("review", "在同一快照复核方向点积断言，保留动作反例。"),
    "test_script": ("review", "复核验证脚本的前置条件及反例。"),
    "evaluator_review_failed": ("review", "独立复核未通过项，区分产品、脚本和环境。"),
    "stale": ("heartbeat", "核对心跳、存活证据和执行回执。"),
    "interrupted": ("execution", "核对中断及外部回执，回执未知时禁止重派。"),
    "unknown": ("unknown", "缺少结构化证据，先核实失败阶段。"),
}


def executor_signal(model_error, basic, review):
    """Only use the current check set. A failed launch is not proof of a product bug."""
    if model_error:
        return "model_error"
    for item in basic:
        profile, status = item.get("profile"), item.get("status")
        if profile == "implementation" and status == "failed":
            return "missing_implementation"
        if profile in ("browser_start", "node_start", "python_start"):
            if status == "unsupported":
                return "startup_unsupported"
            if status == "failed":
                return "startup_failed"
    if review and not review.get("approved"):
        from ..runtime.probe_repair import direction_assertion
        if any(direction_assertion(review.get("plan") or {}, {}, record) for record in review.get("checks", [])
               if record.get("test_code")):
            return "signed_zero"
        if any(item.get("failure_kind") == "test_script" for item in review.get("items", [])):
            return "test_script"


def settlement(result, error):
    """Extract only exact machine codes at settlement. Never parse historical error text."""
    codes = []
    signal = result.get("diagnostic_code")
    if signal in ("missing_implementation", "startup_unsupported", "startup_failed",
                  "model_error", "test_script", "signed_zero"):
        codes.append(signal)
    if isinstance(error, str):
        resume = re.match(r"(?:RuntimeError: )?context_resume_blocked\[(lease_held|takeover_disabled|snapshot_mismatch)\](?:$|:)", error)
        if resume:
            codes.append(resume[1])
        elif error.startswith("UserError: workspace snapshot ownership mismatch (base_commit) for "):
            codes.append("base_mismatch")
    reason = result.get("block_reason")
    if reason in ("sandbox_prepare_failed", "no_file_changes", "max_steps_exceeded", "evaluator_review_failed"):
        codes.append(reason)
    gate = (result.get("verification") or {}).get("final_gate") or {}
    if gate.get("ok") is False and gate.get("reason_code") in ("NOT_FINISHED", "EVIDENCE_STALE"):
        codes.append(gate["reason_code"])
        if gate["reason_code"] == "EVIDENCE_STALE" and result.get("diagnostic_scope_changed") is True:
            codes.append("scope_changed")
    return {"version": VERSION, "codes": codes or ["unknown"]}


def _codes(row):
    if row["status"] in ("stale", "interrupted"):
        return [row["status"]]
    try:
        record = json.loads(row["progress_evidence"] or "{}").get("rsi", {})
        codes = record.get("codes")
        if (record.get("version") == VERSION and isinstance(codes, list) and 0 < len(codes) <= 4
                and all(isinstance(s, str) and s in REASONS for s in codes)):
            return codes
    except (ValueError, TypeError, AttributeError, RecursionError):
        pass
    return ["unknown"]


def history(db, task):
    rows = db.execute("SELECT id,attempt_no,status,progress_evidence FROM assignments WHERE ticket_id=? "
                      "AND status IN ('failed','blocked','rejected','stale','interrupted') "
                      "ORDER BY attempt_no,created_at,id", (task["id"],)).fetchall()
    calls = {r["aid"]: r["n"] for r in db.execute(
        "SELECT e.assignment_id AS aid,count(*) AS n FROM interaction_events e "
        "JOIN model_calls m ON m.interaction_id=e.interaction_id WHERE " + incidents.SCOPE +
        " AND m.model_role='worker' GROUP BY e.assignment_id", incidents.scope(task))} if rows else {}
    attempts = []
    for row in rows:
        codes = _codes(row)
        attempts.append(dict(attempt=row["attempt_no"], status=row["status"], codes=codes,
                             stage=REASONS[codes[0]][0], ref="assignment:" + row["id"],
                             recorded_worker_calls=calls.get(row["id"], 0)))
    cause = attempts[0]["codes"][0] if attempts else "unknown"
    stage, hint = REASONS[cause]
    return dict(version=VERSION, stage=stage, cause=cause, attempts=attempts, investigation=hint,
                assessment="unknown" if cause == "unknown" else "insufficient")


def dataset(rows):
    """Materialize a deterministic anonymous candidate set. No evidence IDs or free text."""
    cases = []
    seen = set()
    for row in rows:
        if row["task_id"] in seen or row["outcome"] not in FAILURES:
            continue
        seen.add(row["task_id"])
        facts = row["evidence"].get("diagnostics", {})
        attempts = [dict(status=a["status"], codes=a["codes"], recorded_worker_calls=a["recorded_worker_calls"])
                    for a in facts.get("attempts", [])]
        cases.append(dict(outcome=row["outcome"], cause=facts.get("cause", "unknown"), attempts=attempts))
    cases.sort(key=digest)
    return dict(version=VERSION, cases=cases, digest=digest([VERSION, cases]),
                independently_verified=False, automatic_rollout=False)


def compare(cause, *, revision, regression):
    """Offline comparison with an independently collected same-case regression receipt.

    Callers supply the reviewed fix revision and trusted test evidence, never task or model
    output. This diagnostic cannot issue a receipt or affect any authorization decision.
    """
    if not isinstance(cause, str) or cause not in REASONS or cause == "unknown":
        return "unknown"
    if not isinstance(regression, dict):
        return "insufficient"
    # Test for content without normalizing identifiers into a match.
    fields = (revision, regression.get("fix"), regression.get("tested_revision"),
              regression.get("evidence_ref"))
    if (not all(isinstance(value, str) and value.strip() for value in fields)
            or regression["fix"] != revision or regression.get("cause") != cause
            or regression.get("baseline_reproduced") is not True):
        return "insufficient"
    result = regression.get("result")
    if result == "passed":
        return "fix_supported"
    if result == "reproduced":
        return "reproduced"
    return "insufficient"
