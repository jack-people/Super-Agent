"""Deterministic channel-to-project mapping for stage E.

A channel mapping only *attributes* an already-authorized event to a project; it
never widens the repository/actor/channel authority established by the trusted
entry point. Mappings come from ``Config.channel_project_mappings`` whose keys
are one of::

    "<source>:<scope>"   e.g. "feishu:oc_xxx", "github:owner/repo", "manual:repo"
    "<source>"           a source-wide default

Resolution is exact-match only. Missing mappings and legacy mode return None so
old clients and unbound conversations keep their existing behaviour.
"""
from __future__ import annotations

from ..domain.errors import UserError


def _scope_for(source: str, event: dict) -> str:
    """Return the channel scope key component for a source, or empty string."""
    if source == "feishu":
        thread_key = str(event.get("thread_key") or "")
        # FEISHU_THREAD_RE: feishu:<chat_id>:<...>
        parts = thread_key.split(":")
        return parts[1] if len(parts) >= 2 and parts[1] else ""
    return str(event.get("repository") or "")


def channel_project_id(config, event: dict) -> str | None:
    """Resolve the project_id for an authorized event via configured mappings.

    Returns None when unbound/legacy (no mapping applies). Never raises for
    malformed events; an explicit conflicting project_id is handled by the
    caller (Engine.receive) so this helper stays a pure lookup.
    """
    if str(getattr(config, "workspace_mode", "isolated")) != "isolated":
        return None
    mappings = getattr(config, "channel_project_mappings", None)
    if not mappings or not isinstance(mappings, dict):
        return None
    source = str(event.get("source") or "")
    scope = _scope_for(source, event)
    for key in (f"{source}:{scope}" if scope else "", source):
        if key and key in mappings:
            value = mappings[key]
            if isinstance(value, str) and value.strip():
                return value.strip()[:128]
    return None


def apply_channel_project(config, event: dict) -> dict:
    """Return a copy of event with a resolved project_id, or the original event.

    Rules:
      * legacy mode / no mapping -> unchanged (legacy compatibility).
      * no explicit project_id + mapping -> inject mapped project_id.
      * explicit project_id == mapping -> unchanged.
      * explicit project_id != mapping -> raise UserError (cannot attribute an
        event to a project that conflicts with its channel authority).
    """
    mapped = channel_project_id(config, event)
    explicit = event.get("project_id")
    if not mapped:
        return event
    if not explicit:
        merged = dict(event)
        merged["project_id"] = mapped
        return merged
    if explicit != mapped:
        raise UserError("event project_id conflicts with its channel mapping")
    return event
