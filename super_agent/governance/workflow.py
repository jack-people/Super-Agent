"""Deterministic transitions of the human change-control ledger. No deployment code."""
from .manifest import authenticate, canonical, checksum, digest, proposal, require

REVIEWERS = {"business", "risk"}


def fresh(receipts, nodes, now):
    return set(receipts) == set(nodes) and all(0 <= now - stamp <= 300 for stamp in receipts.values())


def record(state, policy, entry):
    """Replay a signed entry, or validate a proposed append before commit."""
    now, envelope = entry["time"], entry["envelope"]
    role, action, plan, evidence = authenticate(policy, envelope, now)
    require(isinstance(plan, dict) and isinstance(evidence, dict) and isinstance(action, str))
    change_id = digest(plan)
    changes, nodes = state["changes"], state["nodes"]
    change = changes.get(change_id)
    if action == "propose":
        require(not change and role == "proposer" and not evidence)
        expected = proposal(state, plan["field"], plan["after"], plan["tests"], plan["ticket"],
                            plan["created"], plan["expires"], plan["channel"])
        require(canonical(plan) == canonical(expected) and plan["created"] <= now < plan["expires"],
                "基线、影响范围、策略或提案时间不匹配")
        changes[change_id] = dict(plan=plan, status="pending", approvals=[], observations={})
        return

    require(change and canonical(change["plan"]) == canonical(plan), "提案不存在或已变更")
    if action == "revoke":
        require(role in REVIEWERS | {"proposer"} and not evidence)
        if change["status"] in ("pending", "approved"):
            change["status"] = "revoked"
        else:
            require(change["status"] == "applying", "不能撤销已结束的操作")
            change.update(status="frozen", frozen_at=now)
        return

    if action in ("approve", "baseline", "claim"):
        require(change["status"] in ("pending", "approved") and state["active"] is None
                and state["version"] == plan["version"] and plan["baseline"] == digest(state["values"])
                and plan["created"] <= envelope["at"] <= now < plan["expires"],
                "存在未决操作、授权失效、重复消费或版本冲突")
        if action == "approve":
            require(role in REVIEWERS and role not in change["approvals"] and not evidence)
            change["approvals"].append(role)
            if set(change["approvals"]) == REVIEWERS:
                change["status"] = "approved"
                change["approved_at"] = now
            return

        require(set(change["approvals"]) == REVIEWERS and envelope["at"] >= change["approved_at"],
                "须在两人独立审批后重新签署基线与操作单")
        if action == "baseline":
            require(role.startswith("observer:") and set(evidence) == {"snapshot"} and checksum(evidence["snapshot"]))
            if evidence["snapshot"] != plan["baseline"]:
                # A conflicting signed observation must invalidate earlier attestations too.
                state["version"] += 1
                change["status"] = "drifted"
                return
            change["observations"][role.split(":")[1]] = envelope["at"]
            return

        require(role == "operator" and not evidence and fresh(change["observations"], nodes, now)
                and envelope["at"] >= max(change["observations"].values()),
                "执行前须由每个节点独立确认当前基线")
        state["active"] = change_id
        issue(state, change, entry, rollback=False)
        return

    require(state["active"] == change_id and evidence.get("operation") == change["operation"]
            and envelope["at"] >= change["issued"],
            "操作已结束或回执不属于当前操作")
    if action == "rollback":
        require(role == "operator" and set(evidence) == {"operation"} and change["status"] == "frozen"
                and fresh(change["stopped"], nodes, now) and envelope["at"] >= max(change["stopped"].values()),
                "回退前须确认原操作在所有节点已停止")
        issue(state, change, entry, rollback=True)
        return

    require(role.startswith("observer:"))
    node = role.split(":")[1]
    if action == "stopped":
        require(change["status"] == "frozen" and set(evidence) == {"operation"}
                and envelope["at"] >= change["frozen_at"])
        change["stopped"][node] = envelope["at"]
        return

    require(action == "verify" and change["status"] in ("applying", "rolling_back", "reconciling")
            and set(evidence) == {"operation", "snapshot", "result"}
            and evidence["result"] in ("ok", "failed", "unknown") and checksum(evidence["snapshot"]))
    require(envelope["at"] >= change.get("retry_after", 0), "必须重新核验当前回退结果")
    rollback = change["status"] != "applying"
    target = dict(state["values"])
    target[plan["field"]] = plan["rollback"] if rollback else plan["after"]
    if evidence["result"] != "ok" or evidence["snapshot"] != digest(target):
        change["status"] = "reconciling" if rollback else "frozen"
        change.update(frozen_at=now, retry_after=now+1)
        change["verified"] = {}
        return
    change["verified"][node] = envelope["at"]
    if fresh(change["verified"], nodes, now):
        state["values"] = target
        state["active"] = None
        change["status"] = "rolled_back" if rollback else "applied"


def issue(state, change, entry, *, rollback):
    # The committed entry is the single-use order. A lost response never creates a new order.
    state["version"] += 1
    change.update(status="rolling_back" if rollback else "applying", operation=entry["id"],
                  issued=entry["time"], fence=state["version"], verified={}, stopped={}, retry_after=0)
