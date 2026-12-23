from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.analytics import TransferSummaryRow
from ..domain.engine import PositionDelta
from ..domain.equity import EquityStatus, freshness_thresholds, parse_strict_decimal
from ..domain.position_risk import (
    CrossRisk,
    Exposure,
    Portfolio,
    PositionKey,
    RoundCapital,
    Schedules,
    Tier,
    changed_notional,
    cross_liquidations,
    risk_fields,
    round_capital,
)
from ..domain.types import ZERO, EventAction, d_str, to_decimal
from ..models import MaintenanceSchedule, OrderRecord, Position, Trader, TradingRound, TransferRecord
from ..storage.progress import get_backfill_cursor

MAX_SCHEDULE_AGE_MS = 24 * 3_600_000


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
) -> CrossRisk:
    if not priced or trader.sync_status == "stale" or trader.paused:
        return CrossRisk.unavailable(positions, "持仓或行情待同步")
    pos_max_ms, detail_max_ms, _cal_max_ms = freshness_thresholds(
        trader.poll_interval_seconds, trader.equity_interval_seconds,
    )
    ts = now_ms()
    if trader.last_detail_poll_ms and ts - trader.last_detail_poll_ms > detail_max_ms:
        return CrossRisk.unavailable(positions, "权益已过期")
    if (trader.last_detail_poll_ms or trader.wallet_anchor is not None) and (
        trader.last_position_poll_ms == 0 or ts - trader.last_position_poll_ms > pos_max_ms
    ):
        return CrossRisk.unavailable(positions, "持仓已过期")
    return cross_liquidations(positions, equity, schedules)


