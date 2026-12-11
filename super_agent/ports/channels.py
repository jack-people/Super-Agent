"""Ports for outbound notification channels (GitHub, Feishu/IM, Webhooks, Local Sink).

To connect a real external reporting channel later, implement `OutboundChannel`
or subclass one of the templates in `super_agent/adapters/channels.py`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class DeliveryReceipt:
    delivered: bool
    external_ref: str = ""
    detail: str = ""


class OutboundChannel(Protocol):
    name: str

    def deliver(self, delivery: dict[str, Any]) -> DeliveryReceipt:
        ...
