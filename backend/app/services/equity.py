from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..adapters.market_ws import MarkPriceCache
from ..db import now_ms
from ..domain.equity import (
    OBS_MAX_COUNT,
    RECHECK_BACKOFF_MS,
    WINDOW_LOOKBACK_MS,
    WINDOW_PREV_BUFFER_MS,
    CalibrationObservation,
    EquityStatus,
    Interval,
    SettlementRow,
    calibrate_wallet,
    calibration_tolerance,
    compute_interval_from_window,
    drift_widening,
    freshness_thresholds,
    interval_contains,
    merge_intervals,
    obs_max_age_ms,
    parse_strict_decimal,
    pick_representative_interval,
    shift_intervals,
    wallet_settlement_adjustment,
)
from ..domain.types import ZERO, d_str, to_decimal
from ..models import (
    AccountSnapshot,
    Operation,
    OrderRecord,
    Position,
    PositionReport,
    SyncState,
    Trader,
    TransferRecord,
    WalletSettlement,
)
from ..ports.exchange import ExchangeAdapter
from ..storage.dialect import insert_or_ignore
from ..storage.progress import advance_sync_state, get_sync_state, is_stream_complete

logger = logging.getLogger(__name__)

_MINUTE_MS = 60_000
_VOL_TOL = Decimal("0.00000001")


@dataclass(frozen=True)
class TraderEquityState:
    status: EquityStatus
    wallet_balance: Decimal | None
    wallet_lower: Decimal | None
    wallet_upper: Decimal | None
    equity_suspect: bool
    equity_discrepancy: Decimal | None
    equity_checked_at_ms: int | None
    margin_balance_changed_at_ms: int | None
    pos_fresh: bool
    detail_fresh: bool
    cal_fresh: bool


def _load_equity_cursor(session: Session, trader_id: str) -> dict[str, Any]:
    row = get_sync_state(session, trader_id, "equity", "live")
    if row is None or not row.cursor_json:
        return {}
    try:
        parsed = json.loads(row.cursor_json)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _load_settlement_rows(session: Session, trader_id: str) -> list[SettlementRow]:
    rows = session.scalars(
        select(WalletSettlement)
        .where(WalletSettlement.trader_id == trader_id)
        .order_by(WalletSettlement.effective_at_ms, WalletSettlement.id)
    ).all()
    return [
        SettlementRow(
            id=r.id,
            lifecycle_id=r.lifecycle_id,
            effective_at_ms=r.effective_at_ms,
            gross_pnl=to_decimal(r.gross_pnl),
            net_pnl=to_decimal(r.net_pnl),
        )
        for r in rows
    ]


def wallet_delta_between(
    session: Session,
    trader_id: str,
    from_ms: int,
    to_ms: int | None = None,
    *,
    settlements: list[SettlementRow] | None = None,
) -> Decimal:
    """Compute G(from, to] + C(from, to] + R(from, to] in exact Decimal precision.

    Includes all USDT transfers (including LEAD_INVEST) for wallet accounting.
    """
    ord_q = select(OrderRecord.realized_pnl).where(
        OrderRecord.trader_id == trader_id,
        OrderRecord.order_update_time_ms > from_ms,
    )
    if to_ms is not None:
        ord_q = ord_q.where(OrderRecord.order_update_time_ms <= to_ms)
    gross = sum((to_decimal(v) for v in session.scalars(ord_q)), ZERO)

    tr_q = select(TransferRecord.direction, TransferRecord.amount).where(
        TransferRecord.trader_id == trader_id,
        TransferRecord.coin == "USDT",
        TransferRecord.occurred_at_ms > from_ms,
    )
    if to_ms is not None:
        tr_q = tr_q.where(TransferRecord.occurred_at_ms <= to_ms)
    cash = ZERO
    for direction, amount in session.execute(tr_q):
        amt = to_decimal(amount)
        cash += amt if direction == "DEPOSIT" else -amt

    s_rows = settlements if settlements is not None else _load_settlement_rows(session, trader_id)
    adj = wallet_settlement_adjustment(s_rows, from_ms, to_ms)
    return gross + cash + adj


def recompute_wallet_balance(session: Session, trader: Trader) -> Decimal | None:
    """Deterministically project trader.wallet_balance from wallet_anchor across committed ledger facts."""
    anchor = parse_strict_decimal(trader.wallet_anchor)
    if anchor is None or trader.wallet_anchor_at_ms is None:
        return None
    delta = wallet_delta_between(session, trader.id, trader.wallet_anchor_at_ms, None)
    wallet = anchor + delta
    trader.wallet_balance = d_str(wallet) or "0"
    return wallet


def sync_estimated_balance(session: Session, trader: Trader) -> None:
    """Keep trader.estimated_balance aligned as compatibility projection wallet_balance + Σ floating_pnl."""
    wallet = parse_strict_decimal(trader.wallet_balance)
    if wallet is None:
        return
    floating = sum(
        (
            to_decimal(v)
            for v in session.scalars(
                select(Position.unrealized_pnl).where(
                    Position.trader_id == trader.id, Position.closed_at_ms == 0,
                )
            )
        ),
        ZERO,
    )
    trader.estimated_balance = d_str(wallet + floating, 2) or "0"


