from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.engine import PositionDelta
from ..domain.position_risk import (
    Exposure,
    Liquidation,
    PositionKey,
    Schedules,
    Tier,
    changed_notional,
    cross_liquidations,
    percentage,
    risk_fields,
)
from ..domain.types import ZERO, EventAction, d_str, to_decimal
from ..models import ActivePosition, MaintenanceSchedule, Trader
from ..storage.progress import get_backfill_cursor

MAX_SCHEDULE_AGE_MS = 24 * 3_600_000
MAX_EQUITY_AGE_MS = 15 * 60_000


@lru_cache(maxsize=2048)
def _parse_tiers(tiers_json: str) -> tuple[Tier, ...]:
    return tuple(Tier(*(Decimal(v) for v in tier)) for tier in json.loads(tiers_json))


def load_schedules(session: Session, symbols: set[str]) -> Schedules:
    if not symbols:
        return {}
    rows = session.scalars(select(MaintenanceSchedule).where(
        MaintenanceSchedule.symbol.in_(symbols),
        MaintenanceSchedule.fetched_at_ms >= now_ms() - MAX_SCHEDULE_AGE_MS,
    ))
    return {row.symbol: list(_parse_tiers(row.tiers_json)) for row in rows}


def estimate_liquidations(
    trader: Trader, positions: dict[PositionKey, Exposure], equity: Decimal,
    schedules: Schedules, *, priced: bool,
) -> dict[PositionKey, Liquidation]:
    if not priced or trader.sync_status == "stale":
        return dict.fromkeys(positions, Liquidation("持仓或行情待同步"))
    if trader.last_detail_poll_ms and now_ms() - trader.last_detail_poll_ms > MAX_EQUITY_AGE_MS:
        return dict.fromkeys(positions, Liquidation("权益已过期"))
    return cross_liquidations(positions, equity, schedules)


def snapshot_equity(trader: Trader) -> Decimal:
    if not trader.last_position_poll_ms and not trader.last_detail_poll_ms:
        return to_decimal(trader.margin_balance)
    return to_decimal(trader.estimated_balance)


def equity_at_changes(
    trader: Trader, rows: list[ActivePosition], marks: dict[str, Decimal], deltas: list[PositionDelta],
) -> tuple[Decimal, list[Decimal]]:
    """Mark each symbol at its fills in order, then reprice remaining inventory at the poll."""
    equity = snapshot_equity(trader)
    if equity <= ZERO or trader.last_position_poll_ms <= trader.last_detail_poll_ms:
        return equity, [equity] * len(deltas)
    quantities: dict[str, Decimal] = {}
    prices: dict[str, Decimal] = {}
    for row in rows:
        sign = 1 if row.position_side == "LONG" else -1
        quantities[row.symbol] = quantities.get(row.symbol, ZERO) + sign * to_decimal(row.quantity)
        prices[row.symbol] = to_decimal(row.mark_price)

    def movement(symbol: str, price: Decimal) -> Decimal:
        prior = prices.get(symbol, ZERO)
        if prior <= ZERO or price <= ZERO:
            return ZERO
        return quantities[symbol] * (price - prior)

    references = []
    for delta in deltas:
        price = delta.price
        if delta.action == EventAction.ADD:
            cost = changed_notional(delta)
            if cost is not None:
                price = cost / (delta.qty_after - delta.qty_before)
        equity += movement(delta.symbol, price)
        references.append(equity)
        sign = 1 if delta.side == "LONG" else -1
        before = -delta.qty_before if delta.action == EventAction.REVERSE else delta.qty_before
        quantities[delta.symbol] = quantities.get(delta.symbol, ZERO) + sign * (delta.qty_after - before)
        prices[delta.symbol] = price
    equity += sum((movement(symbol, mark) for symbol, mark in marks.items()), ZERO)
    return equity, references


@dataclass(frozen=True)
class ValuedPosition:
    row: ActivePosition
    exposure: Exposure
    pnl: Decimal
    fields: dict[str, Any]


def value_portfolio(
    session: Session, trader: Trader, prices: dict[str, str] | None = None,
) -> tuple[Decimal, list[ValuedPosition]]:
    rows = list(session.scalars(
        select(ActivePosition).where(ActivePosition.trader_id == trader.id)
        .order_by(ActivePosition.symbol, ActivePosition.position_side)
    ))
    marks = {s: mark for s, v in (prices or {}).items() if (mark := to_decimal(v)) > ZERO}
    equity, _ = equity_at_changes(trader, rows, marks, [])
    positions: dict[PositionKey, Exposure] = {
        (p.symbol, p.position_side): Exposure(
            to_decimal(p.quantity), to_decimal(p.entry_price),
            marks.get(p.symbol, to_decimal(p.mark_price)), p.isolated,
        ) for p in rows
    }
    symbols = {p.symbol for p in rows}
    cursor = get_backfill_cursor(session, trader.id, "positions", "live") or {}
    priced = cursor.get("priced", True) and (prices is None or symbols <= marks.keys())
    liquidations = estimate_liquidations(
        trader, positions, equity, load_schedules(session, symbols), priced=priced,
    )
    out = []
    for row in rows:
        key = (row.symbol, row.position_side)
        pos = positions[key]
        pnl = to_decimal(row.unrealized_pnl)
        if row.symbol in marks and pos.entry > ZERO:
            pnl = (pos.mark - pos.entry) * pos.quantity * (1 if row.position_side == "LONG" else -1)
        entry_pct = to_decimal(row.entry_notional_pct) if row.entry_notional_pct is not None else None
        fields = risk_fields(pos, entry_pct, equity, pnl, liquidations[key])
        out.append(ValuedPosition(row, pos, pnl, fields))
    return equity, out


def alert_metrics(
    session: Session, trader: Trader, symbol: str | None, side: str | None,
) -> dict[str, Any]:
    equity, positions = value_portfolio(session, trader)
    fields: dict[str, Any] = {"account_equity": d_str(equity, 2)}
    if symbol:
        for p in positions:
            if (p.row.symbol, p.row.position_side) == (symbol, side):
                fields.update(p.fields)
                break
        return fields
    if not positions:
        return fields
    total = sum((p.exposure.mark * p.exposure.quantity for p in positions), ZERO)
    fields["portfolio_notional_pct"] = d_str(percentage(total, equity), 2)
    nearest = min(
        (p for p in positions if p.fields["liquidation_distance_pct"] is not None),
        key=lambda p: to_decimal(p.fields["liquidation_distance_pct"]), default=None,
    )
    if nearest:
        fields.update(nearest.fields)
        fields["nearest_symbol"] = nearest.row.symbol
        fields["nearest_side"] = nearest.row.position_side
    else:
        fields["liquidation_reason"] = positions[0].fields["liquidation_reason"]
    return fields
