from __future__ import annotations

from decimal import Decimal
from typing import Any, Protocol

from ..domain.identity import PortfolioKey
from ..domain.position_risk import Schedules
from ..domain.types import PositionSnapshotItem, TransferFact


class ExchangeError(Exception):
    """Base error from upstream exchange adapter."""


class RateLimitError(ExchangeError):
    """Endpoint-level rate limit (e.g., Binance 11012005 / 90801003 / HTTP 429)."""

    def __init__(self, message: str, *, code: str = "", per_portfolio: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.per_portfolio = per_portfolio


class RegionBlockedError(ExchangeError):
    """HTTP 451 / 403 geo-restriction on the selected proxy route."""


class SourceUnavailableError(ExchangeError):
    """Transient network, timeout, HTTP 5xx, or unexpected payload shape."""


class InvalidPayloadError(SourceUnavailableError):
    """Upstream returned HTTP 200 with a malformed or unexpected JSON shape."""


class ExchangeAdapter(Protocol):
    name: str

    def parse_portfolio(self, raw: str) -> PortfolioKey | None: ...

    async def aclose(self) -> None: ...

    async def probe_latency(self, proxy_url: str | None = None) -> int: ...

    async def query_list(
        self,
        *,
        nickname: str = "",
        time_range: str = "30D",
        data_type: str = "ROI",
        portfolio_type: str = "ALL",
        hide_full: bool = False,
        page_number: int = 1,
        page_size: int = 20,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]: ...

    async def get_detail(self, portfolio_id: str, *, proxy_url: str | None = None) -> tuple[dict[str, Any], int]: ...

    async def get_maintenance_schedules(self, *, proxy_url: str | None = None) -> tuple[Schedules, int]: ...

    async def get_performance(
        self, portfolio_id: str, *, time_range: str = "30D", proxy_url: str | None = None
    ) -> tuple[dict[str, Any], int]: ...

    async def get_positions(
        self, portfolio_id: str, *, proxy_url: str | None = None
    ) -> tuple[list[PositionSnapshotItem], set[str], int]: ...

    async def get_order_history(
        self,
        portfolio_id: str,
        *,
        page_size: int = 50,
        index_value: str | None = None,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, int, int]: ...

    async def get_position_history(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 100,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]: ...

    async def get_transfers(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 50,
        proxy_url: str | None = None,
        seen_counts: dict[str, int] | None = None,
    ) -> tuple[list[TransferFact], int, int]: ...

    async def get_copy_traders_page(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 30,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]: ...

    async def get_chart_data(
        self,
        portfolio_id: str,
        *,
        data_type: str = "PNL",
        time_range: str = "30D",
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]: ...

    async def get_klines(
        self,
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        interval: str = "15m",
        limit: int = 500,
        proxy_url: str | None = None,
    ) -> list[list[Any]] | None: ...

    async def get_mark_price_klines(
        self,
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        interval: str = "1m",
        limit: int = 30,
        proxy_url: str | None = None,
    ) -> list[list[Any]] | None: ...

    async def get_all_mark_prices(self, *, proxy_url: str | None = None) -> dict[str, Decimal]: ...

    async def get_mark_prices(self, symbols: list[str], *, proxy_url: str | None = None) -> dict[str, Decimal]: ...
