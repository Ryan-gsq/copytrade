from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.equity import SettlementRow, parse_strict_decimal, wallet_settlement_adjustment
from ..domain.types import ZERO, to_decimal
from ..models import (
    FeedEvent,
    OrderRecord,
    Position,
    RiskRule,
    RiskState,
    SyncState,
    Trader,
    TransferRecord,
    WalletSettlement,
)
from ..schemas import TraderSummaryOut, TransfersPageOut
from ..services.equity import equity_state_from_sync_row
from ..services.presenter import build_trader_summary, load_transfer_summary_rows, transfer_to_out


def list_trader_summaries(session: Session, *, sort: str = "risk") -> list[TraderSummaryOut]:
    """Load all watchlist trader summaries in constant 7 SELECTs (up to 10 with calibrated wallet bounds)."""
    traders = list(session.scalars(select(Trader)).all())
    if not traders:
        return []
    tids = [t.id for t in traders]

    pos_by_trader: dict[str, list[Position]] = defaultdict(list)
    for pos in session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id.in_(tids))).all():
        pos_by_trader[pos.trader_id].append(pos)

    tr_by_trader = load_transfer_summary_rows(session, tids)

    rn = (
        func.row_number()
        .over(
            partition_by=FeedEvent.trader_id,
            order_by=(FeedEvent.occurred_at_ms.desc(), FeedEvent.seq.desc()),
        )
        .label("rn")
    )
    latest_sub = select(FeedEvent.seq, rn).where(FeedEvent.trader_id.in_(tids)).subquery()
    latest_by_trader: dict[str, FeedEvent] = {
        ev.trader_id: ev
        for ev in session.scalars(select(FeedEvent).join(latest_sub, FeedEvent.seq == latest_sub.c.seq).where(latest_sub.c.rn == 1)).all()
    }

    global_rules: dict[str, RiskRule] = {}
    override_rules: dict[str, dict[str, RiskRule]] = defaultdict(dict)
    for rule in session.scalars(select(RiskRule).where(or_(RiskRule.trader_id.is_(None), RiskRule.trader_id.in_(tids)))).all():
        if rule.trader_id is None:
            global_rules[rule.metric] = rule
        else:
            override_rules[rule.trader_id][rule.metric] = rule

    triggered_rules: dict[str, set[str]] = defaultdict(set)
    for tid, rule_id in session.execute(
        select(RiskState.trader_id, RiskState.rule_id).where(
            RiskState.trader_id.in_(tids),
            RiskState.triggered.is_(True),
        )
    ).all():
        triggered_rules[tid].add(rule_id)

    eq_states: dict[str, SyncState] = {
        st.trader_id: st
        for st in session.scalars(
            select(SyncState).where(
                SyncState.trader_id.in_(tids),
                SyncState.stream == "equity",
                SyncState.lane == "live",
            )
        ).all()
    }
    ts = now_ms()
    bounds_map: dict[str, int] = {}
    for t in traders:
        st = eq_states.get(t.id)
        if st is None or not st.cursor_json:
            continue
        if parse_strict_decimal(t.wallet_lower) is None or parse_strict_decimal(t.wallet_upper) is None:
            continue
        try:
            loaded = json.loads(st.cursor_json)
        except ValueError:
            continue
        if isinstance(loaded, dict) and isinstance(loaded.get("bounds_at_ms"), int):
            bounds_map[t.id] = loaded["bounds_at_ms"]

    shifts: dict[str, Decimal] = {}
    if bounds_map:
        min_bounds = min(bounds_map.values())
        b_tids = list(bounds_map.keys())
        shifts = {tid: ZERO for tid in b_tids}
        for tid, ut, pnl in session.execute(
            select(OrderRecord.trader_id, OrderRecord.order_update_time_ms, OrderRecord.realized_pnl).where(
                OrderRecord.trader_id.in_(b_tids),
                OrderRecord.order_update_time_ms > min_bounds,
            )
        ):
            if ut > bounds_map[tid]:
                shifts[tid] += to_decimal(pnl)
        for tid, occ, direction, amount in session.execute(
            select(
                TransferRecord.trader_id,
                TransferRecord.occurred_at_ms,
                TransferRecord.direction,
                TransferRecord.amount,
            ).where(
                TransferRecord.trader_id.in_(b_tids),
                TransferRecord.coin == "USDT",
                TransferRecord.occurred_at_ms > min_bounds,
            )
        ):
            if occ > bounds_map[tid]:
                amt = to_decimal(amount)
                shifts[tid] += amt if direction == "DEPOSIT" else -amt
        s_by_trader: dict[str, list[SettlementRow]] = defaultdict(list)
        for r in session.scalars(
            select(WalletSettlement)
            .where(WalletSettlement.trader_id.in_(b_tids))
            .order_by(WalletSettlement.effective_at_ms, WalletSettlement.id)
        ):
            s_by_trader[r.trader_id].append(
                SettlementRow(r.id, r.lifecycle_id, r.effective_at_ms, to_decimal(r.gross_pnl), to_decimal(r.net_pnl))
            )
        for tid, rows in s_by_trader.items():
            shifts[tid] += wallet_settlement_adjustment(rows, bounds_map[tid], None)

    summaries: list[TraderSummaryOut] = []
    for t in traders:
        merged = {**global_rules, **override_rules.get(t.id, {})}
        enabled_ids = {r.id for r in merged.values() if r.enabled}
        has_risk = bool(triggered_rules.get(t.id, set()) & enabled_ids)
        trader_positions = pos_by_trader.get(t.id, [])
        eq_state = equity_state_from_sync_row(
            session,
            t,
            eq_states.get(t.id),
            has_positions=bool(trader_positions),
            at_ms=ts,
            bounds_shift=shifts.get(t.id) if t.id in bounds_map else None,
        )
        summaries.append(
            build_trader_summary(
                t,
                positions=trader_positions,
                transfer_rows=tr_by_trader.get(t.id, []),
                latest_ev=latest_by_trader.get(t.id),
                has_active_risk=has_risk,
                equity_state=eq_state,
            )
        )

    if sort == "pnl":
        summaries.sort(key=lambda s: to_decimal(s.floating_pnl), reverse=True)
    elif sort == "leverage":
        summaries.sort(key=lambda s: to_decimal(s.nominal_leverage), reverse=True)
    elif sort == "recent":
        summaries.sort(key=lambda s: s.last_event_at or "", reverse=True)
    elif sort == "pnl30":
        summaries.sort(key=lambda s: to_decimal(s.pnl_30d), reverse=True)
    else:
        status_rank = {"stale": 0, "syncing": 1, "healthy": 2, "paused": 3}
        summaries.sort(
            key=lambda s: (
                0 if s.has_active_risk else 1,
                status_rank.get(s.sync_status, 9),
                0 if s.priority == "S" else 1,
                -(float(to_decimal(s.in_position_deposit_ratio_pct))),
            )
        )
    return summaries


def get_transfers_with_context(
    session: Session,
    trader_id: str,
    *,
    direction: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> TransfersPageOut:
    """Return paginated transfers directly from `transfer_records`."""
    stmt = select(TransferRecord).where(TransferRecord.trader_id == trader_id)
    count_stmt = select(func.count(TransferRecord.id)).where(TransferRecord.trader_id == trader_id)
    if direction and direction.upper() in ("DEPOSIT", "WITHDRAW"):
        d_up = direction.upper()
        stmt = stmt.where(TransferRecord.direction == d_up)
        count_stmt = count_stmt.where(TransferRecord.direction == d_up)
    total = session.scalar(count_stmt) or 0
    rows = list(
        session.scalars(
            stmt.order_by(TransferRecord.occurred_at_ms.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return TransfersPageOut(
        items=[transfer_to_out(tr) for tr in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
