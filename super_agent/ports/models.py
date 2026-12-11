"""Ports and data contracts for Slow Path / Router LLM evaluation.

To plug in a real LLM later, implement `ModelGateway` (or configure
`HttpJsonModelGateway` in `super_agent/adapters/models.py`). The deterministic
core validates and clamps every decision returned through this port.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

ALLOWED_SLOW_DECISIONS: tuple[str, ...] = (
    "accepted",
    "continued",
    "reopened",
    "clarify",
    "ignored",
    "answered",
    "progress",
    "inspect",
)


@dataclass(frozen=True)
class SlowPathInput:
    event: dict[str, Any]
    thread_context: dict[str, Any] | None
    permission_ceiling: tuple[str, ...]
    auto_accept: bool
    proactive_kinds: tuple[str, ...]
    allowed_decisions: tuple[str, ...] = ALLOWED_SLOW_DECISIONS
    project_memory: dict[str, Any] | None = None


@dataclass(frozen=True)
class SlowPathDecision:
    decision: str
    reason: str
    model: str = "rule-based-fast-slow-pipeline"
    confidence: float = 1.0
    requested_permissions: tuple[str, ...] = ()
    clarification_prompt: str = ""
    structured_plan: str = ""
    final_answer: str = ""
    subject: str = ""


class ModelGateway(Protocol):
    """Pluggable LLM gateway port for Slow Path semantic routing."""

    model_name: str

    def evaluate_trigger(
        self,
        prompt_bundle: dict[str, Any],
        slow_input: SlowPathInput,
    ) -> dict[str, Any] | str | SlowPathDecision:
        ...
