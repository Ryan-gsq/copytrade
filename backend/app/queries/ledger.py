from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from sqlalchemy import case, false, func, literal, select, text, true, union_all
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.analytics import TransferSummaryRow
from ..domain.position_risk import round_capital
from ..domain.types import ZERO, d_str, ms_to_iso, to_decimal
from ..domain.valuation import percentage
from ..models import (
    AccountSnapshot,
    FeedEvent,
    Operation,
    OrderRecord,
    Position,
    Trader,
    TradingRound,
    TransferRecord,
)
from ..services.equity import resolve_trader_equity_state
from ..services.ledger import WINDOW_SECONDS, operation_fields, position_metrics, position_status
from ..services.position_risk import snapshot_equity
from ..services.presenter import load_transfer_summary_rows, order_to_out, transfer_to_out


def matched_order_ids(tid: str) -> Any:
    parts = func.json_each(Operation.parts_json).table_valued("value")
    order_id = func.json_extract(parts.c.value, "$.id")
    return select(order_id).select_from(Operation).join(parts, true()).where(
        Operation.trader_id == tid, order_id.is_not(None),
    )


def ledger_page(
    session: Session, tid: str, *, timeline: bool, lifecycle: str | None, cycle: int | None,
    symbol: str | None, side: str | None, page: int, size: int, operation: str | None = None,
) -> dict[str, Any]:
    trades = select(
        Operation.ended_at_ms.label("at"), literal("trade").label("kind"), Operation.id.label("ref"),
    ).where(Operation.trader_id == tid)
    flows = select(
        TransferRecord.occurred_at_ms.label("at"), literal("cash").label("kind"), TransferRecord.source_id.label("ref"),
    ).where(TransferRecord.trader_id == tid)
    if operation:
        trades = trades.where(Operation.id == operation)
        timeline = False
    if not timeline and not operation:
        trades = trades.where(func.json_extract(Operation.parts_json, "$[0].id").is_not(None))
    if symbol:
        trades = trades.where(Operation.symbol == symbol.upper())
    if side:
        trades = trades.where(Operation.side == side.upper())
    if cycle is not None:
        trades = trades.where(Operation.round_start_ms == cycle)
        period = session.get(TradingRound, (tid, cycle))
        flows = flows.where(TransferRecord.occurred_at_ms >= cycle)
        if period and period.closed_at_ms:
            flows = flows.where(TransferRecord.occurred_at_ms < period.closed_at_ms)
        elif not period:
            flows = flows.where(false())
    if lifecycle:
        trades = trades.where(Operation.lifecycle_id == lifecycle)
        position = session.scalar(select(Position).where(Position.trader_id == tid, Position.lifecycle_id == lifecycle))
        if position is None:
            flows = flows.where(false())
        else:
            flows = flows.where(TransferRecord.occurred_at_ms >= position.opened_at_ms)
            if position.closed_at_ms:
                flows = flows.where(TransferRecord.occurred_at_ms < position.closed_at_ms)
    stream = (union_all(trades, flows) if timeline else trades).subquery()
    total = session.scalar(select(func.count()).select_from(stream)) or 0
    refs = session.execute(select(stream).order_by(
        stream.c.at.desc(), stream.c.kind.desc(), stream.c.ref.desc(),
    ).offset((page - 1) * size).limit(size)).all()
    trade_ids = [r.ref for r in refs if r.kind == "trade"]
    cash_ids = [r.ref for r in refs if r.kind == "cash"]
    ops = {op.id: op for op in session.scalars(select(Operation).where(
        Operation.trader_id == tid, Operation.id.in_(trade_ids),
    ))}
    cash = {t.source_id: t for t in session.scalars(select(TransferRecord).where(
        TransferRecord.trader_id == tid, TransferRecord.source_id.in_(cash_ids),
    ))}
    event_ids = [op.event_id for op in ops.values() if op.event_id]
    event_ids.extend(t.feed_event_id for t in cash.values() if t.feed_event_id)
    context = {ev.id: json.loads(ev.payload_json) for ev in session.scalars(select(FeedEvent).where(
        FeedEvent.trader_id == tid, FeedEvent.id.in_(event_ids),
    ))}
    parts = {op.id: json.loads(op.parts_json) for op in ops.values()}
    ids = {part["id"] for group in parts.values() for part in group if part["id"] is not None}
    orders = {order.id: order_to_out(order).model_dump() for order in session.scalars(
        select(OrderRecord).where(OrderRecord.trader_id == tid, OrderRecord.id.in_(ids))
    )}
    cycle_ids = {op.round_start_ms for op in ops.values() if op.round_start_ms and not op.event_id}
    cycles = {c.started_at_ms: c for c in session.scalars(select(TradingRound).where(
        TradingRound.trader_id == tid, TradingRound.started_at_ms.in_(cycle_ids),
    ))} if cycle_ids else {}
    transfers = load_transfer_summary_rows(session, [tid]).get(tid, []) if cycles else []
    items = []
    for ref in refs:
        if ref.kind == "cash":
            tr = cash[ref.ref]
            items.append({"kind": "cash", "cash": transfer_to_out(tr).model_dump(),
                          "metrics": context.get(tr.feed_event_id or "")})
            continue
        op = ops[ref.ref]
        fills = [
            {**orders[part["id"]], "allocated_qty": part["quantity"], "allocated_pnl": part["pnl"]}
            for part in parts[op.id] if part["id"] in orders
        ]
        metrics = context.get(op.event_id or "")
        period = cycles.get(op.round_start_ms or 0)
        if not metrics and period and period.opening_balance:
            metrics = round_capital(period.started_at_ms, to_decimal(period.opening_balance),
                                    period.estimated_at_ms, transfers, through=op.ended_at_ms).fields()
        principal = to_decimal(metrics.get("round_principal")) if metrics else None
        items.append({"kind": "trade", "trade": operation_fields(op, principal), "fills": fills, "metrics": metrics})
    symbols = list(session.scalars(select(OrderRecord.symbol).where(
        OrderRecord.trader_id == tid,
    ).distinct().order_by(OrderRecord.symbol))) if not timeline and not operation else []
    quantities = []
    if lifecycle and not operation:
        action_order = case((Operation.action == "OPEN", 0), (Operation.action == "CLOSE", 2), else_=1)
        quantities = [[time, qty] for time, qty in session.execute(select(
            Operation.ended_at_ms, Operation.qty_after,
        ).where(Operation.trader_id == tid, Operation.lifecycle_id == lifecycle)
         .order_by(Operation.ended_at_ms, Operation.started_at_ms, action_order, text("rowid")))]
    unmatched = 0
    if not timeline and not operation:
        missing = select(func.count(OrderRecord.id)).where(
            OrderRecord.trader_id == tid, OrderRecord.id.not_in(matched_order_ids(tid)),
        )
        if symbol:
            missing = missing.where(OrderRecord.symbol == symbol.upper())
        if side:
            missing = missing.where(OrderRecord.side == side.upper())
        unmatched = session.scalar(missing) or 0
    return {"items": items, "total": total, "page": page, "page_size": size, "unmatched": unmatched,
            "symbols": symbols, "window_seconds": WINDOW_SECONDS, "quantities": quantities}


