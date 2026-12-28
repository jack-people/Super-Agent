"""Worker window accounting in tokens. The legacy soft limit is diagnostic only."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .model_window import SAFETY_MARGIN, UNKNOWN_WINDOW, resolve_window


@dataclass(frozen=True)
class ContextSettings:
    enabled: bool = False
    target_tokens: int = 0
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
    window_source: str = ""
    executor_max_steps: int = 0

    def effective_target(self, usage_ratio: float = 1.0) -> int:
        """Reserve output before applying any explicit input cap and usage calibration."""
        window = self.provider_window_tokens or UNKNOWN_WINDOW
        available = max(0, window - self.reserve_tokens - SAFETY_MARGIN)
        if self.target_tokens:
            available = min(self.target_tokens, available)
        return int(available / max(1.0, usage_ratio))

    def to_dict(self) -> dict[str, Any]:
        return {
            "context_management_enabled": self.enabled,
            "context_target_tokens": self.target_tokens,
            "context_provider_window_tokens": self.provider_window_tokens,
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


def settings_from_config(config: Any, *, client=None) -> ContextSettings:
    """Read experiment flags from the normal Config object (missing keys = defaults)."""
    def flag(name: str, default):
        return getattr(config, name, default)

    window, source = resolve_window(config, client)
    output = getattr(client, "max_tokens", None) or flag("executor_max_tokens", 4096)
    return ContextSettings(
        enabled=bool(flag("context_management_enabled", False)),
        executor_max_steps=int(flag("executor_max_steps", 0)),
        target_tokens=int(flag("context_target_tokens", 0)),
        soft_limit_tokens=int(flag("context_soft_limit_tokens", 12000)),
        reserve_tokens=max(int(flag("context_reserve_tokens", 4096)), int(output)),
        recent_turns=int(flag("context_recent_turns", 3)),
        index_max_tokens=int(flag("context_index_max_tokens", 1500)),
        tool_preview_chars=int(flag("context_tool_preview_chars", 3000)),
        max_pinned_tokens=int(flag("context_max_pinned_tokens", 4000)),
        provider_window_tokens=window,
        window_source=source,
        compact_state=bool(flag("context_compact_state", True)),
        lease_seconds=float(flag("context_lease_seconds", 7200.0)),
        session_log_enabled=bool(flag("context_session_log_enabled", False)),
        shadow_rebuild_enabled=bool(flag("context_shadow_rebuild_enabled", False)),
        restore_enabled=bool(flag("context_restore_enabled", False)),
        session_retention_seconds=float(flag("context_session_retention_seconds", 86400.0)),
    )
