"""S6 cross-node preflight: fail-closed shared-dependency validation.

Cross-node takeover is only safe when every durable reference a B node needs is
reachable from B and is genuinely shared with A. This module never assumes that
another machine can open A's local paths. It reports each dependency separately
so an operator can see exactly why cross-node execution is blocked. Startup
uses the same checks before enabling cross-node execution.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .shared_storage import check_volume, publish_once


def _shared_path_ok(path: str, *, role: str, directory: bool = True,
                    writable: bool = False) -> dict[str, Any]:
    value = str(path or "").strip()
    if not value:
        return {"ok": False, "reason": "not_configured", "role": role}
    candidate = Path(value)
    if not candidate.is_absolute():
        # Relative paths resolve differently on different nodes and roots.
        return {"ok": False, "reason": "not_absolute", "role": role, "path": value}
    if ".." in candidate.parts:
        return {"ok": False, "reason": "path_escape", "role": role, "path": value}
    try:
        if not candidate.exists():
            return {"ok": False, "reason": "unreachable", "role": role, "path": value}
        if directory and not candidate.is_dir():
            return {"ok": False, "reason": "not_directory", "role": role, "path": value}
        if not directory and not candidate.is_file():
            return {"ok": False, "reason": "not_file", "role": role, "path": value}
    except (OSError, ValueError):
        return {"ok": False, "reason": "unreachable", "role": role, "path": value}
    if writable:
        try:
            with tempfile.TemporaryDirectory(dir=candidate, prefix=".sa-preflight-") as probe:
                root = Path(probe)
                if role == "artifact_snapshot_store":
                    publish_once(root / "probe", b"super-agent")
                else:
                    path = root / "probe"
                    path.write_bytes(b"super-agent")
                    if role == "delivery_store":
                        path = path.rename(root / "published")
                    if path.read_bytes() != b"super-agent":
                        raise OSError("probe mismatch")
        except (OSError, ValueError):
            return {"ok": False, "reason": "directory_not_read_write", "role": role, "path": value}
    return {"ok": True, "role": role, "path": value}


def _ledger_ok(path: str) -> dict[str, Any]:
    result = _shared_path_ok(path, role="budget_ledger", directory=False)
    if not result.get("ok"):
        return result
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            columns = {row[1]: row for row in connection.execute("PRAGMA table_info(charges)")}
            required = {"id": "INTEGER", "task": "TEXT", "day": "TEXT",
                        "tokens": "INTEGER", "nano_usd": "INTEGER", "pending": "INTEGER"}
            if not columns:
                return {**result, "ok": False, "reason": "ledger_schema_missing"}
            if (any(name not in columns or columns[name][2].upper() != kind
                    for name, kind in required.items()) or columns["id"][5] != 1):
                return {**result, "ok": False, "reason": "ledger_schema_mismatch"}
            # Acquire the same transaction lock used for reservations, then
            # release it without writing any billing records.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "SELECT id,task,day,tokens,nano_usd,pending FROM charges LIMIT 0")
            connection.rollback()
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001 - unreadable shared ledger blocks cross-node
        return {**result, "ok": False, "reason": f"ledger_unreadable:{type(exc).__name__}"}
    return result


def _baseline_ok(path: str) -> dict[str, Any]:
    result = _shared_path_ok(path, role="fixed_baseline")
    if not result["ok"]:
        return result
    try:
        path = result["path"]
        inside = subprocess.run(
            ["git", "-C", path, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=5, check=True)
        commit = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, timeout=5, check=True)
        if inside.stdout.strip() != "true" or not commit.stdout.strip():
            raise ValueError("invalid baseline")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {**result, "ok": False, "reason": "baseline_git_unavailable"}
    return {**result, "commit": commit.stdout.strip()}


def _ownership_source_ok(dsn: str) -> dict[str, Any]:
    result = {"ok": False, "kind": "postgresql"}
    if not dsn:
        return {**result, "reason": "no_shared_postgres_dsn"}
    try:
        url = urlsplit(dsn)
        if url.scheme not in ("postgresql", "postgres") or not url.hostname or not url.path.strip("/"):
            raise ValueError("invalid PostgreSQL URL")
        # libpq validates each port in a multi-host URI. urlsplit.port assumes a single host.
    except ValueError:
        return {**result, "reason": "invalid_shared_postgres_dsn"}
    try:
        import psycopg
    except ImportError:
        return {**result, "reason": "postgres_driver_unavailable"}
    try:
        connection = psycopg.connect(dsn, connect_timeout=3, target_session_attrs="read-write",
                                     options="-c statement_timeout=3000")
    except Exception:
        return {**result, "reason": "postgres_unreachable"}
    try:
        with connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute(
                "SELECT lease_owner,lease_until,revision,state_json FROM ctx_task_states LIMIT 0")
            connection.execute("SELECT epoch,assignment,last_seq,history_ref FROM ctx_checkpoints LIMIT 0")
            connection.execute("SELECT current_assignment_id FROM tasks LIMIT 0")
            connection.execute("SELECT 1 FROM assignments LIMIT 0")
            connection.execute("SELECT 1 FROM ctx_session_entries LIMIT 0")
            connection.execute("SELECT 1 FROM ctx_artifacts LIMIT 0")
            ownership_tables = ("ctx_task_states", "ctx_checkpoints", "ctx_session_entries",
                                "ctx_artifacts", "ctx_intents", "tasks", "assignments")
            writable = connection.execute(
                "SELECT bool_and(has_table_privilege(rel, perm)) "
                "FROM unnest(%s::text[]) AS r(rel) CROSS JOIN "
                "unnest(ARRAY['SELECT','INSERT','UPDATE']) AS p(perm)",
                (list(ownership_tables),)
            ).fetchone()
            if not writable or not all(writable):
                return {**result, "reason": "postgres_ownership_not_writable"}
    except Exception:
        return {**result, "reason": "postgres_ownership_schema_unavailable"}
    return {"ok": True, "kind": "postgresql"}


def _postgres_budget_ok(config, root, ledger, dsn):
    pool = None
    try:
        if ledger is None:
            # Preflight must not create tables or run application migrations.
            from types import SimpleNamespace
            from ..infrastructure.postgres_budget import PostgresLedger
            from ..infrastructure.postgres_pool import PostgresPool
            if not dsn:
                raise ValueError("missing database")
            pool = PostgresPool(dsn, config)
            ledger = PostgresLedger(SimpleNamespace(independent_tx=pool.transaction), config, root)
        if not ledger.postgres or ledger.id != config.postgres_budget_ledger_id:
            raise ValueError("different ledger")
        ledger.verify(ledger.reference)
        return {"ok": True, "kind": "postgresql"}
    except Exception:
        return {"ok": False, "kind": "postgresql", "reason": "postgres_budget_unavailable"}
    finally:
        if pool:
            pool.close()


def cross_node_shared_checks(config: Any, *, baseline_path: str | None = None, ledger=None,
                             dsn=None) -> dict[str, Any]:
    """Recheck node-local access to the shared dependencies before using them."""
    state = _shared_path_ok(getattr(config, "shared_state_dir", ""),
                            role="shared_state", writable=True)
    root = Path(state["path"]) if state.get("ok") else None
    baseline = _baseline_ok(str(baseline_path or getattr(config, "workspace_root", "") or ""))
    artifacts = _shared_path_ok(getattr(config, "artifact_store_dir", ""),
                                role="artifact_snapshot_store", writable=True)
    storage_id = getattr(config, "shared_storage_id", "")
    output = _shared_path_ok(str(root / "out") if root else "", role="delivery_store", writable=True)
    try:
        if not storage_id or not root or not artifacts["ok"] or not baseline["ok"]:
            raise ValueError
        for path, role in ((root, "state"), (root / "out", "output"), (Path(artifacts["path"]), "artifacts")):
            check_volume(path, role, storage_id, baseline["commit"])
        identity = {"ok": True, "id": storage_id}
    except (ValueError, TypeError, OSError, RecursionError):
        identity = {"ok": False, "reason": "storage_identity_or_baseline_mismatch"}
    return {
        "shared_state": state,
        "storage_identity": identity,
        "delivery_store": output,
        "artifact_snapshot_store": artifacts,
        "budget_ledger": (_postgres_budget_ok(config, root, ledger, dsn)
                          if getattr(config, "postgres_budget_ledger_id", "") else
                          _ledger_ok(str(root / "worker-budget.sqlite") if root is not None else "")),
        "fixed_baseline": baseline,
    }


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
        "runtime_role": {"ok": role in ("all", "control-plane", "coordinator", "worker"), "reason": "", "role": role},
    }
    if not enabled:
        return {"ok": False, "status": "blocked", "blocked": ["cross_node_enabled"],
                "checks": checks}
    flags = ("context_management_enabled", "context_session_log_enabled",
             "context_restore_enabled", "context_takeover_enabled")
    missing_flags = [name for name in flags if not getattr(config, name, False)]
    checks["context_recovery"] = {
        "ok": not missing_flags and getattr(config, "executor_mode", "") == "direct_model",
        "reason": "cross_node_requires_direct_model_recovery" if (
            missing_flags or getattr(config, "executor_mode", "") != "direct_model") else "",
        "missing_flags": missing_flags,
    }
    resolved_dsn = str(dsn if dsn is not None else os.environ.get("SUPER_AGENT_DATABASE_URL", ""))
    checks.update(cross_node_shared_checks(config, baseline_path=baseline_path, dsn=resolved_dsn))
    if runtime_root is not None:
        checks["runtime_root"] = _shared_path_ok(
            str(runtime_root), role="runtime_root", writable=True)
    checks["ownership_source"] = _ownership_source_ok(resolved_dsn)
    ok = all(bool(item.get("ok")) for item in checks.values())
    blocked = [name for name, item in checks.items() if not item.get("ok")]
    return {"ok": ok, "status": "ready" if ok else "blocked",
            "blocked": blocked, "checks": checks}


def explain_preflight(result: Mapping[str, Any]) -> str:
    """Human-readable block reasons for runbooks and operator logs."""
    if result.get("ok"):
        return "current-node cross-node dependency checks passed"
    parts = []
    for name in result.get("blocked") or []:
        check = (result.get("checks") or {}).get(name) or {}
        parts.append(f"{name}={check.get('reason') or 'failed'}")
    return "; ".join(parts) or "cross-node preflight failed"
