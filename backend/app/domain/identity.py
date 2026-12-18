from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class PortfolioKey:
    """Canonical composite identifier for a tracked lead portfolio (`<exchange>:<portfolio_id>`)."""

    exchange: str
    portfolio_id: str

    def __post_init__(self) -> None:
        ex = self.exchange.strip().lower()
        pid = self.portfolio_id.strip()
        if not ex or not pid or ":" in ex:
            raise ValueError(f"Invalid portfolio key: exchange={self.exchange!r}, portfolio_id={self.portfolio_id!r}")
        object.__setattr__(self, "exchange", ex)
        object.__setattr__(self, "portfolio_id", pid)

    @property
    def value(self) -> str:
        return f"{self.exchange}:{self.portfolio_id}"

    @property
    def is_demo(self) -> bool:
        return self.portfolio_id.startswith("demo-")

    @classmethod
    def parse(cls, raw: str) -> PortfolioKey:
        text = raw.strip()
        if ":" not in text:
            raise ValueError(f"PortfolioKey must be '<exchange>:<portfolio_id>', got {raw!r}")
        ex, pid = text.split(":", 1)
        return cls(exchange=ex, portfolio_id=pid)

    def __str__(self) -> str:
        return self.value


def is_demo_trader_id(trader_id: str) -> bool:
    try:
        return PortfolioKey.parse(trader_id).is_demo
    except ValueError:
        return False