def _equity_bounds_pair(
    wallet_low: Decimal | None,
    wallet_high: Decimal | None,
    wallet_point: Decimal | None,
    floating: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    if wallet_low is None or wallet_high is None:
        return None, None
    if wallet_point is not None and wallet_low == wallet_point and wallet_high == wallet_point:
        return None, None
    return wallet_low + floating, wallet_high + floating


def compute_liquidation_bounds(
    trader: Trader,
    positions: dict[PositionKey, Exposure],
    schedules: Schedules,
    *,
    priced: bool,
    wallet_low: Decimal | None,
    wallet_high: Decimal | None,
    wallet_point: Decimal | None,
    floating: Decimal,
) -> dict[str, Any]:
    """Evaluate cross_liquidations at lower & upper wallet bounds when distinct from point estimate."""
    eq_low, eq_high = _equity_bounds_pair(wallet_low, wallet_high, wallet_point, floating)
    if eq_low is None or eq_high is None or not positions:
        return {
            "liquidation_down_pct_low": None,
            "liquidation_down_pct_high": None,
            "liquidation_up_pct_low": None,
            "liquidation_up_pct_high": None,
            "position_bounds": {},
        }
    risk_low = estimate_liquidations(trader, positions, eq_low, schedules, priced=priced)
    risk_high = estimate_liquidations(trader, positions, eq_high, schedules, priced=priced)

    def _pair(a: Decimal | None, b: Decimal | None, places: int = 2) -> tuple[str | None, str | None]:
        vals = [v for v in (a, b) if v is not None]
        if not vals:
            return None, None
        return d_str(min(vals), places), d_str(max(vals), places)

    down_lo, down_hi = _pair(risk_low.down_pct, risk_high.down_pct, 2)
    up_lo, up_hi = _pair(risk_low.up_pct, risk_high.up_pct, 2)
    pos_bounds: dict[PositionKey, tuple[str | None, str | None]] = {}
    for key in positions:
        p_lo, p_hi = _pair(risk_low.positions[key].price, risk_high.positions[key].price, 10)
        pos_bounds[key] = (p_lo, p_hi)
    return {
        "liquidation_down_pct_low": down_lo,
        "liquidation_down_pct_high": down_hi,
        "liquidation_up_pct_low": up_lo,
        "liquidation_up_pct_high": up_hi,
        "position_bounds": pos_bounds,
    }


def snapshot_equity(trader: Trader) -> Decimal:
    wallet = parse_strict_decimal(trader.wallet_balance)
    if wallet is not None:
        return to_decimal(trader.estimated_balance) if trader.last_position_poll_ms else wallet
    if not trader.last_position_poll_ms and not trader.last_detail_poll_ms:
        return to_decimal(trader.margin_balance)
    return to_decimal(trader.estimated_balance)


def begin_round(
    session: Session, trader: Trader, start: int, balance: Decimal, *, estimated_at: int | None = None,
) -> None:
    # Several fills at the same exchange timestamp share a single cash-flow boundary.
    existing = session.get(TradingRound, (trader.id, start))
    if existing and existing.closed_at_ms:
        existing.closed_at_ms = 0
        existing.closing_equity = None
        if existing.opening_balance is None:
            existing.opening_balance = d_str(balance)
            existing.estimated_at_ms = estimated_at
        trader.current_round = existing
        session.flush()
        return
    cycle = TradingRound(
        trader_id=trader.id, started_at_ms=start, opening_balance=d_str(balance), estimated_at_ms=estimated_at,
    )
    session.add(cycle)
    trader.current_round = cycle
    session.flush()


def end_round(session: Session, trader: Trader, at_ms: int, equity: Decimal) -> None:
    cycle = trader.current_round
    if cycle is not None:
        cycle.closed_at_ms = at_ms
        cycle.closing_equity = d_str(equity, 2)
        trader.current_round = None
        session.flush()


def initialize_round(session: Session, trader: Trader, rows: list[Position]) -> None:
    """Recover a round already in progress, once, independent of later price ticks."""
    if not rows or trader.current_round is not None:
        return
    start = min(p.opened_at_ms for p in rows)
    # A closed leg can overlap the oldest surviving leg and extend the round backwards.
    for opened, closed in session.execute(
        select(Position.opened_at_ms, Position.closed_at_ms)
        .where(Position.trader_id == trader.id).order_by(Position.closed_at_ms.desc())
    ):
        if closed <= start:
            break
        start = min(start, opened)
    as_of = max(trader.last_position_poll_ms, trader.last_detail_poll_ms, max(p.updated_at_ms for p in rows))
    wallet = parse_strict_decimal(trader.wallet_balance)
    if wallet is not None:
        from .equity import round_net_realized_pnl

        realized = round_net_realized_pnl(session, trader.id, start, as_of)
        opening = wallet - realized
        if opening <= ZERO:
            return
        begin_round(session, trader, start, opening, estimated_at=as_of)
    else:
        realized = sum((to_decimal(v) for v in session.scalars(
            select(OrderRecord.realized_pnl).where(
                OrderRecord.trader_id == trader.id, OrderRecord.order_update_time_ms.between(start, as_of),
            )
        )), ZERO)
        floating = sum((to_decimal(p.unrealized_pnl) for p in rows), ZERO)
        equity = snapshot_equity(trader)
        if equity <= ZERO:
            return
        begin_round(session, trader, start, equity - floating - realized, estimated_at=as_of)
    for row in rows:
        row.round_start_ms = start
    refresh_transfer_principals(session, trader)


def capital_for(
    trader: Trader, transfers: list[TransferSummaryRow], *, through: int | None = None,
) -> RoundCapital:
    cycle = trader.current_round
    if cycle is None:
        return RoundCapital()
    return round_capital(
        cycle.started_at_ms, to_decimal(cycle.opening_balance), cycle.estimated_at_ms,
        transfers, through=through,
    )


def load_round_transfers(session: Session, trader: Trader) -> list[TransferSummaryRow]:
    if trader.current_round is None:
        return []
    return [
        TransferSummaryRow(t.occurred_at_ms, t.direction, t.trans_type, to_decimal(t.amount), None, True, t.coin)
        for t in session.scalars(select(TransferRecord).where(
            TransferRecord.trader_id == trader.id, TransferRecord.occurred_at_ms >= trader.current_round.started_at_ms,
        ))
    ]


def refresh_transfer_principals(session: Session, trader: Trader) -> None:
    """Populate pre-upgrade and late historical transfers without rewriting emitted snapshots."""
    if trader.current_round is None:
        return
    rows = list(session.scalars(select(TransferRecord).where(
        TransferRecord.trader_id == trader.id, TransferRecord.occurred_at_ms >= trader.current_round.started_at_ms,
        TransferRecord.coin == "USDT", TransferRecord.trans_type != "LEAD_INVEST",
    ).order_by(TransferRecord.occurred_at_ms, TransferRecord.id)))
    if not rows:
        return
    capital = capital_for(trader, load_round_transfers(session, trader), through=trader.current_round.started_at_ms - 1)
    for row in rows:
        if row.feed_event_id is None or row.principal_before is None:
            row.principal_before = d_str(capital.principal)
        capital = capital.moved(row.direction, to_decimal(row.amount))


def equity_at_changes(
    trader: Trader, rows: list[Position], marks: dict[str, Decimal], changes: list[tuple[int, PositionDelta]],
) -> tuple[Decimal, list[Decimal]]:
    """Compute real-time equity as W + Σ uPnL(live_marks) without any detail-poll freeze.

    When trader.wallet_balance is present, first roll back realized PnL already baked into
    wallet_balance for order-backed deltas in this batch, then step forward through each
    change (estimating realized PnL for snapshot-fallback reduces/closes so equity stays continuous).
    """
    wallet = parse_strict_decimal(trader.wallet_balance)
    if wallet is not None:
        anchor_ms = trader.wallet_anchor_at_ms
        if anchor_ms is not None:
            wallet -= sum(
                (
                    delta.fill_pnl
                    for event_ms, delta in changes
                    if delta.order_id is not None and delta.fill_pnl is not None and event_ms > anchor_ms
                ),
                ZERO,
            )
        inventory: dict[PositionKey, tuple[Decimal, Decimal, Decimal]] = {
            (r.symbol, r.position_side): (
                to_decimal(r.quantity), to_decimal(r.entry_price), to_decimal(r.mark_price),
            )
            for r in rows
        }

        def _upnl_sum(override_marks: dict[str, Decimal]) -> Decimal:
            total = ZERO
            for (sym, side), (qty, entry, last_mark) in inventory.items():
                mp = override_marks.get(sym, last_mark)
                if qty > ZERO and entry > ZERO and mp > ZERO:
                    total += qty * (mp - entry) * (1 if side == "LONG" else -1)
            return total

        cur_marks: dict[str, Decimal] = {}
        references: list[Decimal] = []
        for event_ms, delta in changes:
            price = delta.price
            if delta.action == EventAction.ADD:
                cost = changed_notional(delta)
                if cost is not None:
                    price = cost / (delta.qty_after - delta.qty_before)
            cur_marks[delta.symbol] = price
            key = (delta.symbol, delta.side)
            if delta.fill_pnl is not None:
                if anchor_ms is None or delta.order_id is None or event_ms > anchor_ms:
                    wallet += delta.fill_pnl
            elif delta.order_id is None and delta.qty_after < delta.qty_before:
                prev_entry = delta.entry_price_before or (inventory[key][1] if key in inventory else ZERO)
                if prev_entry > ZERO and price > ZERO:
                    sign = 1 if delta.side == "LONG" else -1
                    wallet += (price - prev_entry) * (delta.qty_before - delta.qty_after) * sign
            if delta.qty_after <= ZERO:
                inventory.pop(key, None)
            else:
                entry = delta.entry_price_after or (inventory[key][1] if key in inventory else price)
                inventory[key] = (delta.qty_after, entry, price)
            references.append(wallet + _upnl_sum(cur_marks))
        cur_marks.update(marks)
        return wallet + _upnl_sum(cur_marks), references

    equity = snapshot_equity(trader)
    if equity <= ZERO or (not trader.last_position_poll_ms and not trader.last_detail_poll_ms):
        return equity, [equity] * len(changes)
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
    for _, delta in changes:
        price = delta.price
        if delta.action == EventAction.ADD:
            cost = changed_notional(delta)
            if cost is not None:
                price = cost / (delta.qty_after - delta.qty_before)
        equity += movement(delta.symbol, price)
        references.append(equity)
        sign = 1 if delta.side == "LONG" else -1
        quantities[delta.symbol] = quantities.get(delta.symbol, ZERO) + sign * (delta.qty_after - delta.qty_before)
        prices[delta.symbol] = price
    equity += sum((movement(symbol, mark) for symbol, mark in marks.items()), ZERO)
    return equity, references


@dataclass(frozen=True)
class ValuedPosition:
    row: Position
    exposure: Exposure
    pnl: Decimal
    fields: dict[str, Any]


def equity_status_fields(
    status: EquityStatus,
    *,
    suspect: bool,
    discrepancy: Decimal | None,
    checked_at_ms: int | None,
    changed_at_ms: int | None,
    wallet_low: Decimal | None,
    wallet_high: Decimal | None,
) -> dict[str, Any]:
    from ..domain.types import ms_to_iso

    return {
        "equity_status": status,
        "equity_suspect": suspect,
        "equity_discrepancy": d_str(discrepancy, 2),
        "equity_checked_at": ms_to_iso(checked_at_ms),
        "margin_balance_changed_at": ms_to_iso(changed_at_ms),
        "wallet_lower": d_str(wallet_low, 2),
        "wallet_upper": d_str(wallet_high, 2),
    }


def value_portfolio(
    session: Session, trader: Trader, prices: dict[str, str] | None = None, *, capital: RoundCapital | None = None,
) -> tuple[Portfolio, CrossRisk, list[ValuedPosition]]:
    rows = list(session.scalars(
        select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader.id)
        .order_by(Position.symbol, Position.position_side)
    ))
    marks = {s: mark for s, v in (prices or {}).items() if (mark := to_decimal(v)) > ZERO}
    equity, _ = equity_at_changes(trader, rows, marks, [])
    symbols = {p.symbol for p in rows}
    cursor = get_backfill_cursor(session, trader.id, "positions", "live") or {}
    priced = cursor.get("priced", True) and (prices is None or symbols <= marks.keys())
    if capital is None:
        capital = capital_for(trader, load_round_transfers(session, trader))
    return value_positions(trader, rows, marks, equity, capital, load_schedules(session, symbols), priced=priced)