def round_history(session: Session, trader: Trader) -> list[dict[str, Any]]:
    tid = trader.id
    transfers = load_transfer_summary_rows(session, [tid]).get(tid, [])
    counts = dict(session.execute(select(Position.round_start_ms, func.count()).where(
        Position.trader_id == tid,
    ).group_by(Position.round_start_ms)).all())
    result = []
    for cycle in session.scalars(select(TradingRound).where(TradingRound.trader_id == tid)
                                 .order_by(TradingRound.started_at_ms.desc())):
        cap = round_capital(cycle.started_at_ms, to_decimal(cycle.opening_balance), cycle.estimated_at_ms,
                            transfers, through=cycle.closed_at_ms - 1 if cycle.closed_at_ms else None)
        equity = snapshot_equity(trader) if not cycle.closed_at_ms else (
            to_decimal(cycle.closing_equity) if cycle.closing_equity is not None else None
        )
        total = cap.profit(equity)
        result.append({
            **cap.fields(), "start_ms": cycle.started_at_ms, "start": ms_to_iso(cycle.started_at_ms),
            "end": ms_to_iso(cycle.closed_at_ms) if cycle.closed_at_ms else None,
            "positions": counts.get(cycle.started_at_ms, 0), "pnl": d_str(total, 2),
            "pnl_pct": d_str(percentage(total, cap.principal), 2) if total is not None else None,
        })
    return result


