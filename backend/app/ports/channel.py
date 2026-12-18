from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DeliveryResult:
    receipt: str


class TransientDeliveryError(Exception):
    """Retryable delivery failure."""


class PermanentDeliveryError(Exception):
    """Non-retryable delivery failure (e.g., expired Web Push subscription 404/410)."""

    def __init__(self, message: str, *, disable_target: bool = False) -> None:
        super().__init__(message)
        self.disable_target = disable_target


class ChannelAdapter(Protocol):
    channel: str

    async def send(
        self,
        *,
        destination: str,
        config: dict[str, str],
        event_id: str,
        trader_id: str,
        trader_name: str,
        title: str,
        summary: str,
        primary_topic: str,
        has_risk: bool,
        risk_reason: str | None,
        payload: dict[str, object],
        base_url: str,
    ) -> DeliveryResult: ...
