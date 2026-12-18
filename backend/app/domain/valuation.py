from __future__ import annotations

from decimal import Decimal
from typing import Any

from .types import HUNDRED, ZERO, to_decimal

_INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def position_roe_pct(upnl: Decimal, qty: Decimal, mark_price: Decimal, leverage: Decimal) -> Decimal:
    """Live position ROE % using Binance Futures Cross margin denominator: abs(qty) * mark_price / leverage.

    Matches the live unrealized ROE column displayed on Binance lead-trader pages.
    """
    if mark_price <= ZERO or qty == ZERO:
        return ZERO
    lev = leverage if leverage > ZERO else Decimal("1")
    margin_basis = (abs(qty) * mark_price) / lev
    if margin_basis <= ZERO:
        return ZERO
    return (upnl / margin_basis) * HUNDRED


def excursion_return_pct(price_diff: Decimal, avg_cost: Decimal, leverage: Decimal) -> Decimal:
    """Entry-based leveraged return % used for historical OHLCV MFE/MAE excursion computation."""
    if avg_cost <= ZERO:
        return ZERO
    lev = leverage if leverage > ZERO else Decimal("1")
    return (price_diff / avg_cost) * lev * HUNDRED


def kline_interval_ms(interval: str) -> int:
    return _INTERVAL_MS.get(interval, 60_000)


def choose_kline_interval(start_ms: int, end_ms: int) -> str:
    """Choose the finest exchange kline interval that fits the whole window in <= 1000 bars."""
    dur_min = max(1, (end_ms - start_ms) // 60_000)
    if dur_min <= 900:
        return "1m"
    if dur_min <= 4500:
        return "5m"
    if dur_min <= 13_500:
        return "15m"
    if dur_min <= 54_000:
        return "1h"
    if dur_min <= 216_000:
        return "4h"
    return "1d"


def compute_excursion_from_klines(
    *,
    klines: list[list[Any]],
    side: str,
    avg_cost: Decimal,
    quantity: Decimal,
    leverage: Decimal,
    start_ms: int | None = None,
    end_ms: int | None = None,
    interval_ms: int | None = None,
) -> tuple[Decimal, Decimal, int, Decimal, Decimal, int] | None:
    """Derive (mfe_pct, mfe_pnl, mfe_at_ms, mae_pct, mae_pnl, mae_at_ms) from OHLCV candles intersecting [start_ms, end_ms]."""
    if not klines or avg_cost <= ZERO:
        return None
    qty = abs(quantity)
    step = interval_ms or 60_000
    best_high = Decimal("-1")
    best_high_ts = 0
    best_low: Decimal | None = None
    best_low_ts = 0
    for bar in klines:
        if not isinstance(bar, list) or len(bar) < 5:
            continue
        ts = int(bar[0])
        if start_ms is not None and (ts + step) <= start_ms:
            continue
        if end_ms is not None and ts > end_ms:
            continue
        h = to_decimal(bar[2])
        lo = to_decimal(bar[3])
        if h > best_high:
            best_high = h
            best_high_ts = ts
        if lo > ZERO and (best_low is None or lo < best_low):
            best_low = lo
            best_low_ts = ts
    if best_high <= ZERO or best_low is None:
        return None

    if side.upper() == "SHORT":
        fav_diff = max(ZERO, avg_cost - best_low)
        adv_diff = min(ZERO, avg_cost - best_high)
        mfe_ts = best_low_ts
        mae_ts = best_high_ts
    else:
        fav_diff = max(ZERO, best_high - avg_cost)
        adv_diff = min(ZERO, best_low - avg_cost)
        mfe_ts = best_high_ts
        mae_ts = best_low_ts

    mfe_pct = excursion_return_pct(fav_diff, avg_cost, leverage)
    mae_pct = excursion_return_pct(adv_diff, avg_cost, leverage)
    mfe_pnl = fav_diff * qty
    mae_pnl = adv_diff * qty
    return mfe_pct, mfe_pnl, mfe_ts, mae_pct, mae_pnl, mae_ts