def snapshot_history(session: Session, tid: str, cycle: int, page: int, size: int) -> dict[str, Any]:
    filters = (AccountSnapshot.trader_id == tid, AccountSnapshot.round_start_ms == cycle)
    total = session.scalar(select(func.count(AccountSnapshot.id)).where(*filters)) or 0
    snapshots = session.scalars(select(AccountSnapshot).where(*filters).order_by(
        AccountSnapshot.as_of_ms.desc(), AccountSnapshot.id.desc(),
    ).offset((page - 1) * size).limit(size))
    items = [{
        "time": ms_to_iso(s.as_of_ms), "collected_at": ms_to_iso(s.collected_at_ms),
        "balance_at": ms_to_iso(s.balance_at_ms) if s.balance_at_ms else None,
        "reason": s.reason, "estimated": s.estimated, "data": json.loads(s.data_json),
    } for s in snapshots]
    effects = dict.fromkeys(("increase", "decrease", "cash"), ZERO)
    first = latest = None
    keys = ("nominal_leverage", "leverage_increase", "leverage_decrease", "leverage_cash")
    columns = [func.json_extract(AccountSnapshot.data_json, f"$.{key}") for key in keys]
    for leverage, increase, decrease, cash in session.execute(select(*columns).where(
        *filters, AccountSnapshot.reason.in_(["poll", "extreme", "DEPOSIT", "WITHDRAW", "OPEN", "ADD", "REDUCE", "CLOSE"]),
    ).order_by(AccountSnapshot.as_of_ms, AccountSnapshot.id)):
        if leverage is None:
            continue
        latest = to_decimal(leverage)
        if first is None:
            first = latest
            continue
        effects["increase"] += to_decimal(increase)
        effects["decrease"] += to_decimal(decrease)
        effects["cash"] += to_decimal(cash)
    impact = None
    if first is not None and latest is not None:
        effects["market_and_other"] = latest - first - sum(effects.values(), ZERO)
        effects.update(first=first, latest=latest)
        impact = {k: d_str(v, 2) for k, v in effects.items()}
    return {"items": items, "total": total, "impact": impact}


