from __future__ import annotations

from collections import defaultdict

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..domain.analytics import TransferSummaryRow
from ..domain.types import to_decimal
from ..models import (
    ActivePosition,
    FeedEvent,
    ProjectionHead,
    RiskRule,
    RiskState,
    Trader,
    TransferContextProjection,
    TransferRecord,
)
from ..schemas import TraderSummaryOut, TransfersPageOut
from ..services.presenter import build_trader_summary, transfer_to_out


def list_trader_summaries(session: Session, *, sort: str = "risk") -> list[TraderSummaryOut]:
    """Load all watchlist trader summaries in a constant 6 SELECT statements (eliminates 1+6N)."""
    traders = list(session.scalars(select(Trader)).all())
    if not traders:
        return []
    tids = [t.id for t in traders]

    pos_by_trader: dict[str, list[ActivePosition]] = defaultdict(list)
    for pos in session.scalars(select(ActivePosition).where(ActivePosition.trader_id.in_(tids))).all():
        pos_by_trader[pos.trader_id].append(pos)

    tr_by_trader: dict[str, list[TransferSummaryRow]] = defaultdict(list)
    tr_join = (
        select(
            TransferRecord.trader_id,
            TransferRecord.occurred_at_ms,
            TransferRecord.direction,
            TransferRecord.trans_type,
            TransferRecord.amount,
            TransferRecord.floating_pnl_at_time,
            TransferRecord.in_position_flag,
            TransferContextProjection.run_id,
            TransferContextProjection.floating_pnl_at_time.label("ctx_fpnl"),
            TransferContextProjection.in_position_flag.label("ctx_in_pos"),
        )
        .outerjoin(
            ProjectionHead,
            and_(
                ProjectionHead.trader_id == TransferRecord.trader_id,
                ProjectionHead.name == "transfer_context",
            ),
        )
        .outerjoin(
            TransferContextProjection,
            and_(
                TransferContextProjection.run_id == ProjectionHead.active_run_id,
                TransferContextProjection.transfer_id == TransferRecord.id,
            ),
        )
        .where(TransferRecord.trader_id.in_(tids))
    )
    for row in session.execute(tr_join).all():
        has_ctx = row.run_id is not None
        fpnl_raw = row.ctx_fpnl if has_ctx else row.floating_pnl_at_time
        in_pos = bool(row.ctx_in_pos) if has_ctx else bool(row.in_position_flag)
        tr_by_trader[row.trader_id].append(
            TransferSummaryRow(
                occurred_at_ms=row.occurred_at_ms,
                direction=row.direction,
                trans_type=row.trans_type,
                amount=to_decimal(row.amount),
                floating_pnl=to_decimal(fpnl_raw) if fpnl_raw is not None else None,
                in_position=in_pos,
            )
        )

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

    summaries: list[TraderSummaryOut] = []
    for t in traders:
        merged = {**global_rules, **override_rules.get(t.id, {})}
        enabled_ids = {r.id for r in merged.values() if r.enabled}
        has_risk = bool(triggered_rules.get(t.id, set()) & enabled_ids)
        summaries.append(
            build_trader_summary(
                t,
                positions=pos_by_trader.get(t.id, []),
                transfer_rows=tr_by_trader.get(t.id, []),
                latest_ev=latest_by_trader.get(t.id),
                has_active_risk=has_risk,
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
    """Return paginated transfers joined with the active versioned `transfer_context` projection."""
    stmt = (
        select(TransferRecord, TransferContextProjection)
        .outerjoin(
            ProjectionHead,
            and_(
                ProjectionHead.trader_id == TransferRecord.trader_id,
                ProjectionHead.name == "transfer_context",
            ),
        )
        .outerjoin(
            TransferContextProjection,
            and_(
                TransferContextProjection.run_id == ProjectionHead.active_run_id,
                TransferContextProjection.transfer_id == TransferRecord.id,
            ),
        )
        .where(TransferRecord.trader_id == trader_id)
    )
    count_stmt = select(func.count(TransferRecord.id)).where(TransferRecord.trader_id == trader_id)
    if direction and direction.upper() in ("DEPOSIT", "WITHDRAW"):
        d_up = direction.upper()
        stmt = stmt.where(TransferRecord.direction == d_up)
        count_stmt = count_stmt.where(TransferRecord.direction == d_up)
    total = session.scalar(count_stmt) or 0
    rows = list(
        session.execute(
            stmt.order_by(TransferRecord.occurred_at_ms.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return TransfersPageOut(
        items=[transfer_to_out(tr, ctx) for tr, ctx in rows],
        total=total,
        page=page,
        page_size=page_size,
    )