def round_net_realized_pnl(session: Session, trader_id: str, start_ms: int, end_ms: int | None = None) -> Decimal:
    """Net realized PnL inside a trading round: order gross realized_pnl + wallet settlement adjustments."""
    ord_q = select(OrderRecord.realized_pnl).where(
        OrderRecord.trader_id == trader_id,
        OrderRecord.order_update_time_ms >= start_ms,
    )
    if end_ms is not None:
        ord_q = ord_q.where(OrderRecord.order_update_time_ms <= end_ms)
    gross = sum((to_decimal(v) for v in session.scalars(ord_q)), ZERO)
    s_rows = _load_settlement_rows(session, trader_id)
    adj = wallet_settlement_adjustment(s_rows, start_ms - 1, end_ms)
    return gross + adj


def _settlement_gross_for_volume(
    session: Session,
    position: Position,
    target_volume: Decimal,
    is_all_closed: bool,
) -> tuple[Decimal, int] | None:
    """Match replayed closing fills for this lifecycle against report closedVolume.

    Returns (gross_pnl, effective_at_ms) or None if closing fills aren't aligned yet.
    """
    if is_all_closed and position.fill_pnl is not None:
        pos_vol = to_decimal(position.closed_volume)
        if target_volume <= ZERO or abs(pos_vol - target_volume) <= _VOL_TOL:
            return to_decimal(position.fill_pnl), position.closed_at_ms or position.updated_at_ms

    ops = list(
        session.scalars(
            select(Operation)
            .where(
                Operation.trader_id == position.trader_id,
                Operation.lifecycle_id == position.lifecycle_id,
                Operation.action.in_(("REDUCE", "CLOSE")),
            )
            .order_by(Operation.started_at_ms, Operation.ended_at_ms)
        )
    )
    if not ops:
        if target_volume <= ZERO and is_all_closed and position.fill_pnl is not None:
            return to_decimal(position.fill_pnl), position.closed_at_ms or position.updated_at_ms
        return None

    cum_vol = ZERO
    cum_pnl = ZERO
    last_ts = 0
    matched_gross: Decimal | None = None
    matched_ts: int = 0
    for op in ops:
        parts = json.loads(op.parts_json or "[]")
        for part in parts:
            if part.get("id") is None:
                return None
            qty = to_decimal(part.get("quantity"))
            pnl = to_decimal(part.get("pnl"))
            pt_ts = int(part.get("time") or op.ended_at_ms)
            cum_vol += qty
            cum_pnl += pnl
            last_ts = max(last_ts, pt_ts)
            if target_volume > ZERO and abs(cum_vol - target_volume) <= _VOL_TOL:
                matched_gross = cum_pnl
                matched_ts = last_ts
    fallback_ts = position.closed_at_ms or position.updated_at_ms
    if matched_gross is not None:
        return matched_gross, matched_ts or fallback_ts
    if target_volume <= ZERO and is_all_closed:
        return cum_pnl, last_ts or fallback_ts
    return None


def record_wallet_settlement_for_report(
    session: Session,
    trader_id: str,
    data: dict[str, Any],
    *,
    position: Position | None = None,
    observed_at_ms: int | None = None,
) -> WalletSettlement | None:
    """Persist a WalletSettlement delta for a matching Partially Closed or All Closed report.

    Does NOT modify Position.report_id (reserved exclusively for All Closed confirmation).
    """
    exchange_id = data.get("positionId") or data.get("id")
    status_str = str(data.get("status") or "").strip().lower()
    if not exchange_id or status_str not in ("partially closed", "all closed"):
        return None
    closing_pnl = parse_strict_decimal(data.get("closingPnl"))
    if closing_pnl is None:
        return None
    opened = int(data.get("opened") or 0)
    closed = int(data.get("closed") or data.get("updateTime") or 0)
    symbol = str(data.get("symbol") or "").strip().upper()
    side = str(data.get("side") or "").strip().upper()
    if not symbol or side not in ("LONG", "SHORT") or opened <= 0:
        return None
    ref = f"bn:{exchange_id}:{data.get('index') or '0'}"
    closed_vol = parse_strict_decimal(data.get("closedVolume")) or ZERO
    is_all_closed = status_str == "all closed"

    target = position
    if target is None:
        target = session.scalar(
            select(Position).where(Position.trader_id == trader_id, Position.report_id == ref)
        )
    if target is None:
        candidates = list(
            session.scalars(
                select(Position).where(
                    Position.trader_id == trader_id,
                    Position.symbol == symbol,
                    Position.position_side == side,
                    Position.opened_at_ms >= opened - 1,
                    Position.opened_at_ms <= opened + 1,
                )
            )
        )
        if len(candidates) == 1:
            target = candidates[0]
        elif is_all_closed:
            # Fallback to unique overlapping lifecycle
            overlap = list(
                session.scalars(
                    select(Position).where(
                        Position.trader_id == trader_id,
                        Position.symbol == symbol,
                        Position.position_side == side,
                        Position.opened_at_ms <= (closed or opened) + 1,
                        (Position.closed_at_ms == 0) | (Position.closed_at_ms >= opened - 1),
                    )
                )
            )
            if len(overlap) == 1:
                target = overlap[0]
    if target is None:
        return None

    matched = _settlement_gross_for_volume(session, target, closed_vol, is_all_closed)
    if matched is None:
        return None
    gross_pnl, eff_ms = matched
    obs_ms = observed_at_ms if observed_at_ms is not None else now_ms()
    if closed > 0:
        eff_ms = max(eff_ms, closed)

    # Include closing_pnl so zero-volume-change funding fee updates produce a distinct revision.
    rev_src = f"{ref}|{status_str}|{format(closed_vol.normalize(), 'f')}|{format(closing_pnl.normalize(), 'f')}"
    revision_key = hashlib.sha256(rev_src.encode("utf-8")).hexdigest()[:32]

    stmt = insert_or_ignore(
        session,
        WalletSettlement,
        values={
            "trader_id": trader_id,
            "lifecycle_id": target.lifecycle_id,
            "report_id": ref,
            "observed_at_ms": obs_ms,
            "effective_at_ms": eff_ms,
            "closed_volume": format(closed_vol, "f"),
            "gross_pnl": format(gross_pnl, "f"),
            "net_pnl": format(closing_pnl, "f"),
            "revision_key": revision_key,
        },
        index_elements=["trader_id", "lifecycle_id", "revision_key"],
    ).returning(WalletSettlement.id)
    row_id = session.execute(stmt).scalar_one_or_none()
    if row_id is None:
        return None
    return session.get(WalletSettlement, row_id)


