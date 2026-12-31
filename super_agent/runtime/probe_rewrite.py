"""Bind verifier-owned replacements to the unchanged approved case and real execution."""

from ..application import execution_book as book
from ..application import acceptance_contract as rules


def sealed(plan):
    return bool(plan.get("version") and plan["version"] == book.plan_digest(plan))


def bound(plan, case):
    """Legacy, unversioned probes have no authoritative book for semantic replacement."""
    return sealed(plan) and case in plan.get("cases", plan.get("criteria", []))


def eligible(plan, criterion, row):
    case = criterion.get("case") or criterion
    if (not bound(plan, case) or plan.get("frozen") or criterion.get("frozen")
            or case.get("frozen") or row.get("frozen") or row.get("counterexample")
            or row.get("contract_failure") or row.get("cleanup_failed") or row.get("failure_kind") == "product"
            or not row.get("snapshot_sha256") or not row.get("test_code")
            or (row.get("status") not in ("failed", "zero_tests", "all_skipped", "timeout", "dependency_missing")
                and not (row.get("status") == "passed" and row.get("coverage_gap")))):
        return False
    if not plan.get("cases"):
        return row.get("profile") == "functional_" + case["id"]
    return (row.get("case_id") == case["id"] and row.get("profile") == case["profile"]
            and row.get("executor") == "independent_verifier" and case.get("verification") != "complete"
            and rules.valid_evidence(plan["version"], case, row["snapshot_sha256"],
                                     row.get("contract_evidence"), plan=plan))
