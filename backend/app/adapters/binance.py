from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import defaultdict
from decimal import Decimal
from typing import Any

import httpx

from ..domain.analytics import PERFORMANCE_DAYS
from ..domain.identity import PortfolioKey
from ..domain.position_risk import Schedules, Tier
from ..domain.types import ZERO, PositionSnapshotItem, TransferFact, to_decimal
from ..ports.exchange import (
    InvalidPayloadError,
    RateLimitError,
    RegionBlockedError,
    SourceUnavailableError,
)

logger = logging.getLogger(__name__)

BAPI_BASE = "https://www.binance.com"
FAPI_BASE = "https://fapi.binance.com"
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

PORTFOLIO_URL_RE = re.compile(r"lead-details/(\d{10,24})")
PORTFOLIO_ID_RE = re.compile(r"^\d{10,24}$")

RATE_LIMIT_CODES = {"11012005", "90801003", "100001008"}


def extract_portfolio_id(raw: str) -> str | None:
    text = raw.strip()
    if PORTFOLIO_ID_RE.match(text):
        return text
    match = PORTFOLIO_URL_RE.search(text)
    if match:
        return match.group(1)
    return None


class BinanceAdapter:
    """Read-only Binance Futures Copy-Trade & Market Data adapter with proxy pooling."""

    name: str = "binance"

    def __init__(self, timeout: float = 12.0) -> None:
        self._timeout = timeout
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._last_order_call: dict[str, float] = {}

    def parse_portfolio(self, raw: str) -> PortfolioKey | None:
        pid = extract_portfolio_id(raw)
        return PortfolioKey(exchange=self.name, portfolio_id=pid) if pid else None

    def _client_for(self, proxy_url: str | None) -> httpx.AsyncClient:
        key = proxy_url or "__DIRECT__"
        client = self._clients.get(key)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                proxy=proxy_url or None,
                timeout=httpx.Timeout(self._timeout, connect=6.0),
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
            self._clients[key] = client
        return client

    async def aclose(self) -> None:
        for client in list(self._clients.values()):
            try:
                await client.aclose()
            except Exception:
                pass
        self._clients.clear()

    async def _request_bapi(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        proxy_url: str | None = None,
        per_portfolio_rate_limit: bool = False,
    ) -> tuple[Any, int]:
        client = self._client_for(proxy_url)
        url = f"{BAPI_BASE}{path}"
        started = time.monotonic()
        try:
            resp = await client.request(method, url, params=params, json=json_body)
        except httpx.TimeoutException as exc:
            raise SourceUnavailableError(f"请求超时 ({type(exc).__name__})") from exc
        except httpx.HTTPError as exc:
            raise SourceUnavailableError(f"网络错误 ({type(exc).__name__})") from exc
        latency_ms = int((time.monotonic() - started) * 1000)

        if resp.status_code == 451:
            raise RegionBlockedError("HTTP 451 地区受限")
        if resp.status_code == 403:
            raise RegionBlockedError("HTTP 403 访问被拒绝")
        if resp.status_code == 429:
            raise RateLimitError("HTTP 429 触发限流", code="429", per_portfolio=per_portfolio_rate_limit)
        if resp.status_code >= 500:
            raise SourceUnavailableError(f"HTTP {resp.status_code} 上游服务异常")
        if resp.status_code != 200:
            raise SourceUnavailableError(f"HTTP {resp.status_code} 非预期响应")

        try:
            body = resp.json()
        except ValueError as exc:
            raise SourceUnavailableError("上游返回非 JSON 数据") from exc

        if not isinstance(body, dict):
            raise SourceUnavailableError("上游响应结构异常")

        code = str(body.get("code", ""))
        if code in RATE_LIMIT_CODES:
            raise RateLimitError(
                f"币安限频 code={code}",
                code=code,
                per_portfolio=(code == "11012005" or per_portfolio_rate_limit),
            )
        if code != "000000":
            msg = str(body.get("message") or body.get("messageDetail") or "未知业务错误")
            raise SourceUnavailableError(f"业务码异常 code={code}: {msg[:120]}")
        return body.get("data"), latency_ms

    async def probe_latency(self, proxy_url: str | None = None) -> int:
        client = self._client_for(proxy_url)
        started = time.monotonic()
        try:
            resp = await client.get(f"{FAPI_BASE}/fapi/v1/time")
        except httpx.HTTPError as exc:
            raise SourceUnavailableError(f"连通性失败 ({type(exc).__name__})") from exc
        if resp.status_code == 451:
            raise RegionBlockedError("HTTP 451 地区受限")
        if resp.status_code != 200:
            raise SourceUnavailableError(f"HTTP {resp.status_code}")
        return int((time.monotonic() - started) * 1000)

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
    ) -> tuple[list[dict[str, Any]], int, int]:
        payload = {
            "pageNumber": page_number,
            "pageSize": min(max(page_size, 1), 50),
            "timeRange": time_range if time_range in {"7D", "30D", "90D"} else "30D",
            "dataType": data_type if data_type in {"ROI", "PNL", "MDD", "AUM", "COPY_PNL", "COPIER_PNL"} else "ROI",
            "favoriteOnly": False,
            "hideFull": hide_full,
            "nickname": nickname.strip(),
            "order": "DESC",
            "portfolioType": portfolio_type if portfolio_type in {"ALL", "PUBLIC", "PRIVATE", "SIGNAL"} else "ALL",
        }
        data, latency = await self._request_bapi(
            "POST",
            "/bapi/futures/v1/friendly/future/copy-trade/home-page/query-list",
            json_body=payload,
            proxy_url=proxy_url,
        )
        if not isinstance(data, dict):
            return [], 0, latency
        items = data.get("list") or []
        total = int(data.get("total") or len(items))
        return items if isinstance(items, list) else [], total, latency

    async def get_detail(self, portfolio_id: str, *, proxy_url: str | None = None) -> tuple[dict[str, Any], int]:
        data, latency = await self._request_bapi(
            "GET",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail",
            params={"portfolioId": portfolio_id},
            proxy_url=proxy_url,
        )
        if not isinstance(data, dict) or not data.get("leadPortfolioId"):
            raise SourceUnavailableError("未找到该带单组合")
        return data, latency

    async def get_performance(
        self, portfolio_id: str, *, time_range: str = "30D", proxy_url: str | None = None
    ) -> tuple[dict[str, Any], int]:
        tr = time_range if time_range in PERFORMANCE_DAYS else "30D"
        data, latency = await self._request_bapi(
            "GET",
            "/bapi/futures/v1/public/future/copy-trade/lead-portfolio/performance",
            params={"portfolioId": portfolio_id, "timeRange": tr},
            proxy_url=proxy_url,
        )
        return (data if isinstance(data, dict) else {}), latency

    async def get_maintenance_schedules(self, *, proxy_url: str | None = None) -> tuple[Schedules, int]:
        data, latency = await self._request_bapi(
            "GET", "/bapi/futures/v1/friendly/future/common/brackets", proxy_url=proxy_url,
        )
        rows = data.get("brackets") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise InvalidPayloadError("维持保证金档位结构异常")
        schedules: Schedules = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("riskBrackets"), list):
                continue
            symbol = str(row.get("symbol") or "").upper()
            tiers: list[Tier] = []
            for raw in row["riskBrackets"]:
                if not isinstance(raw, dict):
                    break
                tier = Tier(
                    to_decimal(raw.get("bracketNotionalFloor"), Decimal(-1)),
                    to_decimal(raw.get("bracketNotionalCap")),
                    to_decimal(raw.get("bracketMaintenanceMarginRate")),
                    to_decimal(raw.get("cumFastMaintenanceAmount"), Decimal(-1)),
                )
                if (
                    tier.floor != (tiers[-1].cap if tiers else ZERO)
                    or tier.cap <= tier.floor or not ZERO < tier.rate < 1
                    or not ZERO <= tier.deduction <= tier.floor * tier.rate
                ):
                    break
                tiers.append(tier)
            else:
                if tiers and symbol:
                    schedules[symbol] = tiers
        if not schedules:
            raise InvalidPayloadError("未获取有效维持保证金档位")
        return schedules, latency

    async def get_positions(
        self, portfolio_id: str, *, proxy_url: str | None = None
    ) -> tuple[list[PositionSnapshotItem], set[str], int]:
        data, latency = await self._request_bapi(
            "GET",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-data/positions",
            params={"portfolioId": portfolio_id},
            proxy_url=proxy_url,
        )
        if not isinstance(data, list):
            raise SourceUnavailableError("持仓接口返回结构异常")
        items: list[PositionSnapshotItem] = []
        one_way_symbols: set[str] = set()
        for row in data:
            if not isinstance(row, dict):
                raise SourceUnavailableError("持仓接口返回行结构异常")
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                raise SourceUnavailableError("持仓接口缺少合约字段")
            if "positionAmount" not in row and "positionAmt" not in row:
                raise SourceUnavailableError("持仓接口缺少数量字段")
            pos_side = str(row.get("positionSide") or "BOTH").strip().upper()
            if pos_side == "BOTH":
                one_way_symbols.add(sym)
            # Note: Binance returns "positionAmount" (and occasionally "positionAmt")
            qty = to_decimal(row.get("positionAmount", row.get("positionAmt")))
            if qty == ZERO:
                continue
            raw_upnl = row.get("unrealizedProfit")
            upnl = to_decimal(raw_upnl) if raw_upnl not in (None, "") else None
            items.append(
                PositionSnapshotItem(
                    symbol=sym,
                    position_side=pos_side,
                    quantity=qty,
                    entry_price=to_decimal(row.get("entryPrice")),
                    mark_price=to_decimal(row.get("markPrice")),
                    leverage=to_decimal(row.get("leverage"), Decimal("1")),
                    isolated=str(row.get("isolated", False)).lower() in {"true", "isolated", "1"},
                    unrealized_pnl=upnl,
                    notional_value=to_decimal(row.get("notionalValue")),
                    is_estimated=False,
                )
            )
        return items, one_way_symbols, latency

    async def get_order_history(
        self,
        portfolio_id: str,
        *,
        page_size: int = 50,
        index_value: str | None = None,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, int, int]:
        # Respect Binance's ~1 req / 2-3s per-portfolio cooldown on order-history
        now = time.monotonic()
        last = self._last_order_call.get(portfolio_id, 0.0)
        if now - last < 2.2:
            raise RateLimitError("order-history 本地冷却中", code="11012005", per_portfolio=True)
        self._last_order_call[portfolio_id] = now

        body: dict[str, Any] = {"portfolioId": portfolio_id, "pageSize": min(max(page_size, 1), 200)}
        if index_value:
            body["indexValue"] = index_value
        data, latency = await self._request_bapi(
            "POST",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history",
            json_body=body,
            proxy_url=proxy_url,
            per_portfolio_rate_limit=True,
        )
        if not isinstance(data, dict):
            raise InvalidPayloadError("order-history 返回结构异常")
        rows = data.get("list") or []
        next_cursor = data.get("indexValue")
        total = int(data.get("total") or 0)
        return (rows if isinstance(rows, list) else []), (str(next_cursor) if next_cursor else None), total, latency

    async def get_position_history(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 100,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        data, latency = await self._request_bapi(
            "POST",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/position-history",
            json_body={
                "portfolioId": portfolio_id,
                "pageNumber": page_number,
                "pageSize": min(max(page_size, 1), 200),
            },
            proxy_url=proxy_url,
        )
        if not isinstance(data, dict):
            return [], 0, latency
        rows = data.get("list") or []
        total = int(data.get("total") or len(rows))
        return (rows if isinstance(rows, list) else []), total, latency

    async def get_transfers(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 50,
        proxy_url: str | None = None,
        seen_counts: dict[str, int] | None = None,
    ) -> tuple[list[TransferFact], int, int]:
        data, latency = await self._request_bapi(
            "POST",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/transfer-history",
            json_body={
                "portfolioId": portfolio_id,
                "pageNumber": page_number,
                "pageSize": min(max(page_size, 1), 100),
            },
            proxy_url=proxy_url,
        )
        if not isinstance(data, dict):
            raise InvalidPayloadError("transfer-history 返回结构异常")
        rows = data.get("list") or []
        total = int(data.get("total") or len(rows))
        counts: dict[str, int] = seen_counts if seen_counts is not None else defaultdict(int)
        facts: list[TransferFact] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            ts = int(row.get("time") or 0)
            if ts <= 0:
                continue
            trans_type = str(row.get("transType") or "LEAD_DEPOSIT").upper()
            coin = str(row.get("coin") or "USDT").upper()
            amt = to_decimal(row.get("amount"))
            if amt == ZERO:
                continue
            direction = "WITHDRAW" if "WITHDRAW" in trans_type or amt < ZERO else "DEPOSIT"
            from_acc = str(row.get("from") or "") or None
            to_acc = str(row.get("to") or "") or None
            sig = f"{ts}|{trans_type}|{coin}|{abs(amt)}|{from_acc or ''}|{to_acc or ''}"
            counts[sig] = counts.get(sig, 0) + 1
            source_id = hashlib.sha256(f"{sig}#{counts[sig]}".encode()).hexdigest()[:24]
            facts.append(
                TransferFact(
                    source_id=source_id,
                    occurred_at_ms=ts,
                    direction=direction,
                    trans_type=trans_type,
                    coin=coin,
                    amount=abs(amt),
                    from_account=from_acc,
                    to_account=to_acc,
                )
            )
        return facts, total, latency

    async def get_copy_traders_page(
        self,
        portfolio_id: str,
        *,
        page_number: int = 1,
        page_size: int = 30,
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        data, latency = await self._request_bapi(
            "POST",
            "/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/copy-traders",
            json_body={
                "portfolioId": portfolio_id,
                "pageNumber": page_number,
                "pageSize": min(max(page_size, 1), 30),
            },
            proxy_url=proxy_url,
        )
        if not isinstance(data, dict):
            raise InvalidPayloadError("copy-traders 返回结构异常")
        rows = data.get("list") or []
        total = int(data.get("total") or 0)
        return (rows if isinstance(rows, list) else []), total, latency

    async def get_chart_data(
        self,
        portfolio_id: str,
        *,
        data_type: str = "PNL",
        time_range: str = "30D",
        proxy_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        data, latency = await self._request_bapi(
            "GET",
            "/bapi/futures/v1/public/future/copy-trade/lead-portfolio/chart-data",
            params={
                "dataType": data_type if data_type in {"PNL", "ROI"} else "PNL",
                "portfolioId": portfolio_id,
                "timeRange": time_range if time_range in PERFORMANCE_DAYS else "30D",
            },
            proxy_url=proxy_url,
        )
        return (data if isinstance(data, list) else []), latency

    async def get_klines(
        self,
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        interval: str = "15m",
        limit: int = 500,
        proxy_url: str | None = None,
    ) -> list[list[Any]] | None:
        """Return OHLCV bars, `[]` on confirmed HTTP 200 empty, or `None` on transient error/non-200."""
        client = self._client_for(proxy_url)
        try:
            resp = await client.get(
                f"{FAPI_BASE}/fapi/v1/klines",
                params={
                    "symbol": symbol,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": end_ms,
                    "limit": min(limit, 1000),
                },
            )
            if resp.status_code != 200:
                return None
            body = resp.json()
            return body if isinstance(body, list) else None
        except Exception:
            return None

    async def get_mark_price_klines(
        self,
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        interval: str = "1m",
        limit: int = 30,
        proxy_url: str | None = None,
    ) -> list[list[Any]] | None:
        """Return futures mark-price klines, `[]` on confirmed empty, or `None` on error."""
        client = self._client_for(proxy_url)
        try:
            resp = await client.get(
                f"{FAPI_BASE}/fapi/v1/markPriceKlines",
                params={
                    "symbol": symbol,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": end_ms,
                    "limit": min(limit, 1000),
                },
            )
            if resp.status_code != 200:
                return None
            body = resp.json()
            return body if isinstance(body, list) else None
        except Exception:
            return None

    async def get_all_mark_prices(self, *, proxy_url: str | None = None) -> dict[str, Decimal]:
        client = self._client_for(proxy_url)
        try:
            resp = await client.get(f"{FAPI_BASE}/fapi/v1/premiumIndex")
            if resp.status_code != 200:
                return {}
            body = resp.json()
            if not isinstance(body, list):
                return {}
            return {
                str(item["symbol"]).upper(): to_decimal(item.get("markPrice"))
                for item in body
                if isinstance(item, dict) and item.get("symbol")
            }
        except Exception:
            return {}

    async def get_mark_prices(self, symbols: list[str], *, proxy_url: str | None = None) -> dict[str, Decimal]:
        """Fetch mark prices for a small set of symbols (1 weight each) or batch all (10 weight)."""
        wanted = sorted({s.strip().upper() for s in symbols if s.strip()})
        if not wanted:
            return {}
        if len(wanted) > 6:
            return await self.get_all_mark_prices(proxy_url=proxy_url)
        client = self._client_for(proxy_url)

        async def _one(sym: str) -> tuple[str, Decimal | None]:
            try:
                r = await client.get(f"{FAPI_BASE}/fapi/v1/premiumIndex", params={"symbol": sym})
                if r.status_code != 200:
                    return sym, None
                d = r.json()
                mp = to_decimal(d.get("markPrice")) if isinstance(d, dict) else ZERO
                return sym, (mp if mp > ZERO else None)
            except Exception:
                return sym, None

        pairs = await asyncio.gather(*(_one(s) for s in wanted))
        return {sym: val for sym, val in pairs if val is not None}