def reconcile_partial_report_settlements(session: Session, trader_id: str) -> int:
    """Retry matching stored Partially Closed / All Closed reports to WalletSettlement rows."""
    payload = PositionReport.payload_json
    rows = session.scalars(
        select(payload).where(
            PositionReport.trader_id == trader_id,
            func.lower(func.json_extract(payload, "$.status")).in_(("partially closed", "all closed")),
        )
    ).all()
    created = 0
    for raw in rows:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if record_wallet_settlement_for_report(session, trader_id, data) is not None:
            created += 1
    return created


def equity_state_from_sync_row(
    session: Session,
    trader: Trader,
    eq_state: SyncState | None,
    *,
    has_positions: bool | None = None,
    at_ms: int | None = None,
    bounds_shift: Decimal | None = None,
) -> TraderEquityState:
    ts = at_ms if at_ms is not None else now_ms()
    pos_max_ms, detail_max_ms, cal_max_ms = freshness_thresholds(
        trader.poll_interval_seconds, trader.equity_interval_seconds,
    )
    pos_fresh = trader.last_position_poll_ms > 0 and (ts - trader.last_position_poll_ms <= pos_max_ms)
    detail_fresh = trader.last_detail_poll_ms > 0 and (ts - trader.last_detail_poll_ms <= detail_max_ms)

    cursor: dict[str, Any] = {}
    if eq_state is not None and eq_state.cursor_json:
        try:
            loaded = json.loads(eq_state.cursor_json)
            if isinstance(loaded, dict):
                cursor = loaded
        except ValueError:
            cursor = {}
    last_cal_ms = eq_state.last_success_ms if (eq_state and eq_state.last_success_ms) else None
    cal_verified = bool(cursor.get("verified", False))
    cal_fresh = last_cal_ms is not None and (ts - last_cal_ms <= cal_max_ms)

    wallet = parse_strict_decimal(trader.wallet_balance)
    if wallet is None:
        wallet = parse_strict_decimal(trader.wallet_anchor)
    lower = parse_strict_decimal(trader.wallet_lower)
    upper = parse_strict_decimal(trader.wallet_upper)
    bounds_at_ms = cursor.get("bounds_at_ms")
    if isinstance(bounds_at_ms, int) and lower is not None and upper is not None:
        shift = (
            bounds_shift
            if bounds_shift is not None
            else wallet_delta_between(session, trader.id, bounds_at_ms, None)
        )
        lower = lower + shift
        upper = upper + shift

    discrepancy = parse_strict_decimal(trader.equity_discrepancy)
    raw_margin = parse_strict_decimal(trader.margin_balance)

    if trader.equity_suspect:
        status: EquityStatus = "suspect"
    elif (
        (wallet is None and raw_margin is None)
        or (trader.last_detail_poll_ms > 0 and not detail_fresh)
        or (has_positions and trader.last_detail_poll_ms > 0 and not pos_fresh)
    ):
        status = "unavailable"
    elif cal_verified and cal_fresh and detail_fresh and (not has_positions or pos_fresh):
        status = "verified"
    else:
        status = "provisional"

    return TraderEquityState(
        status=status,
        wallet_balance=wallet,
        wallet_lower=lower,
        wallet_upper=upper,
        equity_suspect=bool(trader.equity_suspect),
        equity_discrepancy=discrepancy,
        equity_checked_at_ms=last_cal_ms,
        margin_balance_changed_at_ms=trader.margin_balance_changed_at_ms,
        pos_fresh=pos_fresh,
        detail_fresh=detail_fresh,
        cal_fresh=cal_fresh,
    )


def resolve_trader_equity_state(
    session: Session,
    trader: Trader,
    *,
    has_positions: bool | None = None,
    at_ms: int | None = None,
) -> TraderEquityState:
    eq_state = get_sync_state(session, trader.id, "equity", "live")
    return equity_state_from_sync_row(
        session, trader, eq_state, has_positions=has_positions, at_ms=at_ms,
    )


def _signed_position_map(rows: list[Position]) -> dict[tuple[str, str], tuple[Decimal, Decimal]]:
    """Map (symbol, side) -> (quantity, entry_price)."""
    out: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for p in rows:
        qty = to_decimal(p.quantity)
        if qty > ZERO:
            out[(p.symbol, p.position_side)] = (qty, to_decimal(p.entry_price))
    return out


