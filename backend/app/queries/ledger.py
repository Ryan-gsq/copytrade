from __future__ import annotations

import json
from typing import Any

from sqlalchemy import case, false, func, literal, select, text, true, union_all
from sqlalchemy.orm import Session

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
from ..services.ledger import WINDOW_SECONDS, operation_fields
from ..services.position_risk import snapshot_equity
from ..services.presenter import load_transfer_summary_rows, order_to_out, transfer_to_out
from ..storage.projections import active_transfer_contexts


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
    contexts = active_transfer_contexts(session, tid) if cash_ids else {}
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
            items.append({"kind": "cash", "cash": transfer_to_out(tr, contexts.get(tr.id)).model_dump(),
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
