"""S6 cross-node drill scaffold (fail-closed).

This script checks both visible runtime roots from the current machine and
prints the procedure required to verify an independent two-node deployment.
It exits non-zero when prerequisites are missing. Local path checks cannot
prove that another host sees the same storage.

Usage:
    python scripts/verify_cross_node.py --config /path/to/direct-model.json \
        --node-a-root /srv/node-a --node-b-root /srv/node-b

Set SUPER_AGENT_DATABASE_URL in the launch environment for PostgreSQL.

Set --execute only on a provisioned two-node environment; without it the script
is a read-only preflight. Even with --execute, real model/渠道/cost/performance
samples must be recorded separately by the operator.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from super_agent.config import Config
from super_agent.runtime.cross_node import cross_node_preflight, explain_preflight


PROCEDURE = [
    "1. Both nodes run the same code version and rollout policy; record hashes.",
    "2. Shared PostgreSQL is reachable from both nodes; worker-budget ledger and ctx tables are shared, not copied.",
    "3. Shared artifact/snapshot store and fixed baseline repo are reachable by absolute path from both nodes.",
    "4. Node A claims the ticket, completes one verified step, then is stopped (SIGKILL) after its checkpoint is durable.",
    "5. Node B claims the same ticket; verify epoch increases, lease owner is B, snapshot/ledger refs verify, no A private path is used.",
    "6. Compare final files/permissions/remaining quota/steps/delivery against a no-fault control.",
    "7. Disconnect snapshot store, artifact store, DB and budget in turn; each must stop with an explainable blocked reason.",
    "8. Run a separate W2 cross-ticket drill; ordinary CLI executor lifecycle is out of scope.",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="S6 cross-node preflight and drill scaffold")
    parser.add_argument("--config", required=True)
    parser.add_argument("--node-a-root", required=True)
    parser.add_argument("--node-b-root", required=True)
    parser.add_argument("--dsn", default="")
    parser.add_argument("--execute", action="store_true",
                        help="allowed only on a provisioned two-node environment")
    args = parser.parse_args()

    config = Config(**json.loads(Path(args.config).read_text(encoding="utf-8")))
    node_a = Path(args.node_a_root)
    node_b = Path(args.node_b_root)
    a_result = cross_node_preflight(config, runtime_root=node_a, dsn=args.dsn or None)
    result = cross_node_preflight(config, runtime_root=node_b, dsn=args.dsn or None)
    distinct = node_a.resolve() != node_b.resolve()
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
        print("PREFLIGHT ONLY: pass --execute on a provisioned two-node environment to proceed.")
        return 0
    print("Preflight passed. Real two-node execution is an operator action; this "
          "scaffold intentionally does not emulate it.", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