def _recover_entry_from_close(side: str, price: Decimal, qty: Decimal, realized_pnl: Decimal) -> Decimal:
    if qty <= ZERO:
        return price
    # LONG SELL close: pnl = (price - entry) * qty; SHORT BUY close: pnl = (entry - price) * qty
    cand = price - realized_pnl / qty if side == "LONG" else price + realized_pnl / qty
    return cand if cand > ZERO else price


def _apply_order_back(
    inv: dict[tuple[str, str], tuple[Decimal, Decimal]],
    order: OrderRecord,
) -> None:
    """Invert an order fill to reconstruct inventory immediately prior to it (best-effort)."""
    sym = order.symbol
    pos_side = order.position_side
    qty = to_decimal(order.executed_qty)
    price = to_decimal(order.avg_price)
    if qty <= ZERO or price <= ZERO:
        return
    signed_fill = qty if order.side == "BUY" else -qty
    if pos_side == "BOTH":
        # Find any existing side for symbol
        cur_key = next((k for k in inv if k[0] == sym), None)
        cur_qty, cur_entry = inv.get(cur_key, (ZERO, ZERO)) if cur_key else (ZERO, ZERO)
        signed_cur = cur_qty if (cur_key and cur_key[1] == "LONG") else -cur_qty
        signed_prev = signed_cur - signed_fill
        if cur_key:
            del inv[cur_key]
        if signed_prev != ZERO:
            prev_side = "LONG" if signed_prev > ZERO else "SHORT"
            if signed_cur == ZERO or signed_prev * signed_cur < ZERO:
                prev_entry = _recover_entry_from_close(
                    prev_side, price, abs(signed_prev), to_decimal(order.realized_pnl),
                )
            elif abs(signed_prev) > abs(signed_cur):
                # Going backward undid a reduce -> keep entry approximation
                prev_entry = cur_entry if cur_entry > ZERO else price
            else:
                # Going backward undid an add -> solve previous weighted entry
                denom = abs(signed_prev)
                cand = (cur_entry * abs(signed_cur) - price * qty) / denom if denom > ZERO else price
                prev_entry = cand if cand > ZERO else (cur_entry if cur_entry > ZERO else price)
            inv[(sym, prev_side)] = (abs(signed_prev), prev_entry)
    else:
        key = (sym, pos_side)
        cur_qty, cur_entry = inv.get(key, (ZERO, ZERO))
        is_inc = (pos_side == "LONG" and order.side == "BUY") or (pos_side == "SHORT" and order.side == "SELL")
        prev_qty = cur_qty - qty if is_inc else cur_qty + qty
        if prev_qty <= ZERO:
            inv.pop(key, None)
        else:
            if is_inc and cur_qty > ZERO:
                cand = (cur_entry * cur_qty - price * qty) / prev_qty
                prev_entry = cand if cand > ZERO else (cur_entry if cur_entry > ZERO else price)
            elif not is_inc and cur_qty == ZERO:
                prev_entry = _recover_entry_from_close(pos_side, price, qty, to_decimal(order.realized_pnl))
            else:
                prev_entry = cur_entry if cur_entry > ZERO else price
            inv[key] = (prev_qty, prev_entry)


def _apply_order_forward(
    inv: dict[tuple[str, str], tuple[Decimal, Decimal]],
    order: OrderRecord,
) -> None:
    sym = order.symbol
    pos_side = order.position_side
    qty = to_decimal(order.executed_qty)
    price = to_decimal(order.avg_price)
    if qty <= ZERO or price <= ZERO:
        return
    if pos_side == "BOTH":
        signed_fill = qty if order.side == "BUY" else -qty
        cur_key = next((k for k in inv if k[0] == sym), None)
        cur_qty, cur_entry = inv.get(cur_key, (ZERO, ZERO)) if cur_key else (ZERO, ZERO)
        signed_cur = cur_qty if (cur_key and cur_key[1] == "LONG") else -cur_qty
        signed_after = signed_cur + signed_fill
        if cur_key:
            del inv[cur_key]
        if signed_after != ZERO:
            after_side = "LONG" if signed_after > ZERO else "SHORT"
            if signed_cur == ZERO or signed_cur * signed_after < ZERO:
                entry = price
            elif signed_cur * signed_fill > ZERO:
                entry = (cur_entry * abs(signed_cur) + price * qty) / abs(signed_after)
            else:
                entry = cur_entry
            inv[(sym, after_side)] = (abs(signed_after), entry)
    else:
        key = (sym, pos_side)
        cur_qty, cur_entry = inv.get(key, (ZERO, ZERO))
        is_inc = (pos_side == "LONG" and order.side == "BUY") or (pos_side == "SHORT" and order.side == "SELL")
        after_qty = cur_qty + qty if is_inc else cur_qty - qty
        if after_qty <= ZERO:
            inv.pop(key, None)
        else:
            entry = ((cur_entry * cur_qty + price * qty) / after_qty) if (is_inc and cur_qty > ZERO) else (price if is_inc else cur_entry)
            inv[key] = (after_qty, entry)


