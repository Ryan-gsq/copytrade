from __future__ import annotations

import asyncio
import json
import logging
import time
from decimal import Decimal

import websockets

from ..domain.types import to_decimal

logger = logging.getLogger(__name__)

# Since 2026-04-23 Binance USD-M Futures market streams moved under /market
WS_URL = "wss://fstream.binance.com/market/ws/!markPrice@arr@1s"


class MarkPriceCache:
    """In-memory live mark price cache fed by Binance Futures WebSocket with coalesced REST fallback."""

    def __init__(self) -> None:
        self._prices: dict[str, Decimal] = {}
        self._funding: dict[str, Decimal] = {}
        self._ws_open: bool = False
        self._ws_last_msg_ms: int = 0
        self._last_update_ms: int = 0
        self._symbol_updated_ms: dict[str, int] = {}
        self._rest_lock = asyncio.Lock()

    @property
    def ws_connected(self) -> bool:
        return self._ws_open and (int(time.time() * 1000) - self._ws_last_msg_ms < 10_000)

    @property
    def connected(self) -> bool:
        return self.ws_connected

    @property
    def fresh(self) -> bool:
        return self.ws_connected or (int(time.time() * 1000) - self._last_update_ms < 5_000)

    def symbol_updated_ms(self, symbol: str) -> int:
        return self._symbol_updated_ms.get(symbol.upper(), 0)

    def get_fresh(self, symbol: str, *, max_age_ms: int = 5_000) -> Decimal | None:
        su = symbol.upper()
        val = self._prices.get(su)
        if val is None:
            return None
        if int(time.time() * 1000) - self._symbol_updated_ms.get(su, 0) > max_age_ms:
            return None
        return val

    def get(self, symbol: str) -> Decimal | None:
        return self._prices.get(symbol.upper())

    def get_funding(self, symbol: str) -> Decimal | None:
        return self._funding.get(symbol.upper())

    def snapshot(self) -> dict[str, Decimal]:
        return dict(self._prices)

    def bulk_update(self, prices: dict[str, Decimal]) -> None:
        now = int(time.time() * 1000)
        for sym, val in prices.items():
            su = sym.upper()
            self._prices[su] = val
            self._symbol_updated_ms[su] = now
        if prices:
            self._last_update_ms = now

    async def ensure_fresh(self, symbols: list[str], binance: object, *, max_age_ms: int = 900) -> str:
        """Fetch REST (coalesced across callers) for any requested symbol whose individual quote is stale."""
        wanted = sorted({s.strip().upper() for s in symbols if s.strip()})
        ws_ok = self.ws_connected
        if not wanted:
            return "ws" if ws_ok else "rest"
        now = int(time.time() * 1000)
        # Allow slightly wider age window when WS is actively delivering frames
        eff_age = max(max_age_ms, 5_000) if ws_ok else max_age_ms
        if all(now - self._symbol_updated_ms.get(s, 0) < eff_age for s in wanted):
            return "ws" if ws_ok else "rest"
        async with self._rest_lock:
            now2 = int(time.time() * 1000)
            stale = [s for s in wanted if now2 - self._symbol_updated_ms.get(s, 0) >= eff_age]
            if not stale:
                return "ws" if ws_ok else "rest"
            fetcher = getattr(binance, "get_mark_prices", None)
            if fetcher is not None:
                fetched = await fetcher(stale)
                if fetched:
                    self.bulk_update(fetched)
        return "rest"

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        backoff = 3.0
        while not stop_event.is_set():
            try:
                async with websockets.connect(
                    WS_URL, ping_interval=20, ping_timeout=10, close_timeout=5, open_timeout=8
                ) as ws:
                    self._ws_open = True
                    logger.info("Opened Binance markPrice WebSocket (awaiting frames)")
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                        except TimeoutError:
                            logger.warning("markPrice WS received no frames for 10s; falling back to on-demand REST")
                            self._ws_open = False
                            break
                        try:
                            items = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(items, list):
                            now = int(time.time() * 1000)
                            if self._ws_last_msg_ms == 0:
                                logger.info("Receiving live frames from Binance markPrice WebSocket")
                            for entry in items:
                                sym = entry.get("s")
                                mp = entry.get("p")
                                if sym and mp:
                                    su = str(sym).upper()
                                    self._prices[su] = to_decimal(mp)
                                    self._symbol_updated_ms[su] = now
                                fr = entry.get("r")
                                if sym and fr is not None:
                                    self._funding[str(sym).upper()] = to_decimal(fr)
                            self._ws_last_msg_ms = now
                            self._last_update_ms = now
                            backoff = 3.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._ws_open = False
                logger.warning("markPrice WS disconnected (%s); retrying in %.0fs", type(exc).__name__, backoff)
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2.0, 120.0)
        self._ws_open = False
