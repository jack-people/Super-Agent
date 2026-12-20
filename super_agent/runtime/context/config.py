"""Experimental settings for just-in-time context management.

Defaults mirror the hand-off document: the mechanism is OFF, 16K is an input
soft target, 4K is reserved for output. The live pressure hook uses 80% of the
calibrated input target; soft_limit_tokens remains a legacy diagnostic.  All
numbers are tokens; a provider window smaller than target + reserve + safety
margin wins.  No char/byte/token units are mixed here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContextSettings:
    enabled: bool = False
    target_tokens: int = 16000
    soft_limit_tokens: int = 12000
    reserve_tokens: int = 4096
    recent_turns: int = 3
    index_max_tokens: int = 1500
    tool_preview_chars: int = 3000
    max_pinned_tokens: int = 4000
    provider_window_tokens: int = 0
    # Hard ceiling for dynamic step splitting; zero disables splitting.
    max_step_splits: int = 2
    # T07/T08: emit a compact working-state projection to the model.
    compact_state: bool = True
    # Execution lease duration; short leases allow crash takeover after expiry.
    lease_seconds: float = 7200.0
    # S3: durable session log writes/shadow rebuild are opt-in; restore stays off.
    session_log_enabled: bool = False
    shadow_rebuild_enabled: bool = False
    restore_enabled: bool = False
    session_retention_seconds: float = 86400.0

    def effective_target(self) -> int:
        """Input ceiling: the smaller of the target and the provider-safe window."""
        if self.provider_window_tokens > 0:
            safe = self.provider_window_tokens - self.reserve_tokens - 256
            return max(1024, min(self.target_tokens, safe))
        return self.target_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "context_management_enabled": self.enabled,
            "context_target_tokens": self.target_tokens,
            "context_soft_limit_tokens": self.soft_limit_tokens,
            "context_reserve_tokens": self.reserve_tokens,
            "context_recent_turns": self.recent_turns,
            "context_index_max_tokens": self.index_max_tokens,
            "context_tool_preview_chars": self.tool_preview_chars,
            "context_max_pinned_tokens": self.max_pinned_tokens,
            "context_session_log_enabled": self.session_log_enabled,
            "context_shadow_rebuild_enabled": self.shadow_rebuild_enabled,
            "context_restore_enabled": self.restore_enabled,
            "context_session_retention_seconds": self.session_retention_seconds,
        }


def settings_from_config(config: Any) -> ContextSettings:
    """Read experiment flags from the normal Config object (missing keys = defaults)."""
    def flag(name: str, default):
        return getattr(config, name, default)

    return ContextSettings(
        enabled=bool(flag("context_management_enabled", False)),
        target_tokens=int(flag("context_target_tokens", 16000)),
        soft_limit_tokens=int(flag("context_soft_limit_tokens", 12000)),
        reserve_tokens=int(flag("context_reserve_tokens", 4096)),
        recent_turns=int(flag("context_recent_turns", 3)),
        index_max_tokens=int(flag("context_index_max_tokens", 1500)),
        tool_preview_chars=int(flag("context_tool_preview_chars", 3000)),
        max_pinned_tokens=int(flag("context_max_pinned_tokens", 4000)),
        provider_window_tokens=int(flag("context_provider_window_tokens", 0)),
        compact_state=bool(flag("context_compact_state", True)),
        lease_seconds=float(flag("context_lease_seconds", 7200.0)),
        session_log_enabled=bool(flag("context_session_log_enabled", False)),
        shadow_rebuild_enabled=bool(flag("context_shadow_rebuild_enabled", False)),
        restore_enabled=bool(flag("context_restore_enabled", False)),
        session_retention_seconds=float(flag("context_session_retention_seconds", 86400.0)),
    )