def build_window_inventory_segments(
    session: Session,
    trader_id: str,
    win_start_ms: int,
    win_end_ms: int,
) -> tuple[list[tuple[int, int, dict[tuple[str, str], tuple[Decimal, Decimal]]]], set[str], bool]:
    """Build piecewise-constant position inventory segments across [win_start_ms, win_end_ms].

    Returns (segments, symbols_held_in_window, is_completely_flat).
    """
    active = list(
        session.scalars(select(Position).where(Position.trader_id == trader_id, Position.closed_at_ms == 0))
    )
    orders_after = list(
        session.scalars(
            select(OrderRecord)
            .where(
                OrderRecord.trader_id == trader_id,
                OrderRecord.order_update_time_ms > win_start_ms,
            )
            .order_by(OrderRecord.order_update_time_ms.desc(), OrderRecord.id.desc())
        )
    )
    # Reconstruct inventory at win_start_ms by walking backwards from current active positions
    inv_start = _signed_position_map(active)
    for order in orders_after:
        _apply_order_back(inv_start, order)

    # Now gather all boundary timestamps inside (win_start_ms, win_end_ms)
    window_orders = sorted(
        (o for o in orders_after if win_start_ms < o.order_update_time_ms <= win_end_ms),
        key=lambda o: (o.order_update_time_ms, o.id),
    )
    transfer_ts = [
        int(t)
        for t in session.scalars(
            select(TransferRecord.occurred_at_ms).where(
                TransferRecord.trader_id == trader_id,
                TransferRecord.coin == "USDT",
                TransferRecord.occurred_at_ms > win_start_ms,
                TransferRecord.occurred_at_ms <= win_end_ms,
            )
        )
    ]
    settlement_ts = [
        int(t)
        for t in session.scalars(
            select(WalletSettlement.effective_at_ms).where(
                WalletSettlement.trader_id == trader_id,
                WalletSettlement.effective_at_ms > win_start_ms,
                WalletSettlement.effective_at_ms <= win_end_ms,
            )
        )
    ]
    # Also ensure we don't miss a position that existed during window even if no orders matched
    overlapping_closed = list(
        session.scalars(
            select(Position).where(
                Position.trader_id == trader_id,
                Position.closed_at_ms > 0,
                Position.opened_at_ms <= win_end_ms,
                Position.closed_at_ms >= win_start_ms,
            )
        )
    )

    cut_points = sorted(
        {win_start_ms, win_end_ms}
        | {o.order_update_time_ms for o in window_orders}
        | set(transfer_ts)
        | set(settlement_ts)
    )
    inv = dict(inv_start)
    ord_idx = 0
    segments: list[tuple[int, int, dict[tuple[str, str], tuple[Decimal, Decimal]]]] = []
    symbols: set[str] = set()
    for i in range(len(cut_points) - 1):
        s_ms, e_ms = cut_points[i], cut_points[i + 1]
        if i > 0:
            while ord_idx < len(window_orders) and window_orders[ord_idx].order_update_time_ms <= s_ms:
                _apply_order_forward(inv, window_orders[ord_idx])
                ord_idx += 1
        snap = dict(inv)
        if snap:
            segments.append((s_ms, e_ms, snap))
            symbols.update(sym for sym, _ in snap)
        else:
            segments.append((s_ms, e_ms, {}))

    any_event_at_end = (
        any(o.order_update_time_ms == win_end_ms for o in window_orders)
        or win_end_ms in transfer_ts
        or win_end_ms in settlement_ts
    )
    if any_event_at_end:
        while ord_idx < len(window_orders) and window_orders[ord_idx].order_update_time_ms <= win_end_ms:
            _apply_order_forward(inv, window_orders[ord_idx])
            ord_idx += 1
        snap = dict(inv)
        segments.append((win_end_ms, win_end_ms, snap))
        if snap:
            symbols.update(sym for sym, _ in snap)

    is_flat = (
        not symbols
        and not active
        and not overlapping_closed
        and not window_orders
        and not transfer_ts
        and not settlement_ts
    )
    return segments, symbols, is_flat


