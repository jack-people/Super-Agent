"""Local Worker preflight and portable comparison for independent hosts.

Set SUPER_AGENT_DATABASE_URL in the launch environment. See docs/cross-node-deployment.md.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from super_agent.config import Config
from super_agent.runtime.cross_node import _baseline_ok, cross_node_preflight, explain_preflight
from super_agent.runtime.shared_storage import initialize_storage


PROCEDURE = [
    "1. Confirm that both nodes run the same code version and rollout policy. Record hashes.",
    "2. Confirm the same activated PostgreSQL budget ledger, pricing and recovery tables on both nodes.",
    "3. Verify shared_storage_id, Git commit and cross-host reads from both mounted volumes.",
    "4. Node A claims the ticket, completes one verified step, then is stopped (SIGKILL) after its checkpoint is durable.",
    "5. Wait for the watchdog and B to claim the same ticket. Verify a newer epoch, new lease, valid snapshot and budget references, and no access to A's private paths.",
    "6. Compare final files/permissions/remaining quota/steps/delivery against a no-fault control.",
    "7. Disconnect snapshot store, artifact store, DB and budget in turn; each must stop with an explainable blocked reason.",
    "8. Run a separate W2 cross-ticket drill; ordinary CLI executor lifecycle is out of scope.",
]


def node_report(config, root, node, peer=None):
    """Compare deployment identities without sharing private directories or DSNs."""
    result = cross_node_preflight(config, runtime_root=root)
    report = {"format": 1, "node": node, "ok": result["ok"], "blocked": result["blocked"]}
    if not result["ok"]:
        report["reason"] = explain_preflight(result)
        return report
    checks = result["checks"]
    report["deployment"] = {
        "repository": config.repository,
        "baseline": checks["fixed_baseline"]["commit"],
        "storage": checks["storage_identity"]["id"],
        "budget": checks["budget_ledger"]["contract"],
        "postgres_ha_system_id": config.postgres_ha_system_id,
        "executor_model": config.executor_model,
    }
    if peer is not None:
        if (not isinstance(peer, dict) or peer.get("format") != 1 or peer.get("ok") is not True
                or not isinstance(peer.get("node"), str) or not peer["node"] or peer["node"] == node
                or peer.get("deployment") != report["deployment"]):
            report.update(ok=False, blocked=["peer"], reason="different_deployment_or_invalid_peer")
        else:
            report["peer_verified"] = True
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Worker deployment checks (no task execution)")
    parser.add_argument("--config", required=True)
    parser.add_argument("--node-a-root")
    parser.add_argument("--node-b-root")
    parser.add_argument("--node-id")
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--peer-report", type=Path)
    parser.add_argument("--initialize-storage", action="store_true",
                        help="offline, create write-once volume markers and print shared_storage_id")
    parser.add_argument("--dsn", default="")
    parser.add_argument("--execute", action="store_true",
                        help="allowed only on a provisioned two-node environment")
    args = parser.parse_args()

    config = Config(**json.loads(Path(args.config).read_text(encoding="utf-8")))
    if args.node_id is not None or args.runtime_root is not None or args.peer_report is not None:
        if (not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", args.node_id or "") or not args.runtime_root
                or args.node_a_root or args.node_b_root or args.initialize_storage or args.execute or args.dsn):
            parser.error("use --node-id and --runtime-root with an optional --peer-report and environment DSN")
        peer = None
        if args.peer_report is not None:
            try:
                peer = json.loads(args.peer_report.read_text(encoding="utf-8-sig"))
                if not isinstance(peer, dict):
                    raise ValueError
            except (OSError, ValueError, RecursionError):
                parser.error("invalid peer report")
        report = node_report(config, args.runtime_root, args.node_id, peer)
        print(json.dumps(report))
        return 0 if report["ok"] else 2
    if args.initialize_storage:
        if args.execute or args.node_a_root or args.node_b_root or config.shared_storage_id:
            parser.error("provision separately with an unbound configuration")
        baseline = _baseline_ok(config.workspace_root)
        if not baseline["ok"]:
            parser.error("fixed baseline unavailable")
        try:
            identity = initialize_storage(Path(config.shared_state_dir), Path(config.artifact_store_dir),
                                          baseline["commit"])
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            parser.error("storage initialization failed, check mounts, baseline, markers and link support")
        print(json.dumps({"shared_storage_id": identity, "baseline": baseline["commit"]}))
        return 0
    if not args.node_a_root or not args.node_b_root:
        parser.error("both node roots are required for preflight")
    node_a = Path(args.node_a_root)
    node_b = Path(args.node_b_root)
    a_result = cross_node_preflight(config, runtime_root=node_a, dsn=args.dsn or None)
    result = cross_node_preflight(config, runtime_root=node_b, dsn=args.dsn or None)
    a, b = node_a.resolve(), node_b.resolve()
    distinct = not (a.is_relative_to(b) or b.is_relative_to(a))
    result["checks"]["node_a_preflight"] = {
        "ok": a_result["ok"], "reason": explain_preflight(a_result) if not a_result["ok"] else "",
    }
    result["checks"]["distinct_runtime_roots"] = {
        "ok": distinct, "reason": "" if distinct else "same_runtime_root",
    }
    result["blocked"] = [name for name, check in result["checks"].items() if not check["ok"]]
    result["ok"] = not result["blocked"]
    result["status"] = "ready" if result["ok"] else "blocked"
    print(json.dumps({"preflight": result, "node_a": a_result, "explain": explain_preflight(result)},
                     ensure_ascii=False, indent=2))
    print("Cross-node drill procedure (not executed by this script):")
    for line in PROCEDURE:
        print("  " + line)
    if not result.get("ok"):
        print("BLOCKED: cross-node prerequisites are not met.", file=sys.stderr)
        return 2
    if not args.execute:
        print("PREFLIGHT ONLY: compare independent reports and run the documented drill separately.")
        return 0
    print("Preflight passed. Real two-node execution is an operator action; this "
          "scaffold intentionally does not emulate it.", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
