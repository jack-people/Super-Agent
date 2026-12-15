"""Tool authorization helpers built on top of the Mandate permission model."""
from __future__ import annotations

from ..domain.mandates import KNOWN_PERMISSIONS, verify_mandate
from .context import ToolContext


def tool_is_visible(tool, permissions) -> bool:
    """A tool is shown to the model only when every required permission is granted."""
    required = getattr(tool, "required_permissions", frozenset())
    return bool(required) and set(required) <= set(permissions)


def missing_permissions(tool, permissions) -> tuple[str, ...]:
    required = getattr(tool, "required_permissions", frozenset())
    return tuple(sorted(p for p in required if p not in set(permissions)))


def revalidate_permissions(context: ToolContext) -> tuple[frozenset[str], str]:
    """Re-check the task's live authorization at execution time.

    The context starts from the permissions granted when the task was claimed.
    If a verifier is attached, it re-validates scope/expiry and possibly
    narrowed grants against the current time; the result is intersected with
    the original grant so a verifier can never widen permissions.
    """
    original = set(context.permissions)
    verifier = context.permission_verifier
    if verifier is not None:
        try:
            valid, reason, current = verifier()
        except Exception as exc:  # noqa: BLE001 - fail closed
            return frozenset(), f"authorization check failed: {type(exc).__name__}"
        if not valid:
            return frozenset(), reason or "authorization is no longer valid"
        current_set = {p for p in current if p in KNOWN_PERMISSIONS}
        return frozenset(original & current_set), ""
    if context.mandate is not None:
        check = verify_mandate(
            context.mandate,
            repository=context.repository,
            executor_mode=context.executor_mode,
        )
        if not check.valid:
            return frozenset(), check.reason
        return frozenset(original & set(check.permissions)), ""
    return frozenset(original), ""


def check_tool_access(tool, context: ToolContext) -> tuple[bool, str]:
    granted, reason = revalidate_permissions(context)
    if reason:
        return False, reason
    missing = missing_permissions(tool, granted)
    if missing:
        return False, "missing permission(s): " + ", ".join(missing)
    return True, ""