def _downsample_keep(
    points: list[dict[str, Any]],
    max_points: int,
    keep_fn: Callable[[dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    n = len(points)
    if n <= max_points:
        return points
    kept = {0, n - 1}
    for i, pt in enumerate(points):
        if keep_fn(pt):
            kept.add(i)
    budget = max_points - len(kept)
    if budget > 0:
        candidates = [i for i in range(n) if i not in kept]
        if len(candidates) <= budget:
            kept.update(candidates)
        else:
            step = (len(candidates) - 1) / max(1, budget - 1) if budget > 1 else 0
            for j in range(budget):
                kept.add(candidates[round(j * step)])
    return [points[i] for i in sorted(kept)]


def _sparkline(series: list[dict[str, Any]], max_points: int = 32) -> list[float]:
    if not series:
        return []
    n = len(series)
    if n <= max_points:
        indices = list(range(n))
    else:
        step = (n - 1) / (max_points - 1)
        indices = sorted({round(i * step) for i in range(max_points)})
    return [round(float(to_decimal(series[i]["total_pnl"])), 2) for i in indices]


def _transfer_dict(tr: TransferRecord) -> dict[str, Any]:
    try:
        tags = json.loads(tr.context_tags_json) if tr.context_tags_json else []
    except ValueError:
        tags = []
    return {
        "source_id": tr.source_id,
        "occurred_at_ms": tr.occurred_at_ms,
        "occurred_at": ms_to_iso(tr.occurred_at_ms),
        "direction": tr.direction,
        "amount": tr.amount,
        "coin": tr.coin,
        "feed_event_id": tr.feed_event_id,
        "principal_before": tr.principal_before,
        "principal_ratio_pct": d_str(percentage(to_decimal(tr.amount), to_decimal(tr.principal_before)), 2),
        "in_position_flag": bool(tr.in_position_flag),
        "floating_pnl_at_time": tr.floating_pnl_at_time,
        "context_tags": [str(x) for x in tags] if isinstance(tags, list) else [],
    }


def operations_funds_overview(
    session: Session, trader: Trader, *, cycle: int | None = None,
) -> dict[str, Any]:
    """Aggregated account equity series + lifecycle-grouped positions & operations for a round (constant SQL count)."""
    tid = trader.id
    if cycle is not None:
        round_row = session.get(TradingRound, (tid, cycle))
    else:
        round_row = session.scalar(
            select(TradingRound)
            .where(TradingRound.trader_id == tid)
            .order_by(TradingRound.started_at_ms.desc())
            .limit(1)
        )
    if round_row is None:
        return {"round": None, "account_series": [], "transfers": [], "positions": []}

    r_start = round_row.started_at_ms
    r_end = round_row.closed_at_ms or 0
    is_round_open = r_end == 0

    tr_filters = [TransferRecord.trader_id == tid, TransferRecord.occurred_at_ms >= r_start]
    if not is_round_open:
        upper_ms = (
            max(r_end - 1, round_row.estimated_at_ms)
            if round_row.estimated_at_ms is not None and round_row.estimated_at_ms >= r_end
            else r_end - 1
        )
        tr_filters.append(TransferRecord.occurred_at_ms <= upper_ms)
    queried_transfers = list(
        session.scalars(
            select(TransferRecord)
            .where(*tr_filters)
            .order_by(TransferRecord.occurred_at_ms.asc(), TransferRecord.id.asc())
        ).all()
    )
    round_transfers = (
        queried_transfers
        if is_round_open
        else [r for r in queried_transfers if r.occurred_at_ms < r_end]
    )
    transfer_summary_rows = [
        TransferSummaryRow(
            occurred_at_ms=r.occurred_at_ms,
            direction=r.direction,
            trans_type=r.trans_type,
            amount=to_decimal(r.amount),
            coin=r.coin,
            floating_pnl=to_decimal(r.floating_pnl_at_time) if r.floating_pnl_at_time is not None else None,
            in_position=bool(r.in_position_flag),
        )
        for r in queried_transfers
    ]
    tr_by_ref = {r.source_id: r for r in round_transfers}

    snapshots = list(
        session.scalars(
            select(AccountSnapshot)
            .where(
                AccountSnapshot.trader_id == tid,
                AccountSnapshot.round_start_ms == r_start,
                AccountSnapshot.reason.notin_(("balance", "calibration")),
            )
            .order_by(AccountSnapshot.as_of_ms.asc(), AccountSnapshot.id.asc())
        ).all()
    )
    positions = list(
        session.scalars(
            select(Position)
            .where(Position.trader_id == tid, Position.round_start_ms == r_start)
            .order_by(
                case((Position.closed_at_ms == 0, 0), else_=1),
                Position.opened_at_ms.desc(),
                Position.id.desc(),
            )
        ).all()
    )
    lifecycle_ids = [p.lifecycle_id for p in positions]
    ops_by_life: dict[str, list[Operation]] = defaultdict(list)
    event_ids: set[str] = {tr.feed_event_id for tr in round_transfers if tr.feed_event_id}
    order_ids: set[int] = set()
    parts_by_op: dict[str, list[dict[str, Any]]] = {}

    if lifecycle_ids:
        action_order = case((Operation.action == "OPEN", 0), (Operation.action == "CLOSE", 2), else_=1)
        all_ops = list(
            session.scalars(
                select(Operation)
                .where(Operation.trader_id == tid, Operation.lifecycle_id.in_(lifecycle_ids))
                .order_by(Operation.ended_at_ms.asc(), Operation.started_at_ms.asc(), action_order, text("rowid"))
            ).all()
        )
        for op in all_ops:
            ops_by_life[op.lifecycle_id].append(op)
            if op.event_id:
                event_ids.add(op.event_id)
            parsed_parts = json.loads(op.parts_json or "[]")
            parts_by_op[op.id] = parsed_parts
            for part in parsed_parts:
                pid = part.get("id")
                if pid is not None:
                    order_ids.add(int(pid))

    context: dict[str, dict[str, Any]] = {}
    if event_ids:
        context = {
            ev.id: json.loads(ev.payload_json)
            for ev in session.scalars(
                select(FeedEvent).where(FeedEvent.trader_id == tid, FeedEvent.id.in_(event_ids))
            ).all()
        }
    orders: dict[int, dict[str, Any]] = {}
    if order_ids:
        orders = {
            o.id: order_to_out(o).model_dump()
            for o in session.scalars(
                select(OrderRecord).where(OrderRecord.trader_id == tid, OrderRecord.id.in_(order_ids))
            ).all()
        }

    open_positions = [p for p in positions if p.closed_at_ms == 0]
    eq_state = resolve_trader_equity_state(session, trader, has_positions=bool(open_positions))
    cap = round_capital(
        r_start,
        to_decimal(round_row.opening_balance),
        round_row.estimated_at_ms,
        transfer_summary_rows,
        through=r_end - 1 if not is_round_open else None,
    )
    live_equity = snapshot_equity(trader)
    live_floating = sum((to_decimal(p.unrealized_pnl) for p in open_positions), ZERO)
    live_wallet = eq_state.wallet_balance if eq_state.wallet_balance is not None else (
        to_decimal(trader.wallet_balance) if trader.wallet_balance is not None else (
            live_equity - live_floating if live_equity is not None else None
        )
    )
    round_equity = live_equity if is_round_open else (
        to_decimal(round_row.closing_equity) if round_row.closing_equity is not None else None
    )
    total_pnl = cap.profit(round_equity)

    round_out: dict[str, Any] = {
        **cap.fields(),
        "start_ms": r_start,
        "start": ms_to_iso(r_start),
        "end_ms": r_end if not is_round_open else None,
        "end": ms_to_iso(r_end) if not is_round_open else None,
        "pnl": d_str(total_pnl, 2),
        "pnl_pct": d_str(percentage(total_pnl, cap.principal), 2) if total_pnl is not None else None,
        "estimated_balance": d_str(round_equity, 2),
        "wallet_balance": d_str(live_wallet, 2) if is_round_open else None,
        "equity_status": eq_state.status,
        "equity_discrepancy": d_str(eq_state.equity_discrepancy, 2) if eq_state.equity_discrepancy is not None else None,
        "positions_count": len(positions),
    }

    # Build account series + index snapshot position entries by lifecycle_id in a single pass.
    account_series: list[dict[str, Any]] = []
    pos_snaps_by_life: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for snap in snapshots:
        try:
            data = json.loads(snap.data_json)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for pos_entry in data.get("positions") or []:
            if isinstance(pos_entry, dict) and pos_entry.get("lifecycle_id"):
                pos_snaps_by_life[str(pos_entry["lifecycle_id"])].append((snap.as_of_ms, pos_entry))
        if data.get("estimated_balance") is None:
            continue
        eq_val = to_decimal(data.get("estimated_balance"))
        fl_val = to_decimal(data["floating_pnl"]) if data.get("floating_pnl") is not None else None
        if data.get("wallet_balance") is not None:
            w_val: Decimal | None = to_decimal(data["wallet_balance"])
        elif fl_val is not None:
            w_val = eq_val - fl_val
        else:
            w_val = None
        change_str: str | None = None
        if snap.reason in ("DEPOSIT", "WITHDRAW"):
            tr = tr_by_ref.get(snap.reference)
            if tr is not None:
                amt = to_decimal(tr.amount)
                change_str = d_str(amt if tr.direction == "DEPOSIT" else -amt, 2)
            elif data.get("change") is not None:
                change_str = d_str(to_decimal(data["change"]), 2)
        account_series.append({
            "time_ms": snap.as_of_ms,
            "time": ms_to_iso(snap.as_of_ms),
            "equity": d_str(eq_val, 2),
            "wallet": d_str(w_val, 2),
            "floating": d_str(fl_val, 2),
            "reason": snap.reason,
            "change": change_str,
        })

    if is_round_open and live_equity is not None:
        live_ts = max(trader.last_position_poll_ms, trader.last_detail_poll_ms) or now_ms()
        last_ts = account_series[-1]["time_ms"] if account_series else 0
        if not account_series or live_ts > last_ts:
            fl_live = live_equity - live_wallet if live_wallet is not None else None
            account_series.append({
                "time_ms": live_ts,
                "time": ms_to_iso(live_ts),
                "equity": d_str(live_equity, 2),
                "wallet": d_str(live_wallet, 2),
                "floating": d_str(fl_live, 2),
                "reason": "live",
                "change": None,
            })

    account_series = _downsample_keep(
        account_series, 400, lambda pt: pt["reason"] not in ("poll", "balance"),
    )

    # Build per-lifecycle position entries.
    opening_bal = to_decimal(round_row.opening_balance) if round_row.opening_balance is not None else None
    positions_out: list[dict[str, Any]] = []
    for p in positions:
        lid = p.lifecycle_id
        is_open = p.closed_at_ms == 0
        status = position_status(p)
        confirmed = status in ("CONFIRMED", "DISCREPANCY")
        p_ops = ops_by_life.get(lid, [])

        cum_realized = ZERO
        op_times: list[int] = []
        op_cum_realized: list[Decimal] = []
        op_items: list[dict[str, Any]] = []
        series_map: dict[int, dict[str, Any]] = {}
        side_sign = Decimal(1) if p.position_side == "LONG" else Decimal(-1)

        for op in p_ops:
            metrics = context.get(op.event_id or "")
            if not metrics and opening_bal is not None:
                metrics = round_capital(
                    r_start, opening_bal, round_row.estimated_at_ms,
                    transfer_summary_rows, through=op.ended_at_ms,
                ).fields()
            principal = to_decimal(metrics["round_principal"]) if (metrics and metrics.get("round_principal") is not None) else None

            trade = operation_fields(op, principal)
            before = to_decimal(op.qty_before)
            after = to_decimal(op.qty_after)
            op_pnl = to_decimal(op.realized_pnl) if op.realized_pnl is not None else None
            if op_pnl is not None:
                cum_realized += op_pnl
            qty_change_pct = d_str(percentage(after - before, before), 2) if before > ZERO else None
            realized_pnl_pct = (
                d_str(percentage(op_pnl, principal), 2)
                if (op_pnl is not None and principal is not None and principal > ZERO)
                else None
            )
            if after > ZERO and op.entry_after is not None:
                floating_at_op = (to_decimal(op.avg_price) - to_decimal(op.entry_after)) * after * side_sign
            else:
                floating_at_op = ZERO
            pos_pnl_at_op = cum_realized + floating_at_op

            trade.update({
                "ended_at_ms": op.ended_at_ms,
                "qty_change_pct": qty_change_pct,
                "realized_pnl_pct": realized_pnl_pct,
                "cumulative_realized_pnl": d_str(cum_realized, 2),
                "position_pnl_at_op": d_str(pos_pnl_at_op, 2),
            })
            fills = [
                {**orders[int(part["id"])], "allocated_qty": part["quantity"], "allocated_pnl": part["pnl"]}
                for part in parts_by_op.get(op.id, [])
                if part.get("id") is not None and int(part["id"]) in orders
            ]
            op_items.append({"trade": trade, "metrics": metrics, "fills": fills})

            op_times.append(op.ended_at_ms)
            op_cum_realized.append(cum_realized)
            series_map[op.ended_at_ms] = {
                "time_ms": op.ended_at_ms,
                "time": ms_to_iso(op.ended_at_ms),
                "total_pnl": d_str(pos_pnl_at_op, 2),
                "realized": d_str(cum_realized, 2),
                "floating": d_str(floating_at_op, 2),
                "qty": op.qty_after,
                "mark": op.avg_price,
                "is_op": True,
            }

        for snap_ms, entry in pos_snaps_by_life.get(lid, []):
            if snap_ms in series_map:
                continue
            idx = bisect_right(op_times, snap_ms) - 1
            r_at_snap = op_cum_realized[idx] if idx >= 0 else ZERO
            fl_at_snap = to_decimal(entry.get("floating"))
            series_map[snap_ms] = {
                "time_ms": snap_ms,
                "time": ms_to_iso(snap_ms),
                "total_pnl": d_str(r_at_snap + fl_at_snap, 2),
                "realized": d_str(r_at_snap, 2),
                "floating": d_str(fl_at_snap, 2),
                "qty": str(entry.get("quantity") or "0"),
                "mark": str(entry.get("mark") or "0"),
                "is_op": False,
            }

        floating_dec = to_decimal(p.unrealized_pnl) if is_open else ZERO
        p_metrics = position_metrics(p, floating_dec)
        realized_dec = (
            to_decimal(p.realized_pnl) if confirmed
            else (to_decimal(p.fill_pnl) if p.fill_pnl is not None else cum_realized)
        )
        total_dec = to_decimal(p_metrics["lifetime_pnl"]) if p_metrics["lifetime_pnl"] is not None else (realized_dec + floating_dec)

        if is_open:
            live_pos_ts = max(p.updated_at_ms, max(series_map, default=0))
            if not series_map or p.updated_at_ms > max(series_map):
                series_map[live_pos_ts] = {
                    "time_ms": live_pos_ts,
                    "time": ms_to_iso(live_pos_ts),
                    "total_pnl": d_str(total_dec, 2),
                    "realized": d_str(realized_dec, 2),
                    "floating": d_str(floating_dec, 2),
                    "qty": p.quantity,
                    "mark": p.mark_price,
                    "is_op": False,
                }
        elif p.closed_at_ms > 0:
            end_ms = max(p.closed_at_ms, max(series_map, default=0))
            settled_pt = {
                "time_ms": end_ms,
                "time": ms_to_iso(end_ms),
                "total_pnl": d_str(total_dec, 2),
                "realized": d_str(realized_dec, 2),
                "floating": "0",
                "qty": "0",
                "mark": p.avg_close_price,
                "is_op": False,
            }
            existing_end = series_map.get(end_ms)
            if existing_end is None:
                series_map[end_ms] = settled_pt
            elif (
                to_decimal(existing_end["total_pnl"]) != to_decimal(settled_pt["total_pnl"])
                or to_decimal(existing_end["realized"]) != to_decimal(settled_pt["realized"])
            ):
                # Keep CLOSE op point at its exact ended_at_ms for hover/click linking.
                if existing_end.get("is_op"):
                    settled_pt["time_ms"] = end_ms + 1
                    settled_pt["time"] = ms_to_iso(end_ms + 1)
                    series_map[end_ms + 1] = settled_pt
                else:
                    series_map[end_ms] = settled_pt

        series_sorted = [series_map[k] for k in sorted(series_map)]
        series_sampled = _downsample_keep(series_sorted, 200, lambda pt: bool(pt.get("is_op")))
        spark = _sparkline(series_sampled, max_points=32)
        series_out = [{k: v for k, v in pt.items() if k != "is_op"} for pt in series_sampled]

        positions_out.append({
            "lifecycle_id": lid,
            "symbol": p.symbol,
            "position_side": p.position_side,
            "status": status,
            "is_open": is_open,
            "opened_at_ms": p.opened_at_ms,
            "opened_at": ms_to_iso(p.opened_at_ms),
            "closed_at_ms": p.closed_at_ms if not is_open else None,
            "closed_at": ms_to_iso(p.closed_at_ms) if not is_open else None,
            "operation_count": len(op_items),
            "avg_cost": p.entry_price,
            "avg_close_price": p.avg_close_price if not is_open else None,
            "quantity": p.quantity,
            "realized_pnl": d_str(realized_dec, 2),
            "floating_pnl": d_str(floating_dec, 2),
            "total_pnl": d_str(total_dec, 2),
            "difference": p_metrics["difference"],
            "sparkline": spark,
            "series": series_out,
            "operations": op_items,
        })

    return {
        "round": round_out,
        "account_series": account_series,
        "transfers": [_transfer_dict(tr) for tr in round_transfers],
        "positions": positions_out,
    }
