"""Program-owned projection of the approval and the latest independent verdict."""
from ...application.requirements import workflow


def _commit(manager, mutate):
    result = manager.mutate(mutate)
    if not result["ok"]:
        raise RuntimeError("workflow state conflict: " + result["error"])


def bind(manager, approval):
    plan = approval["plan"]
    initial = workflow(plan, "executing", approval["event_id"])

    def apply(state):
        if state.workflow:
            if any(state.workflow[k] != initial[k] for k in ("version", "approval_event")):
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
    _commit(manager, apply)


def verifying(manager, snapshot):
    def apply(state):
        state.workflow.update(phase="verifying", snapshot=snapshot,
                              criteria={key: "pending" for key in state.workflow["criteria"]})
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
        flow["issues"] = [f"{key} {item['actual']} {item['fix']}"[:350]
                          for key, item in rows.items() if item["status"] != "passed"]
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
            # Preserve historical checks. Only the new step can authorize a new snapshot.
            if state.finished:
                state.milestones.append(step)
                state.current_step = dict(step)
            else:
                # A failed startup probe leaves the original step uncommitted.
                state.current_step["objective"] = step["objective"]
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
