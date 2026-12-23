from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.engine import (
    PositionDelta,
    advance_underwater_state,
    classify_add_behavior,
    compute_mfe_capture_ratio,
)
from ..domain.position_risk import changed_notional
from ..domain.replay import replay_deltas
from ..domain.types import ZERO, EventAction, d_str, ms_to_iso, to_decimal
from ..domain.valuation import percentage
from ..models import (
    AccountSnapshot,
    Operation,
    OrderRecord,
    Position,
    PositionReport,
    Trader,
    TradingRound,
    TransferRecord,
)
from ..storage.dialect import insert_or_ignore
from ..storage.progress import is_stream_complete
from .equity import record_wallet_settlement_for_report
from .position_risk import refresh_transfer_principals

WINDOW_SECONDS = 300
POLL_SNAPSHOT_RETENTION_MS = 30 * 86_400_000


def order_facts(rows: list[OrderRecord]) -> list[dict[str, Any]]:
    return [
        {
            "id": o.id, "symbol": o.symbol, "side": o.side, "position_side": o.position_side,
            "executed_qty": o.executed_qty, "avg_price": o.avg_price, "realized_pnl": o.realized_pnl,
            "order_time_ms": o.order_time_ms, "order_update_time_ms": o.order_update_time_ms,
        }
        for o in rows
    ]


def position_status(p: Position) -> str:
    if not p.closed_at_ms:
        return "OPEN"
    if not p.report_id and not p.source.startswith("binance"):
        return "CLOSED"
    if p.fill_pnl is not None and abs(to_decimal(p.realized_pnl) - to_decimal(p.fill_pnl)) >= Decimal("0.01"):
        return "DISCREPANCY"
    return "CONFIRMED"


def position_metrics(p: Position, floating: Decimal = ZERO) -> dict[str, Any]:
    status = position_status(p)
    confirmed = status in ("CONFIRMED", "DISCREPANCY")
    settled = to_decimal(p.realized_pnl) if confirmed else to_decimal(p.fill_pnl)
    peak = to_decimal(p.mfe_pnl)
    trough = to_decimal(p.mae_pnl)
    return {
        "status": status, "round_start": ms_to_iso(p.round_start_ms),
        "extreme_source": {
            "binance_short": "平仓结果估算",
            "binance_kline": "按成交时序与 K 线估算",
            "binance_kline_approx": "按峰值数量与 K 线粗估",
        }.get(p.source),
        "first_notional": d_str(to_decimal(p.first_qty) * to_decimal(p.first_price), 2) if p.first_qty else None,
        "first_qty": p.first_qty, "first_price": p.first_price,
        "max_open_interest": p.max_open_interest, "peak_notional": p.peak_notional,
        "add_count": p.add_count, "reduce_count": p.reduce_count, "adverse_count": p.adverse_count,
        "last_trade": ms_to_iso(p.last_trade_ms), "fill_pnl": p.fill_pnl,
        "report_pnl": p.realized_pnl if confirmed else None,
        "difference": d_str(settled - to_decimal(p.fill_pnl), 4) if confirmed and p.fill_pnl is not None else None,
        "lifetime_pnl": d_str(settled + floating, 2) if confirmed or p.fill_pnl is not None else None,
        "max_underwater_ms": p.max_underwater_ms, "max_leverage": p.max_leverage,
        "closest_pct": p.closest_pct, "closest_at": ms_to_iso(p.closest_at_ms),
        "giveback": d_str(max(ZERO, peak - settled), 2) if p.closed_at_ms and (confirmed or p.fill_pnl is not None) and peak > ZERO else None,
        "rebound": d_str(max(ZERO, settled - trough), 2) if p.closed_at_ms and (confirmed or p.fill_pnl is not None) and trough < ZERO else None,
    }


_CURRENT_ROUND: Any = object()


def record_snapshot(
    session: Session, trader: Trader, at: int, reason: str, reference: str, data: dict[str, Any],
    *, estimated: bool = True, round_start: Any = _CURRENT_ROUND,
) -> None:
    if round_start is _CURRENT_ROUND:
        round_start = trader.current_round.started_at_ms if trader.current_round else None
    session.execute(insert_or_ignore(session, AccountSnapshot, values={
        "trader_id": trader.id, "round_start_ms": round_start, "as_of_ms": at,
        "collected_at_ms": now_ms(), "balance_at_ms": trader.last_detail_poll_ms,
        "estimated": estimated, "reason": reason, "reference": reference,
        "data_json": json.dumps(data, ensure_ascii=False, default=str),
    }, index_elements=["trader_id", "reason", "reference"]))