def value_positions(
    trader: Trader, rows: list[Position], marks: dict[str, Decimal], equity: Decimal,
    capital: RoundCapital, schedules: Schedules, *, priced: bool,
) -> tuple[Portfolio, CrossRisk, list[ValuedPosition]]:
    positions: dict[PositionKey, Exposure] = {
        (p.symbol, p.position_side): Exposure(
            to_decimal(p.quantity), to_decimal(p.entry_price),
            marks.get(p.symbol, to_decimal(p.mark_price)), p.isolated,
        ) for p in rows
    }
    risk = estimate_liquidations(
        trader, positions, equity, schedules, priced=priced,
    )
    out = []
    for row in rows:
        key = (row.symbol, row.position_side)
        pos = positions[key]
        pnl = to_decimal(row.unrealized_pnl)
        if row.symbol in marks and pos.entry > ZERO:
            pnl = (pos.mark - pos.entry) * pos.quantity * (1 if row.position_side == "LONG" else -1)
        fields = risk_fields(pos, capital, pnl, risk.positions[key])
        out.append(ValuedPosition(row, pos, pnl, fields))
    portfolio = Portfolio(
        capital, equity, sum((p.pnl for p in out), ZERO),
        sum((p.mark * p.quantity for p in positions.values()), ZERO),
        sum((p.mark * p.quantity * (1 if key[1] == "LONG" else -1) for key, p in positions.items()), ZERO),
    )
    return portfolio, risk, out


def alert_metrics(
    portfolio: Portfolio, risk: CrossRisk, positions: list[ValuedPosition],
    symbol: str | None = None, side: str | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        **portfolio.fields(), **risk.fields(portfolio.equity),
    }
    if symbol:
        for p in positions:
            if (p.row.symbol, p.row.position_side) == (symbol, side):
                fields.update(p.fields)
                break
        return fields
    nearest = min(
        (p for p in positions if p.fields["liquidation_distance_pct"] is not None),
        key=lambda p: to_decimal(p.fields["liquidation_distance_pct"]), default=None,
    )
    if nearest:
        fields["nearest_symbol"] = nearest.row.symbol
        fields["nearest_side"] = nearest.row.position_side
        fields["liquidation_price"] = nearest.fields["liquidation_price"]
        fields["liquidation_distance_pct"] = nearest.fields["liquidation_distance_pct"]
    return fields
