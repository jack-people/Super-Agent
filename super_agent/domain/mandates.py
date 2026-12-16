"""Deterministic Mandate permission model and runtime boundary checks.

Philosophy ("模型负责灵活，程序负责底线"):
- Neither external event text nor an LLM Slow Path decision can grant permissions
  exceeding the configured permission ceiling.
- Every execution attempt re-verifies Mandate scope, expiry, and required capabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import Iterable

from .clock import now

KNOWN_PERMISSIONS: frozenset[str] = frozenset({
    "simulation.execute",
    "workspace.read",
    "workspace.write",
    "workspace.delete",
    "checks.run",
    "commands.run",
    "mcp.access",
    "network.access",
})


def default_ceiling_for_mode(executor_mode: str) -> tuple[str, ...]:
    if executor_mode == "simulation":
        return ("simulation.execute",)
    # New high-privilege permissions (commands.run, workspace.delete,
    # mcp.access, network.access) are intentionally absent from the default
    # ceiling: existing configurations that omit them keep their old scope
    # instead of silently gaining permissions.  They must be granted
    # explicitly through `mandate_permissions` and the task Mandate.
    return ("workspace.read", "workspace.write", "checks.run")


def effective_permission_ceiling(config) -> tuple[str, ...]:
    configured = getattr(config, "mandate_permissions", ())
    worker = getattr(config, "worker_permissions", None)
    if worker is not None and config.executor_mode == "direct_model":
        return tuple(p for p in worker if not configured or p in configured)
    if configured:
        return tuple(configured)
    return default_ceiling_for_mode(config.executor_mode)


def clamp_permissions(requested: Iterable[str] | None, config) -> tuple[str, ...]:
    """Intersect requested permissions with the deterministic config ceiling.

    If `requested` is None or empty, grants the configured ceiling. If `requested`
    is explicitly provided (e.g. a read-only Slow Path recommendation), only known
    permissions present in the ceiling survive. At least the base read/simulation
    capability is preserved if present in the ceiling so a valid task is executable.
    """
    ceiling = effective_permission_ceiling(config)
    ceiling_set = set(ceiling)
    if not requested:
        return ceiling
    clamped = tuple(p for p in ceiling if p in set(requested) and p in KNOWN_PERMISSIONS)
    if clamped:
        return clamped
    # Never escalate above ceiling; fall back to the safest base capability in ceiling.
    for minimal in ("simulation.execute", "workspace.read"):
        if minimal in ceiling_set:
            return (minimal,)
    return ()


def compute_expiry(ttl_seconds: int) -> str | None:
    if not ttl_seconds or ttl_seconds <= 0:
        return None
    dt = datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds))
    return dt.isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class MandateCheckResult:
    valid: bool
    reason: str = ""
    permissions: tuple[str, ...] = ()


def verify_mandate(mandate: dict | None, *, repository: str, executor_mode: str, current_iso: str | None = None) -> MandateCheckResult:
    """Validate Mandate scope, expiry, and minimum mode compatibility before/during execution."""
    if not mandate:
        return MandateCheckResult(False, "missing Mandate record for Ticket")
    scope = mandate.get("scope")
    if scope != repository:
        return MandateCheckResult(False, f"Mandate scope mismatch ({scope!r} != {repository!r})")

    expires_at = mandate.get("expires_at")
    if expires_at:
        ref_time = current_iso or now()
        try:
            exp_dt = datetime.fromisoformat(expires_at)
            ref_dt = datetime.fromisoformat(ref_time)
            if ref_dt >= exp_dt:
                return MandateCheckResult(False, "Mandate has expired")
        except ValueError:
            return MandateCheckResult(False, "invalid Mandate expires_at timestamp")

    raw_perms = mandate.get("permissions")
    if raw_perms is None:
        try:
            raw_perms = json.loads(mandate.get("permissions_json") or "[]")
        except (ValueError, TypeError):
            return MandateCheckResult(False, "corrupted Mandate permissions_json")

    if not isinstance(raw_perms, (list, tuple)) or not raw_perms:
        return MandateCheckResult(False, "Mandate grants zero permissions")

    perms = tuple(p for p in raw_perms if isinstance(p, str) and p in KNOWN_PERMISSIONS)
    if not perms:
        return MandateCheckResult(False, "Mandate contains no recognized permissions")

    if executor_mode == "simulation":
        if "simulation.execute" not in perms:
            return MandateCheckResult(False, "Mandate lacks simulation.execute permission")
    else:
        if "workspace.read" not in perms:
            return MandateCheckResult(False, "Mandate lacks workspace.read permission required by real executor")

    return MandateCheckResult(True, "ok", perms)