def prune_old_poll_snapshots(session: Session, trader_id: str, *, before_ms: int | None = None) -> int:
    """Drop aged periodic poll/balance snapshots outside open rounds; keep fills, transfers, extremes, and risk events."""
    cutoff = (now_ms() - POLL_SNAPSHOT_RETENTION_MS) if before_ms is None else before_ms
    closed_rounds = select(TradingRound.started_at_ms).where(
        TradingRound.trader_id == trader_id,
        TradingRound.closed_at_ms > 0,
    )
    res = session.execute(
        delete(AccountSnapshot).where(
            AccountSnapshot.trader_id == trader_id,
            AccountSnapshot.reason.in_(("poll", "balance", "calibration")),
            AccountSnapshot.as_of_ms < cutoff,
            or_(
                AccountSnapshot.round_start_ms.is_(None),
                AccountSnapshot.round_start_ms.in_(closed_rounds),
            ),
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


def record_extremes(
    p: Position,
    at: int,
    pnl: Decimal,
    notional: Decimal,
    leverage: Decimal | None,
    distance: Decimal | None,
    *,
    entry_notional: Decimal = ZERO,
    initial: bool = False,
) -> bool:
    changed = False
    p.underwater_since_ms, p.profitable_since_ms, p.max_underwater_ms, _ = advance_underwater_state(
        underwater_since_ms=p.underwater_since_ms,
        profitable_since_ms=p.profitable_since_ms,
        max_underwater_ms=p.max_underwater_ms or 0,
        at_ms=at,
        pnl=pnl,
        entry_notional=entry_notional,
        opened_at_ms=p.opened_at_ms,
        initial=initial,
    )
    if notional.quantize(Decimal("0.01")) > to_decimal(p.peak_notional):
        p.peak_notional = d_str(notional, 2) or "0"
        changed = True
    if leverage is not None and leverage.quantize(Decimal("0.0001")) > to_decimal(p.max_leverage):
        p.max_leverage = d_str(leverage, 4)
        changed = True
    if distance is not None and (p.closest_pct is None or distance.quantize(Decimal("0.0001")) < to_decimal(p.closest_pct)):
        p.closest_pct = d_str(distance, 4)
        p.closest_at_ms = at
        changed = True
    return changed


def close_position(p: Position, at: int) -> None:
    if p.underwater_since_ms is not None:
        end_ms = p.profitable_since_ms if p.profitable_since_ms is not None else at
        p.max_underwater_ms = max(p.max_underwater_ms or 0, max(0, end_ms - p.underwater_since_ms))
        p.underwater_since_ms = None
    p.profitable_since_ms = None
    p.closed_at_ms = p.updated_at_ms = at
    p.quantity = p.notional_value = p.unrealized_pnl = p.unrealized_pnl_pct = "0"
    if not p.report_id:
        p.realized_pnl = p.fill_pnl or "0"
        p.source = "replay" if p.fill_pnl is not None else "snapshot"
    p.mfe_capture_ratio = d_str(compute_mfe_capture_ratio(to_decimal(p.realized_pnl), to_decimal(p.mfe_pnl)), 4)


def append_operation(
    position: Position, delta: PositionDelta, at: int, previous: Operation | None, last_transfer: int,
) -> Operation:
    """The first fill anchors the window. Each side of a flip owns only its allocated quantity."""
    qty = abs(delta.qty_after - delta.qty_before)
    changed_amt = changed_notional(delta)
    if delta.order_id is not None or changed_amt is None:
        price = delta.price
        amount = price * qty
    else:
        amount = changed_amt
        price = amount / qty
    side = "BUY" if (delta.qty_after > delta.qty_before) == (delta.side == "LONG") else "SELL"
    realized = delta.fill_pnl
    if realized is None and delta.qty_after < delta.qty_before and delta.entry_price_before:
        realized = (price - delta.entry_price_before) * qty * (1 if delta.side == "LONG" else -1)
    part = {
        "id": delta.order_id, "quantity": d_str(qty), "pnl": d_str(realized), "time": at,
        "qty_after": d_str(delta.qty_after), "entry_after": d_str(delta.entry_price_after),
    }
    if (
        previous and delta.action in (EventAction.ADD, EventAction.REDUCE)
        and previous.lifecycle_id == position.lifecycle_id and previous.action == delta.action
        and previous.ended_at_ms >= last_transfer and previous.ended_at_ms <= at < previous.started_at_ms + WINDOW_SECONDS * 1000
        and to_decimal(previous.qty_after) == delta.qty_before
        and (json.loads(previous.parts_json)[0]["id"] is None) == (delta.order_id is None)
    ):
        op = previous
        op.quote_value = d_str(to_decimal(op.quote_value) + amount) or "0"
        if realized is not None:
            op.realized_pnl = d_str(to_decimal(op.realized_pnl) + realized)
        parts = json.loads(op.parts_json)
    else:
        ref = str(delta.order_id) if delta.order_id is not None else f"{at}:{delta.symbol}"
        op = Operation(
            trader_id=position.trader_id, id=f"{ref}:{delta.side}:{delta.action}",
            lifecycle_id=position.lifecycle_id, round_start_ms=position.round_start_ms,
            symbol=delta.symbol, position_side=delta.side, side=side, action=delta.action.value,
            started_at_ms=at, qty_before=d_str(delta.qty_before), entry_before=d_str(delta.entry_price_before),
            quote_value=d_str(amount), realized_pnl=d_str(realized),
        )
        parts = []
        if delta.action == EventAction.ADD:
            position.add_count = (position.add_count or 0) + 1
        elif delta.action == EventAction.REDUCE:
            position.reduce_count = (position.reduce_count or 0) + 1
    if delta.action == EventAction.ADD:
        old_adverse = bool(parts) and classify_add_behavior(delta.side, to_decimal(op.entry_before), to_decimal(op.avg_price)) == "逆势摊平"
        avg = to_decimal(op.quote_value) / abs(delta.qty_after - to_decimal(op.qty_before))
        adverse = classify_add_behavior(delta.side, to_decimal(op.entry_before), avg) == "逆势摊平"
        position.adverse_count = (position.adverse_count or 0) + int(adverse) - int(old_adverse)
    parts.append(part)
    op.parts_json = json.dumps(parts)
    op.ended_at_ms = at
    op.qty_after = d_str(delta.qty_after) or "0"
    op.entry_after = d_str(delta.entry_price_after)
    op.avg_price = d_str(to_decimal(op.quote_value) / abs(delta.qty_after - to_decimal(op.qty_before))) or "0"
    position.last_trade_ms = at
    if delta.action == EventAction.OPEN:
        position.first_qty = op.qty_after
        position.first_price = op.avg_price
    position.max_open_interest = d_str(max(to_decimal(position.max_open_interest), delta.qty_before, delta.qty_after)) or "0"
    position.peak_notional = d_str(max(to_decimal(position.peak_notional), price * max(delta.qty_before, delta.qty_after)), 2) or "0"
    if delta.order_id is None:
        position.fill_pnl = None
    elif delta.action == EventAction.OPEN or position.fill_pnl is not None:
        position.fill_pnl = d_str(to_decimal(position.fill_pnl) + (realized or ZERO))
    if delta.qty_after < delta.qty_before and not position.report_id:
        volume = to_decimal(position.closed_volume)
        position.avg_close_price = d_str((volume * to_decimal(position.avg_close_price) + amount) / (volume + qty)) or "0"
        position.closed_volume = d_str(volume + qty) or "0"
    return op


def operation_fields(op: Operation, principal: Decimal | None = None) -> dict[str, Any]:
    before, after = to_decimal(op.qty_before), to_decimal(op.qty_after)
    side = "多" if op.position_side == "LONG" else "空"
    label = {"OPEN": "开", "ADD": "加", "REDUCE": "减", "CLOSE": "平"}[op.action] + side
    tag = None
    if op.action == "ADD":
        tag = classify_add_behavior(op.position_side, to_decimal(op.entry_before), to_decimal(op.avg_price))
    elif op.action == "REDUCE" and op.realized_pnl is not None:
        tag = "分批止盈" if to_decimal(op.realized_pnl) > ZERO else "减仓止损" if to_decimal(op.realized_pnl) < ZERO else "减仓"
    parts = json.loads(op.parts_json)
    return {
        "before_entry_notional_pct": d_str(percentage(before * to_decimal(op.entry_before), principal), 2),
        "entry_notional_pct": d_str(percentage(after * to_decimal(op.entry_after), principal), 2),
        "change_notional": d_str(to_decimal(op.quote_value), 2),
        "change_notional_pct": d_str(percentage(to_decimal(op.quote_value), principal), 2),
        "operation_id": op.id, "lifecycle_id": op.lifecycle_id, "round_start": ms_to_iso(op.round_start_ms),
        "symbol": op.symbol, "position_side": op.position_side, "side": op.side, "action": op.action,
        "label": label, "behavior_tag": tag, "started_at": ms_to_iso(op.started_at_ms),
        "ended_at": ms_to_iso(op.ended_at_ms), "qty_before": op.qty_before, "qty_after": op.qty_after,
        "executed_qty": d_str(abs(after - before)), "quantity_pct": d_str(percentage(abs(after - before), before), 2),
        "entry_before": op.entry_before, "entry_after": op.entry_after, "avg_price": op.avg_price,
        "quote_value": op.quote_value, "realized_pnl": op.realized_pnl, "merge_count": len(parts),
        "merge_window_seconds": WINDOW_SECONDS if len(parts) > 1 else None,
        "source": "orders" if all(p["id"] is not None for p in parts) else "snapshot",
        "event_id": op.event_id,
    }


def pending_close(session: Session, position: Position) -> dict[str, Any] | None:
    """Only a unique final report for this opening can close a hidden leg without a fill."""
    payload = PositionReport.payload_json
    bound = select(Position.report_id).where(
        Position.trader_id == position.trader_id, Position.report_id.is_not(None),
    )
    reports = session.scalars(select(payload).where(
        PositionReport.trader_id == position.trader_id,
        PositionReport.source_id.not_in(bound),
        func.json_extract(payload, "$.symbol") == position.symbol,
        func.upper(func.json_extract(payload, "$.side")) == position.position_side,
        func.lower(func.json_extract(payload, "$.status")) == "all closed",
        func.abs(func.json_extract(payload, "$.opened") - position.opened_at_ms) <= 1,
        func.json_extract(payload, "$.closingPnl").is_not(None),
    ).limit(2)).all()
    if len(reports) != 1:
        return None
    report: dict[str, Any] = json.loads(reports[0])
    return report if int(report.get("closed") or 0) >= position.opened_at_ms else None


def reconcile_report(
    session: Session, trader_id: str, data: dict[str, Any], *, closed_through_ms: int | None = None,
) -> tuple[Position | None, bool]:
    """Match by exchange ID or a unique, overlapping lifecycle. Preserve the local identity."""
    exchange_id = data.get("positionId") or data.get("id")
    opened = int(data.get("opened") or 0)
    closed = int(data.get("closed") or data.get("updateTime") or 0)
    symbol = str(data.get("symbol") or "").upper()
    side = str(data.get("side") or "").upper()
    if not exchange_id or not symbol or side not in ("LONG", "SHORT") or opened <= 0:
        return None, False
    ref = f"bn:{exchange_id}:{data.get('index') or '0'}"
    report = session.get(PositionReport, (trader_id, ref))
    raw = json.dumps(data, ensure_ascii=False, default=str, sort_keys=True)
    changed = report is None or report.payload_json != raw
    if changed:
        session.merge(PositionReport(trader_id=trader_id, source_id=ref, observed_at_ms=now_ms(), payload_json=raw))
        session.flush()
    if str(data.get("status")).lower() != "all closed" or closed < opened or data.get("closingPnl") is None:
        if str(data.get("status")).lower() == "partially closed":
            # Track net settlement adjustments without binding Position.report_id (reserved for All Closed).
            record_wallet_settlement_for_report(session, trader_id, data)
        return None, changed
    if closed_through_ms is not None and closed > closed_through_ms:
        return None, changed
    p = session.scalar(select(Position).where(Position.trader_id == trader_id, Position.report_id == ref))
    if p is not None and not changed:
        return p, False
    if p is None:
        candidates = list(session.scalars(select(Position).where(
            Position.trader_id == trader_id, Position.symbol == symbol, Position.position_side == side,
            Position.report_id.is_(None), Position.opened_at_ms <= closed + 1,
            (Position.closed_at_ms == 0) | (Position.closed_at_ms >= opened - 1),
        )))
        matches = [c for c in candidates if abs(c.opened_at_ms - opened) <= 1 or abs(c.closed_at_ms - closed) <= 1]
        if len(matches) == 1:
            p = matches[0]
        elif (len(candidates) == 1 and candidates[0].opened_at_ms < closed
              and (not candidates[0].closed_at_ms or candidates[0].closed_at_ms > opened)):
            p = candidates[0]
        elif candidates:
            return None, changed
        if p is not None and not p.closed_at_ms:
            # Apply only after live reconciliation has consumed the closing fill.
            return None, changed
    if p is None:
        p = Position(trader_id=trader_id, symbol=symbol, position_side=side, lifecycle_id=ref)
        session.add(p)
    p.report_id = ref
    if not (p.source or "").startswith("binance"):
        p.source = "binance"
    p.opened_at_ms, p.closed_at_ms, p.updated_at_ms = opened, closed, closed
    p.realized_pnl = d_str(to_decimal(data["closingPnl"])) or "0"
    p.roi_pct = d_str(to_decimal(data.get("roi")) * 100, 2) or "0"
    p.leverage = str(data.get("leverage") or p.leverage or "1")
    p.isolated = str(data.get("isolated", p.isolated)).lower() in ("true", "isolated", "1")
    p.entry_price = str(data.get("avgCost") or p.entry_price or "0")
    p.avg_close_price = str(data.get("avgClosePrice") or p.avg_close_price or "0")
    p.max_open_interest = str(data.get("maxOpenInterest") or p.max_open_interest or "0")
    p.closed_volume = str(data.get("closedVolume") or p.closed_volume or "0")
    p.mfe_capture_ratio = d_str(compute_mfe_capture_ratio(to_decimal(p.realized_pnl), to_decimal(p.mfe_pnl)), 4)
    session.flush()
    record_wallet_settlement_for_report(session, trader_id, data, position=p)
    return p, True


def reconcile_pending_reports(session: Session, trader: Trader) -> list[Position]:
    """Reconcile ALL unbound All Closed reports with integer closed <= trader.last_position_poll_ms."""
    payload = PositionReport.payload_json
    bound = select(Position.report_id).where(
        Position.trader_id == trader.id, Position.report_id.is_not(None),
    )
    closed = func.coalesce(func.json_extract(payload, "$.closed"), func.json_extract(payload, "$.updateTime"))
    pending = session.scalars(select(payload).where(
        PositionReport.trader_id == trader.id,
        PositionReport.source_id.not_in(bound),
        closed.is_not(None),
        func.typeof(closed) == "integer",
        closed <= trader.last_position_poll_ms,
        func.lower(func.json_extract(payload, "$.status")) == "all closed",
    )).all()
    revised = []
    for raw in pending:
        position, changed = reconcile_report(session, trader.id, json.loads(raw))
        if position is not None and changed:
            revised.append(position)
    return revised


def _recover_closed_trades(
    session: Session, trader: Trader, rows: list[Position], orders: list[OrderRecord],
) -> None:
    """An order-only round trip needs a flat baseline and both ends inside a gap in known positions."""
    complete = is_stream_complete(session, trader.id, "orders")
    windows: dict[str, list[Position]] = defaultdict(list)
    for position in rows:
        windows[position.symbol].append(position)
    gaps: dict[tuple[str, int], list[OrderRecord]] = defaultdict(list)
    for order in orders:
        stamp = order.order_update_time_ms
        if trader.last_position_poll_ms and stamp > trader.last_position_poll_ms:
            continue
        known = windows[order.symbol]
        if any(p.opened_at_ms - 5 <= stamp and (not p.closed_at_ms or stamp <= p.closed_at_ms + 5) for p in known):
            continue
        boundary = max((p.closed_at_ms for p in known if p.closed_at_ms < stamp), default=0)
        if complete or boundary or stamp >= trader.sync_started_at_ms:
            gaps[order.symbol, boundary].append(order)
    for group in gaps.values():
        rejected: set[str] = set()
        changes = replay_deltas({}, None, order_facts(group), rejected)
        if rejected:
            continue
        opened: dict[str, tuple[int, PositionDelta]] = {}
        for at, change in changes:
            if change.action == EventAction.OPEN:
                opened[change.side] = at, change
            elif change.action == EventAction.CLOSE:
                start, first = opened.pop(change.side)
                position = Position(
                    trader_id=trader.id, symbol=change.symbol, position_side=change.side,
                    lifecycle_id=f"lc:{change.symbol}:{change.side}:{start}:{first.order_id}",
                    opened_at_ms=start, closed_at_ms=at, updated_at_ms=at, source="replay",
                    entry_price=d_str(change.entry_price_before), mark_price=d_str(change.price),
                )
                rows.append(position)
                session.add(position)
    session.flush()
    rows.sort(key=lambda p: (p.opened_at_ms, p.id))


def _correct_open_time(
    session: Session, trader: Trader, position: Position, first_fill: int, cycles: dict[int, TradingRound],
) -> None:
    """Move a provisional poll boundary back to its actual first execution, preserving the observed equity."""
    previous = position.opened_at_ms
    if first_fill >= previous:
        return
    position.opened_at_ms = first_fill
    cycle = cycles.get(previous)
    if not cycle or position.round_start_ms != previous or first_fill in cycles:
        return
    if any(first_fill < c.closed_at_ms <= previous for c in cycles.values()):
        return
    if cycle.estimated_at_ms is None and cycle.opening_balance is not None:
        balance = to_decimal(cycle.opening_balance)
        for transfer in session.scalars(select(TransferRecord).where(
            TransferRecord.trader_id == trader.id, TransferRecord.coin == "USDT",
            TransferRecord.trans_type != "LEAD_INVEST", TransferRecord.occurred_at_ms >= first_fill,
            TransferRecord.occurred_at_ms < previous,
        )):
            amount = to_decimal(transfer.amount)
            balance += -amount if transfer.direction == "DEPOSIT" else amount
        cycle.opening_balance = d_str(balance)
    cycle.started_at_ms = first_fill
    cycles[first_fill] = cycles.pop(previous)
    for model in (Position, Operation, AccountSnapshot):
        session.execute(update(model).where(
            model.trader_id == trader.id, model.round_start_ms == previous,
        ).values(round_start_ms=first_fill))
    session.flush()
    if trader.current_round is cycle:
        refresh_transfer_principals(session, trader)


def rebuild_operations(
    session: Session, trader: Trader, *, symbols: set[str] | None = None,
) -> list[tuple[Operation, Position]]:
    """Replay known lifecycles without emitting notifications or inventing fills before coverage."""
    tid = trader.id
    rows = list(session.scalars(select(Position).where(Position.trader_id == tid).order_by(Position.opened_at_ms)))
    order_query = select(OrderRecord).where(OrderRecord.trader_id == tid)
    if trader.last_position_poll_ms > 0:
        order_query = order_query.where(OrderRecord.order_update_time_ms <= trader.last_position_poll_ms)
    if symbols is not None:
        order_query = order_query.where(OrderRecord.symbol.in_(symbols))
    orders = list(session.scalars(order_query.order_by(OrderRecord.order_update_time_ms, OrderRecord.id)))
    _recover_closed_trades(session, trader, rows, orders)
    revised: list[tuple[Operation, Position]] = []
    cycles = {r.started_at_ms: r for r in session.scalars(select(TradingRound).where(TradingRound.trader_id == tid))}
    start = end = 0
    for p in rows:
        if not start or (end and p.opened_at_ms >= end):
            start, end = p.opened_at_ms, p.closed_at_ms
        elif not p.closed_at_ms:
            end = 0
        elif end:
            end = max(end, p.closed_at_ms)
        if trader.current_round and (not p.closed_at_ms or p.closed_at_ms > trader.current_round.started_at_ms):
            start = trader.current_round.started_at_ms
        if not p.round_start_ms:
            p.round_start_ms = start
        if end and p.round_start_ms not in cycles:
            cycles[p.round_start_ms] = TradingRound(trader_id=tid, started_at_ms=p.round_start_ms, closed_at_ms=end)
            session.add(cycles[p.round_start_ms])
        elif end and cycles[p.round_start_ms].closed_at_ms and cycles[p.round_start_ms].opening_balance is None:
            cycles[p.round_start_ms].closed_at_ms = max(cycles[p.round_start_ms].closed_at_ms, end)

    by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fact in order_facts(orders):
        by_symbol[fact["symbol"]].append(fact)
    transfers = list(session.scalars(select(TransferRecord.occurred_at_ms).where(
        TransferRecord.trader_id == tid,
    ).order_by(TransferRecord.occurred_at_ms)))
    previous: dict[str, list[Operation]] = defaultdict(list)
    operations = select(Operation).where(Operation.trader_id == tid)
    if symbols is not None:
        operations = operations.where(Operation.symbol.in_(symbols))
    for op in session.scalars(operations):
        previous[op.lifecycle_id].append(op)

    allocations: dict[int, Decimal] = defaultdict(Decimal)
    last_close: dict[tuple[str, str], int] = {}
    for p in rows:
        if p.symbol not in by_symbol:
            continue
        key = (p.symbol, p.position_side)
        earliest = p.opened_at_ms - 5
        old = previous[p.lifecycle_id]
        if not p.report_id and any(o.action == "OPEN" and operation_fields(o)["source"] == "snapshot" for o in old):
            earliest = max(trader.sync_started_at_ms, last_close.get(key, 0) + 1)
        last_close[key] = p.closed_at_ms
        # A single exchange order can close one lifecycle and open the opposite side.
        fills = []
        for fact in by_symbol[p.symbol]:
            stamp = fact["order_update_time_ms"]
            if fact["position_side"] not in ("BOTH", p.position_side) or stamp < earliest:
                continue
            if p.closed_at_ms and stamp > p.closed_at_ms + 5:
                # A limit order may finish reporting after the exchange closes the position.
                if fact["order_time_ms"] > p.closed_at_ms or not to_decimal(fact["realized_pnl"]):
                    continue
                closing_side = "SELL" if p.position_side == "LONG" else "BUY"
                if fact["side"] != closing_side:
                    continue
            allocated = allocations[fact["id"]]
            if allocated:
                opening = to_decimal(fact["executed_qty"]) - allocated
                if opening <= ZERO:
                    continue
                fact = {**fact, "executed_qty": d_str(opening), "realized_pnl": "0"}
            fills.append(fact)
        if not fills:
            continue
        untrusted: set[str] = set()
        changes = replay_deltas({}, None, fills, untrusted)
        if untrusted:
            continue
        changes = [(at, d) for at, d in changes if d.side == p.position_side]
        if not changes or changes[0][1].action != EventAction.OPEN or changes[-1][1].qty_after != to_decimal(p.quantity):
            continue
        if any(d.action == EventAction.CLOSE for _, d in changes[:-1]):
            continue
        if p.report_id and to_decimal(p.closed_volume) > ZERO:
            volume = sum((d.qty_before - d.qty_after for _, d in changes if d.qty_after < d.qty_before), ZERO)
            if volume != to_decimal(p.closed_volume):
                continue
        if not p.report_id:
            _correct_open_time(session, trader, p, changes[0][0], cycles)
            if p.closed_at_ms:
                p.closed_at_ms = changes[-1][0]
        old_by_id = {op.id: op for op in old}
        p.add_count = p.reduce_count = p.adverse_count = 0
        p.fill_pnl = None
        if not p.report_id:
            p.closed_volume = p.avg_close_price = "0"
        ops: list[Operation] = []
        for at, change in changes:
            if change.order_id is not None:
                allocations[change.order_id] += abs(change.qty_after - change.qty_before)
            index = bisect_right(transfers, at)
            cutoff = transfers[index - 1] if index else 0
            op = append_operation(p, change, at, ops[-1] if ops else None, cutoff)
            if not ops or op is not ops[-1]:
                ops.append(op)
        for op in ops:
            prior = old_by_id.pop(op.id, None)
            if prior is None:
                prior = next((o for o in old_by_id.values() if o.action == op.action and
                              o.qty_before == op.qty_before and o.qty_after == op.qty_after), None)
                if prior is None:
                    prior = next((o for o in old_by_id.values() if o.action == op.action and o.event_id
                                  and o.qty_before == op.qty_before and operation_fields(o)["source"] == "snapshot"), None)
                if prior:
                    del old_by_id[prior.id]
                    op.id = prior.id
            if prior is None:
                session.add(op)
                continue
            op.event_id = prior.event_id
            changed = prior.parts_json != op.parts_json or prior.avg_price != op.avg_price
            if not changed and prior.round_start_ms == op.round_start_ms and prior.entry_after == op.entry_after:
                continue
            stored = session.merge(op)
            if stored.event_id:
                revised.append((stored, p))
        for stale in old_by_id.values():
            session.delete(stale)
        if p.closed_at_ms and not p.report_id:
            p.realized_pnl = p.fill_pnl or "0"
    session.flush()
    return revised
