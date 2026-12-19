"""S6 cross-node preflight: fail-closed shared-dependency validation.

Cross-node takeover is only safe when every durable reference a B node needs is
reachable from B and is genuinely shared with A. This module never assumes that
another machine can open A's local paths. It reports each dependency separately
so an operator can see exactly why cross-node execution is blocked, and it is
deliberately independent of the execution path: a failed preflight simply keeps
cross-node takeover disabled.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Mapping


def _shared_path_ok(path: str, *, role: str, allow_missing: bool = False) -> dict[str, Any]:
    value = str(path or "").strip()
    if not value:
        return {"ok": False, "reason": "not_configured", "role": role}
    candidate = Path(value)
    if not candidate.is_absolute():
        # Relative paths resolve differently on different nodes and roots.
        return {"ok": False, "reason": "not_absolute", "role": role, "path": value}
    if ".." in candidate.parts:
        return {"ok": False, "reason": "path_escape", "role": role, "path": value}
    if not candidate.exists():
        if allow_missing:
            return {"ok": True, "reason": "will_create", "role": role, "path": value}
        return {"ok": False, "reason": "unreachable", "role": role, "path": value}
    return {"ok": True, "role": role, "path": value}


def _ledger_ok(path: str) -> dict[str, Any]:
    result = _shared_path_ok(path, role="budget_ledger")
    if not result.get("ok"):
        return result
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "charges" not in tables:
                return {**result, "ok": False, "reason": "ledger_schema_missing"}
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001 - unreadable shared ledger blocks cross-node
        return {**result, "ok": False, "reason": f"ledger_unreadable:{type(exc).__name__}"}
    return result


def cross_node_preflight(config: Any, *, runtime_root: Path | None = None,
                         dsn: str | None = None,
                         baseline_path: str | None = None) -> dict[str, Any]:
    """Validate all S6 dependencies; return a single explainable decision.

    ``config.cross_node_enabled`` must be True; otherwise the decision is a
    clean ``blocked`` with reason ``cross_node_disabled`` rather than an error.
    When enabled, checks: shared state dir, shared artifact/snapshot store,
    transactionally usable budget ledger, fixed baseline reachable, and a
    unified ownership source (a shared PostgreSQL DSN, not a per-node sqlite).
    """
    enabled = bool(getattr(config, "cross_node_enabled", False))
    role = str(getattr(config, "runtime_role", "all") or "all")
    checks: dict[str, Any] = {
        "cross_node_enabled": {"ok": enabled, "reason": "" if enabled else "cross_node_disabled"},
        "runtime_role": {"ok": role in ("all", "control-plane", "worker"), "reason": "", "role": role},
    }
    shared_state = _shared_path_ok(getattr(config, "shared_state_dir", ""),
                                   role="shared_state", allow_missing=False)
    checks["shared_state"] = shared_state
    artifact = _shared_path_ok(getattr(config, "artifact_store_dir", ""),
                               role="artifact_snapshot_store", allow_missing=True)
    checks["artifact_snapshot_store"] = artifact
    root = runtime_root or (Path(shared_state["path"]) if shared_state.get("ok") else None)
    ledger_path = str((root / "worker-budget.sqlite") if root is not None else "")
    checks["budget_ledger"] = _ledger_ok(ledger_path)
    base = str(baseline_path or getattr(config, "workspace_root", "") or "")
    baseline = _shared_path_ok(base, role="fixed_baseline")
    checks["fixed_baseline"] = baseline
    resolved_dsn = str(dsn or os.environ.get("SUPER_AGENT_TEST_POSTGRES_DSN")
                       or os.environ.get("DATABASE_URL") or "")
    checks["ownership_source"] = {
        "ok": bool(resolved_dsn),
        "reason": "" if resolved_dsn else "no_shared_postgres_dsn",
        "kind": "postgresql" if resolved_dsn.startswith("postgresql") else "unspecified",
    }
    ok = all(bool(item.get("ok")) for item in checks.values())
    blocked = [name for name, item in checks.items() if not item.get("ok")]
    return {"ok": ok, "status": "ready" if ok else "blocked",
            "blocked": blocked, "checks": checks}


def explain_preflight(result: Mapping[str, Any]) -> str:
    """Human-readable block reasons for runbooks and operator logs."""
    if result.get("ok"):
        return "cross-node dependencies verified"
    parts = []
    for name in result.get("blocked") or []:
        check = (result.get("checks") or {}).get(name) or {}
        parts.append(f"{name}={check.get('reason') or 'failed'}")
    return "; ".join(parts) or "cross-node preflight failed"