async def fetch_mark_klines_for_window(
    symbols: set[str],
    win_start_ms: int,
    win_end_ms: int,
    binance: ExchangeAdapter,
    market: MarkPriceCache,
    kline_cache: dict[tuple[str, int], tuple[Decimal, Decimal]],
    *,
    proxy_url: str | None = None,
) -> dict[str, list[tuple[int, Decimal, Decimal]]]:
    """Fetch 1m markPriceKlines OUTSIDE DB transactions (max concurrency 2) with minute cache."""
    if not symbols:
        return {}
    start_min = (win_start_ms // _MINUTE_MS) * _MINUTE_MS
    end_min = (win_end_ms // _MINUTE_MS) * _MINUTE_MS
    needed_minutes = list(range(start_min, end_min + _MINUTE_MS, _MINUTE_MS))
    cur_min = (now_ms() // _MINUTE_MS) * _MINUTE_MS
    cutoff_min = cur_min - 2 * 3_600_000
    for k in [k for k in kline_cache if k[1] < cutoff_min]:
        del kline_cache[k]
    sem = asyncio.Semaphore(2)
    out: dict[str, list[tuple[int, Decimal, Decimal]]] = {}

    async def _fetch_sym(sym: str) -> None:
        ephemeral: dict[int, tuple[Decimal, Decimal]] = {}
        missing = [m for m in needed_minutes if (sym, m) not in kline_cache]
        if missing:
            span = (missing[-1] - missing[0]) // _MINUTE_MS + 1
            async with sem:
                bars = await binance.get_mark_price_klines(
                    sym,
                    start_ms=missing[0],
                    end_ms=missing[-1] + _MINUTE_MS - 1,
                    interval="1m",
                    limit=min(span + 2, 100),
                    proxy_url=proxy_url,
                )
            if bars:
                for bar in bars:
                    if not isinstance(bar, (list, tuple)) or len(bar) < 4:
                        continue
                    try:
                        open_ms = int(bar[0]) // _MINUTE_MS * _MINUTE_MS
                        hi = parse_strict_decimal(bar[2])
                        lo = parse_strict_decimal(bar[3])
                    except (ValueError, TypeError):
                        continue
                    if hi is not None and lo is not None and hi > ZERO and lo > ZERO:
                        val = (min(lo, hi), max(lo, hi))
                        if open_ms < cur_min:
                            kline_cache[(sym, open_ms)] = val
                        else:
                            ephemeral[open_ms] = val
        series: list[tuple[int, Decimal, Decimal]] = []
        live_mark = market.get_fresh(sym, max_age_ms=10_000)
        for m in needed_minutes:
            cached = kline_cache.get((sym, m)) or ephemeral.get(m)
            if cached is not None:
                lo, hi = cached
                if m == cur_min and live_mark is not None and live_mark > ZERO:
                    lo = min(lo, live_mark)
                    hi = max(hi, live_mark)
                series.append((m, lo, hi))
            elif m == cur_min and live_mark is not None and live_mark > ZERO:
                series.append((m, live_mark, live_mark))
        if series:
            out[sym] = series

    await asyncio.gather(*(_fetch_sym(s) for s in sorted(symbols)))
    return out


def _segment_upnl_bounds(
    inv: dict[tuple[str, str], tuple[Decimal, Decimal]],
    s_ms: int,
    e_ms: int,
    mark_series: dict[str, list[tuple[int, Decimal, Decimal]]],
) -> tuple[Decimal, Decimal] | None:
    """Compute conservative [U_min, U_max] over [s_ms, e_ms] from 1m mark kline [low, high]."""
    if not inv:
        return ZERO, ZERO
    s_min = (s_ms // _MINUTE_MS) * _MINUTE_MS
    e_min = (e_ms // _MINUTE_MS) * _MINUTE_MS
    u_min = ZERO
    u_max = ZERO
    for (sym, side), (qty, entry) in inv.items():
        if entry <= ZERO or qty <= ZERO:
            continue
        bars = [b for b in mark_series.get(sym, []) if s_min <= b[0] <= e_min]
        if not bars:
            return None
        sym_lo = min(b[1] for b in bars)
        sym_hi = max(b[2] for b in bars)
        if side == "LONG":
            u_min += qty * (sym_lo - entry)
            u_max += qty * (sym_hi - entry)
        else:
            u_min += qty * (entry - sym_hi)
            u_max += qty * (entry - sym_lo)
    return (min(u_min, u_max), max(u_min, u_max))


def apply_margin_balance_observation(
    session: Session,
    trader: Trader,
    *,
    raw_margin_balance: Decimal | None,
    observed_at_ms: int,
    mark_series: dict[str, list[tuple[int, Decimal, Decimal]]],
    current_marks: dict[str, Decimal],
    liquidation_buffer: Decimal | None,
    segments: list[tuple[int, int, dict[tuple[str, str], tuple[Decimal, Decimal]]]] | None = None,
    is_flat_window: bool = False,
    recheck: bool = False,
) -> EquityStatus | None:
    """Apply a raw marginBalance observation from _sync_detail inside an active DB transaction.

    If raw_margin_balance is identical to the previously observed value and an anchor exists,
    do NOT alter wallet_anchor, wallet_balance, margin_balance_changed_at_ms, or calibration age.
    When trader.equity_suspect and recheck=True with unchanged marginBalance, perform a read-only
    compatibility recheck against the latest stored observation and advance next_due_ms.
    """
    if raw_margin_balance is None:
        return None
    prev_raw = parse_strict_decimal(trader.margin_balance)
    has_prior_obs = trader.last_detail_poll_ms > 0 and trader.wallet_anchor is not None
    raw_str = format(raw_margin_balance, "f")

    if has_prior_obs and prev_raw is not None and raw_margin_balance == prev_raw:
        if not (trader.equity_suspect and recheck):
            # Repeated identical marginBalance: leave wallet_anchor, wallet_balance, changed_at, and equity sync_state untouched.
            return None
        current_wallet = recompute_wallet_balance(session, trader)
        sync_estimated_balance(session, trader)
        eq_state = get_sync_state(session, trader.id, "equity", "live")
        eq_cursor = _load_equity_cursor(session, trader.id)
        obs_list = [
            parsed
            for raw_item in eq_cursor.get("obs", [])
            if isinstance(raw_item, dict) and (parsed := CalibrationObservation.from_dict(raw_item)) is not None
        ]
        obs_list.sort(key=lambda o: o.changed_at_ms)
        compatible = False
        chosen_shifted: Interval | None = None
        if obs_list and current_wallet is not None:
            last_obs = obs_list[-1]
            s_rows = _load_settlement_rows(session, trader.id)
            dw = wallet_delta_between(session, trader.id, last_obs.as_of_ms, observed_at_ms, settlements=s_rows)
            widen = drift_widening(last_obs.total_notional, observed_at_ms - last_obs.as_of_ms)
            shifted = shift_intervals(last_obs.intervals, dw, widen=widen)
            tol = calibration_tolerance(last_obs.total_notional)
            if interval_contains(shifted, current_wallet, tol):
                compatible = True
                chosen_shifted = pick_representative_interval(shifted, preferred=current_wallet)
        if compatible:
            trader.equity_suspect = False
            trader.equity_discrepancy = None
            if chosen_shifted is not None:
                trader.wallet_lower = format(chosen_shifted[0], "f")
                trader.wallet_upper = format(chosen_shifted[1], "f")
            recheck_due_ms = observed_at_ms + max(60, trader.equity_interval_seconds) * 1000
            next_cursor = {
                **eq_cursor,
                "mismatch_count": 0,
                "backoff_step": 0,
                "verified": False,
                "bounds_at_ms": observed_at_ms,
            }
            advance_sync_state(
                session, trader.id, "equity", "live",
                cursor=next_cursor, next_due_ms=recheck_due_ms, at_ms=observed_at_ms, bump_revision=False,
            )
            return "provisional"
        next_step = min(int(eq_cursor.get("backoff_step") or 0) + 1, len(RECHECK_BACKOFF_MS))
        idx = min(max(next_step - 1, 0), len(RECHECK_BACKOFF_MS) - 1)
        recheck_due_ms = observed_at_ms + RECHECK_BACKOFF_MS[idx]
        if eq_state is not None:
            eq_state.cursor_json = json.dumps({**eq_cursor, "backoff_step": next_step}, ensure_ascii=False)
            eq_state.next_due_ms = recheck_due_ms
            eq_state.last_attempt_ms = observed_at_ms
        return "suspect"

    prev_changed = trader.margin_balance_changed_at_ms
    trader.margin_balance = raw_str
    trader.margin_balance_changed_at_ms = observed_at_ms
    t = observed_at_ms

    # Record raw balance observation snapshot
    session.execute(
        insert_or_ignore(
            session,
            AccountSnapshot,
            values={
                "trader_id": trader.id,
                "round_start_ms": trader.current_round.started_at_ms if trader.current_round else None,
                "as_of_ms": observed_at_ms,
                "collected_at_ms": now_ms(),
                "balance_at_ms": observed_at_ms,
                "estimated": False,
                "reason": "balance",
                "reference": str(observed_at_ms),
                "data_json": json.dumps({"margin_balance": raw_str, "source": "marginBalance"}, ensure_ascii=False),
            },
            index_elements=["trader_id", "reason", "reference"],
        )
    )

    if segments is None:
        win_start = (
            max(observed_at_ms - WINDOW_LOOKBACK_MS, prev_changed - WINDOW_PREV_BUFFER_MS)
            if prev_changed is not None
            else observed_at_ms - WINDOW_LOOKBACK_MS
        )
        segments, _syms, is_flat_window = build_window_inventory_segments(session, trader.id, win_start, observed_at_ms)

    # Check stream completeness
    orders_complete = is_stream_complete(session, trader.id, "orders", "backfill")
    orders_live = get_sync_state(session, trader.id, "orders", "live")
    transfers_live = get_sync_state(session, trader.id, "transfers", "live")
    streams_complete = bool(
        orders_complete
        and (orders_live is None or orders_live.failure_count == 0)
        and (transfers_live is None or transfers_live.failure_count == 0)
    )

    s_rows = _load_settlement_rows(session, trader.id)
    candidate_ivs: list[Interval] = []
    fallback_point = False
    total_notional = ZERO
    for _s_ms, _e_ms, inv in segments:
        seg_notional = sum(
            (
                qty * (current_marks.get(sym) or entry)
                for (sym, _side), (qty, entry) in inv.items()
                if (current_marks.get(sym) or entry) > ZERO
            ),
            ZERO,
        )
        if seg_notional > total_notional:
            total_notional = seg_notional

    if is_flat_window:
        candidate_ivs = [(raw_margin_balance, raw_margin_balance)]
    else:
        missing_segment = False
        for s_ms, e_ms, inv in segments:
            bounds = _segment_upnl_bounds(inv, s_ms, e_ms, mark_series)
            if bounds is None:
                missing_segment = True
                break
            u_min, u_max = bounds
            dw = wallet_delta_between(session, trader.id, s_ms, t, settlements=s_rows)
            candidate_ivs.append(compute_interval_from_window(raw_margin_balance, u_min, u_max, dw))

        if missing_segment or not candidate_ivs:
            # Fallback B - current_uPnL when mark klines unavailable (always provisional)
            candidate_ivs = []
            fallback_point = True
            active_rows = list(
                session.scalars(select(Position).where(Position.trader_id == trader.id, Position.closed_at_ms == 0))
            )
            cur_upnl = ZERO
            for p in active_rows:
                qty = to_decimal(p.quantity)
                entry = to_decimal(p.entry_price)
                mp = current_marks.get(p.symbol) or to_decimal(p.mark_price)
                if mp > ZERO and entry > ZERO:
                    cur_upnl += qty * (mp - entry) * (1 if p.position_side == "LONG" else -1)
                else:
                    cur_upnl += to_decimal(p.unrealized_pnl)
            est_w = raw_margin_balance - cur_upnl
            candidate_ivs = [(est_w, est_w)]

    candidate_ivs = merge_intervals(candidate_ivs)
    new_obs = CalibrationObservation(
        changed_at_ms=observed_at_ms,
        raw_margin_balance=raw_margin_balance,
        intervals=candidate_ivs,
        as_of_ms=t,
        total_notional=total_notional,
    )

    eq_cursor = _load_equity_cursor(session, trader.id)
    max_obs_age = obs_max_age_ms(trader.equity_interval_seconds)
    prev_obs_list: list[CalibrationObservation] = []
    for raw_item in eq_cursor.get("obs", []):
        if isinstance(raw_item, dict):
            parsed = CalibrationObservation.from_dict(raw_item)
            if parsed is not None and (observed_at_ms - parsed.changed_at_ms <= max_obs_age):
                prev_obs_list.append(parsed)

    delta_w_by_obs_as_of: dict[int, Decimal] = {
        obs.as_of_ms: wallet_delta_between(session, trader.id, obs.as_of_ms, t, settlements=s_rows)
        for obs in prev_obs_list
    }

    current_anchor = parse_strict_decimal(trader.wallet_anchor)
    current_wallet = recompute_wallet_balance(session, trader)
    current_lower = parse_strict_decimal(trader.wallet_lower)
    current_upper = parse_strict_decimal(trader.wallet_upper)
    bounds_at_ms = eq_cursor.get("bounds_at_ms")
    if isinstance(bounds_at_ms, int) and current_lower is not None and current_upper is not None:
        b_shift = wallet_delta_between(session, trader.id, bounds_at_ms, t, settlements=s_rows)
        current_lower += b_shift
        current_upper += b_shift

    decision, new_mismatch = calibrate_wallet(
        current_anchor=current_anchor,
        current_anchor_at_ms=trader.wallet_anchor_at_ms,
        current_wallet=current_wallet,
        current_lower=current_lower,
        current_upper=current_upper,
        new_obs=new_obs,
        recent_obs=prev_obs_list,
        delta_w_by_obs_as_of=delta_w_by_obs_as_of,
        is_flat_window=is_flat_window,
        streams_complete=streams_complete,
        total_notional=total_notional,
        liquidation_buffer=liquidation_buffer,
        prev_backoff_step=int(eq_cursor.get("backoff_step") or 0),
        prev_mismatch_count=int(eq_cursor.get("mismatch_count") or 0),
        now_ms_val=observed_at_ms,
        fallback_point=fallback_point,
        prev_equity_suspect=bool(trader.equity_suspect),
        prev_equity_discrepancy=parse_strict_decimal(trader.equity_discrepancy),
        prev_verified=bool(eq_cursor.get("verified", False)),
        max_obs_age_ms=max_obs_age,
    )

    if decision.anchor_changed and decision.wallet_anchor is not None and decision.wallet_anchor_at_ms is not None:
        trader.wallet_anchor = format(decision.wallet_anchor, "f")
        trader.wallet_anchor_at_ms = decision.wallet_anchor_at_ms
    if decision.wallet_lower is not None:
        trader.wallet_lower = format(decision.wallet_lower, "f")
    if decision.wallet_upper is not None:
        trader.wallet_upper = format(decision.wallet_upper, "f")
    trader.equity_suspect = decision.equity_suspect
    trader.equity_discrepancy = format(decision.equity_discrepancy, "f") if decision.equity_discrepancy is not None else None

    # Recompute deterministic wallet_balance and compatibility estimated_balance
    final_wallet = recompute_wallet_balance(session, trader)
    sync_estimated_balance(session, trader)

    # Persist up to 3 recent independent observations within 60 min (only non-fallback observations for reanchor evidence)
    next_obs = list(prev_obs_list)
    if not fallback_point:
        next_obs = [o for o in next_obs if o.changed_at_ms != new_obs.changed_at_ms]
        next_obs.append(new_obs)
        next_obs.sort(key=lambda o: o.changed_at_ms)
        next_obs = next_obs[-OBS_MAX_COUNT:]

    next_due_ms: int | None = None
    if decision.equity_suspect:
        idx = min(max(decision.next_backoff_step - 1, 0), len(RECHECK_BACKOFF_MS) - 1)
        next_due_ms = observed_at_ms + RECHECK_BACKOFF_MS[idx]
    else:
        next_due_ms = observed_at_ms + max(60, trader.equity_interval_seconds) * 1000

    next_cursor = {
        "obs": [o.to_dict() for o in next_obs],
        "mismatch_count": new_mismatch,
        "backoff_step": decision.next_backoff_step,
        "verified": decision.verified,
        "bounds_at_ms": t,
    }
    advance_sync_state(
        session,
        trader.id,
        "equity",
        "live",
        cursor=next_cursor,
        next_due_ms=next_due_ms,
        at_ms=observed_at_ms,
        bump_revision=decision.anchor_changed,
    )

    session.execute(
        insert_or_ignore(
            session,
            AccountSnapshot,
            values={
                "trader_id": trader.id,
                "round_start_ms": trader.current_round.started_at_ms if trader.current_round else None,
                "as_of_ms": observed_at_ms,
                "collected_at_ms": now_ms(),
                "balance_at_ms": observed_at_ms,
                "estimated": not decision.verified,
                "reason": "calibration",
                "reference": f"cal:{observed_at_ms}",
                "data_json": json.dumps(
                    {
                        "status": decision.status,
                        "reason": decision.reason,
                        "margin_balance": raw_str,
                        "wallet_balance": format(final_wallet, "f") if final_wallet is not None else None,
                        "wallet_lower": trader.wallet_lower,
                        "wallet_upper": trader.wallet_upper,
                        "discrepancy": trader.equity_discrepancy,
                        "fallback_point": fallback_point,
                    },
                    ensure_ascii=False,
                ),
            },
            index_elements=["trader_id", "reason", "reference"],
        )
    )
    return decision.status
