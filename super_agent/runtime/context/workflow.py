"""Program-owned projection of the approval and the latest independent verdict."""
from ...application import execution_book as book
from ...application.requirements import workflow


def _commit(manager, mutate):
    result = manager.mutate(mutate)
    if not result["ok"]:
        raise RuntimeError("workflow state conflict: " + result["error"])


def _plan_step_ids(plan):
    return {str(step["id"]) for step in plan.get("steps") or []}


def _bind_v2(state, plan):
    """Attach the approved book and initialize (or reconcile) derived progress.

    First bind initializes milestones, current_step and required_checks from the
    approved steps. Recovery only verifies and fills derived indexes; it never
    resets current_step, round, completed_refs or completed_steps.
    """
    flow = state.workflow
    book.validate_plan(plan)
    if state.workflow and flow.get("version") not in (None, plan["version"]):
        raise ValueError("approved execution book changed during execution")
    flow["schema_version"] = book.SCHEMA_VERSION
    flow["plan"] = plan
    if "config_checks" not in flow:
        step_profiles = {profile for step in plan["steps"]
                         for profile in book.profiles_for(plan, step["case_ids"])}
        flow["config_checks"] = [check for check in state.required_checks if check not in step_profiles]
    progress_empty = (not state.completed_refs and not state.completed_steps
                      and not state.pending_completion)
    if progress_empty:
        milestones, first, _checks = book.initial_progress(plan)
        state.milestones = milestones
        state.current_step = first
        # Case profiles are verified per case by the case-set gate, not as generic checks.
        state.required_checks = list(flow["config_checks"])
        state.next_action = first["objective"]
        state.finished = False
        flow["steps"] = {step["id"]: "pending" for step in plan["steps"]}
        flow["step_order"] = [step["id"] for step in plan["steps"]]
        flow["cases"] = {case["id"]: "pending" for case in plan["cases"]}
        flow["criteria"] = {ac["id"]: "pending" for ac in plan["criteria"]}
        flow["steps"][first["id"]] = "in_progress"
        return
    # Resume / repeated bind: keep progress, fill only missing derived indexes.
    flow.setdefault("steps", {step["id"]: "pending" for step in plan["steps"]})
    flow.setdefault("step_order", [step["id"] for step in plan["steps"]])
    flow.setdefault("cases", {case["id"]: "pending" for case in plan["cases"]})
    flow.setdefault("criteria", {ac["id"]: "pending" for ac in plan["criteria"]})
    for step_id in state.completed_refs:
        flow["steps"][step_id] = "done"
    current_id = str(state.current_step.get("id") or "")
    if current_id and not state.finished:
        flow["steps"].setdefault(current_id, "pending")
        if flow["steps"].get(current_id) == "pending":
            flow["steps"][current_id] = "in_progress"
    if not state.required_checks:
        state.required_checks = list(flow["config_checks"])


def bind(manager, approval):
    plan = approval["plan"]
    initial = workflow(plan, "executing", approval["event_id"])
    v2 = plan.get("schema_version") == book.SCHEMA_VERSION

    def apply(state):
        if state.workflow:
            if any(state.workflow.get(k) != initial[k] for k in ("version", "approval_event")):
                raise ValueError("approved requirements changed during execution")
        else:
            state.workflow = initial
        state.goal = plan["goal"]
        state.acceptance = [
            f"{ac['id']} {ac['requirement']} [{ac['method']}] {ac['verify']} → {ac['expected']}"
            for ac in plan["criteria"]
        ]
        if plan["scope"] not in state.constraints:
            state.constraints.append(plan["scope"])
        state.workflow["delivery"] = plan["delivery"]
        state.workflow["requirements"] = plan["requirements"]
        if v2:
            _bind_v2(state, plan)
    _commit(manager, apply)


def verifying(manager, snapshot):
    def apply(state):
        flow = state.workflow
        if flow.get("schema_version") == book.SCHEMA_VERSION:
            # Criteria are re-judged by the independent review; per-case evidence statuses
            # stay as recorded by the step gates until a repair step produces new evidence.
            flow.update(phase="verifying", snapshot=snapshot,
                        criteria={key: "pending" for key in flow.get("criteria", {})})
        else:
            flow.update(phase="verifying", snapshot=snapshot,
                        criteria={key: "pending" for key in flow["criteria"]})
        state.next_action = "独立验证全部获批验收项"
    _commit(manager, apply)


def record_review(manager, review, report_name, retry):
    def apply(state):
        flow = state.workflow
        if review.get("plan", {}).get("version") != flow["version"]:
            raise ValueError("review does not match approved requirements")
        flow["round"] += 1
        flow["report"] = report_name
        flow["snapshot"] = review["snapshot_sha256"]
        flow["stage"] = review.get("stage", "verifier")
        rows = {item["id"]: item for item in review.get("items", [])}
        flow["criteria"] = {key: rows.get(key, {}).get("status", "unverified")
                            for key in flow["criteria"]}
        failed = [key for key, item in rows.items() if item["status"] != "passed"
                  and (not retry or item.get("failure_kind", "product") == "product")]
        flow["issues"] = [f"{key} {rows[key]['actual']} {rows[key]['fix']}"[:350] for key in failed]
        if not review["approved"] and not flow["issues"]:
            flow["issues"] = [review["reason"][:600]]
        if review["approved"]:
            if not state.finished or set(flow["criteria"].values()) != {"passed"}:
                raise ValueError("incomplete verification cannot authorize delivery")
            flow["phase"] = "ready_for_review"
            state.next_action = "等待用户最终验收"
        elif retry:
            flow["phase"] = "revising"
            step = {"id": f"repair-{flow['round']}", "objective": "集中修复本轮问题并重新提交",
                    "requires": [], "checks": [], "status": "pending"}
            if flow.get("schema_version") == book.SCHEMA_VERSION and flow.get("plan"):
                step["case_ids"] = book.repair_case_ids(flow["plan"], failed)
                step["repair"] = True
                flow.setdefault("steps", {})[step["id"]] = "in_progress"
                state.required_checks = list(flow.get("config_checks") or [])
            # Preserve historical checks. Only the new step can authorize a new snapshot.
            if state.finished:
                state.milestones.append(step)
                state.current_step = dict(step)
            else:
                # A failed startup probe leaves the original step uncommitted.
                state.current_step["objective"] = step["objective"]
                if step.get("case_ids"):
                    state.current_step["case_ids"] = list(step["case_ids"])
            state.next_action = step["objective"]
            state.finished = False
            state.pending_completion = {}
            state.verification = {}
            state.final_gate = {}
        else:
            flow["phase"] = "blocked"
            state.next_action = "查看未通过或缺少证据的验收项"
            state.final_gate = {}
    _commit(manager, apply)
