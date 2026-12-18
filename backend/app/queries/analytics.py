from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.analytics import (
    ClosedPositionRow,
    CopierLifecycleRow,
    DailyPoint,
    TransferSummaryRow,
    aggregate_copyist_cohorts,
    aggregate_entry_hours,
    aggregate_mfe_mae,
    aggregate_symbol_pnl,
    apply_twr_drawdown,
    compute_drawdown_zones,
    compute_in_position_deposit_stats,
    compute_locked_denominator_roi,
    compute_weighted_daily_cashflows,
)
from ..domain.identity import is_demo_trader_id
from ..domain.types import ZERO, d_str, format_tz_label, resolve_tz, to_decimal
from ..models import (
    ClosedPosition,
    CopyistLifecycle,
    DailyEquityCashflow,
    ProjectionHead,
    Trader,
    TransferContextProjection,
    TransferRecord,
)
from ..schemas import (
    AnalyticsOut,
    DrawdownZoneOut,
    EquityCashflowOut,
    EquityCashflowPointOut,
)
from ..storage.projections import needs_rebuild


def _load_transfer_summary_rows(session: Session, trader_id: str) -> list[TransferSummaryRow]:
    stmt = (
        select(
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
        .where(TransferRecord.trader_id == trader_id)
    )
    rows: list[TransferSummaryRow] = []
    for r in session.execute(stmt).all():
        has_ctx = r.run_id is not None
        fpnl_raw = r.ctx_fpnl if has_ctx else r.floating_pnl_at_time
        in_pos = bool(r.ctx_in_pos) if has_ctx else bool(r.in_position_flag)
        rows.append(
            TransferSummaryRow(
                occurred_at_ms=r.occurred_at_ms,
                direction=r.direction,
                trans_type=r.trans_type,
                amount=to_decimal(r.amount),
                floating_pnl=to_decimal(fpnl_raw) if fpnl_raw is not None else None,
                in_position=in_pos,
            )
        )
    return rows


def get_trader_equity_cashflow(
    session: Session,
    trader_id: str,
    *,
    range_str: str = "30D",
    tz: str | None = None,
) -> EquityCashflowOut:
    """Read stored daily equity & cashflow series, reusing published TWR drawdown when available."""
    tz_label = format_tz_label(resolve_tz(tz))
    days_map = {"7D": 7, "30D": 30, "90D": 90, "180D": 180}
    days = days_map.get(range_str.upper(), 30)
    rows = list(
        session.scalars(
            select(DailyEquityCashflow)
            .where(DailyEquityCashflow.trader_id == trader_id)
            .order_by(DailyEquityCashflow.date_utc.asc())
        ).all()
    )
    raw_all: list[DailyPoint] = []
    prev_cum: Decimal | None = None
    for r in rows:
        cum = to_decimal(r.cumulative_pnl)
        delta_pnl = (cum - prev_cum) if prev_cum is not None else cum
        prev_cum = cum
        raw_all.append(
            DailyPoint(
                date_utc=r.date_utc,
                cumulative_pnl=cum,
                eod_real_balance=to_decimal(r.eod_real_balance),
                daily_deposit=to_decimal(r.daily_deposit),
                daily_withdrawal=to_decimal(r.daily_withdrawal),
                drawdown_from_peak_pct=to_decimal(r.drawdown_from_peak_pct),
                daily_pnl_change=delta_pnl,
            )
        )

    has_published_eq = not needs_rebuild(session, trader_id, "daily_equity", algorithm_version=1)
    if is_demo_trader_id(trader_id) or has_published_eq or not raw_all:
        twr_all = raw_all
    else:
        tr_all = list(session.scalars(select(TransferRecord).where(TransferRecord.trader_id == trader_id)).all())
        w_cf = compute_weighted_daily_cashflows(
            [
                TransferSummaryRow(
                    occurred_at_ms=tr.occurred_at_ms,
                    direction=tr.direction,
                    trans_type=tr.trans_type,
                    amount=to_decimal(tr.amount),
                    floating_pnl=None,
                    in_position=tr.in_position_flag,
                )
                for tr in tr_all
            ]
        )
        twr_all = apply_twr_drawdown(raw_all, weighted_cashflows=w_cf)

    if rows:
        last_dt = datetime.strptime(rows[-1].date_utc, "%Y-%m-%d")
        cutoff_str = (last_dt - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        pairs = [(r, pt) for r, pt in zip(rows, twr_all, strict=False) if r.date_utc >= cutoff_str]
        sliced_rows = [r for r, _ in pairs]
        domain_pts = [pt for _, pt in pairs]
    else:
        sliced_rows = []
        domain_pts = []

    all_zones = compute_drawdown_zones(twr_all, threshold_pct=Decimal("15"))
    zones: list[dict[str, str]] = []
    if domain_pts:
        vis_dates = [p.date_utc for p in domain_pts]
        vis_first, vis_last = vis_dates[0], vis_dates[-1]
        vis_set = set(vis_dates)
        for z in all_zones:
            if z["end_date"] < vis_first or z["start_date"] > vis_last:
                continue
            sd = z["start_date"] if z["start_date"] >= vis_first else vis_first
            ed = z["end_date"] if z["end_date"] <= vis_last else vis_last
            if sd not in vis_set:
                sd = next((d for d in vis_dates if d >= sd), vis_first)
            if ed not in vis_set:
                ed = next((d for d in reversed(vis_dates) if d <= ed), vis_last)
            zones.append({**z, "start_date": sd, "end_date": ed})

    tot_dep = sum((p.daily_deposit for p in domain_pts), ZERO)
    tot_wd = sum((p.daily_withdrawal for p in domain_pts), ZERO)
    max_dd = max((abs(p.drawdown_from_peak_pct) for p in domain_pts), default=ZERO)
    summary_note = (
        f"近 {len(domain_pts)} 个结算日累计入金 {d_str(tot_dep, 0)} USDT、"
        f"提现 {d_str(tot_wd, 0)} USDT，净流入 {d_str(tot_dep - tot_wd, 0)} USDT；"
        f"区间最大交易回撤 -{d_str(max_dd, 1)}%（按剔除出入金影响的 TWR 净值计算，止盈提现不计为回撤，红框标注 ≥15% 峰值→谷底区间；"
        f"结算日按币安 UTC 00:00 切分，悬停显示对应 {tz_label} 时段）。"
        if domain_pts
        else "尚无日线权益快照，待后台首次同步完成后自动生成。"
    )
    return EquityCashflowOut(
        trader_id=trader_id,
        range=range_str.upper(),
        timezone=tz_label,
        points=[
            EquityCashflowPointOut(
                date_utc=r.date_utc,
                cumulative_pnl=d_str(pt.cumulative_pnl, 2) or "0",
                daily_pnl_change=d_str(pt.daily_pnl_change, 2) or "0",
                eod_real_balance=d_str(pt.eod_real_balance, 2) or "0",
                daily_deposit=d_str(pt.daily_deposit, 2) or "0",
                daily_withdrawal=d_str(pt.daily_withdrawal, 2) or "0",
                drawdown_from_peak_pct=d_str(pt.drawdown_from_peak_pct, 2) or "0",
                annotation=r.annotation,
            )
            for r, pt in zip(sliced_rows, domain_pts, strict=False)
        ],
        drawdown_zones=[DrawdownZoneOut(**z) for z in zones],
        summary_note=summary_note,
    )


def get_trader_analytics(session: Session, t: Trader, *, tz: str | None = None) -> AnalyticsOut:
    """Build forensic analytics view for a trader using active `transfer_context` projections."""
    trader_id = t.id
    t_rows = _load_transfer_summary_rows(session, trader_id)
    closed = list(
        session.scalars(
            select(ClosedPosition).where(
                ClosedPosition.trader_id == trader_id,
                ClosedPosition.source != "snapshot_lifecycle",
            )
        ).all()
    )
    daily = list(session.scalars(select(DailyEquityCashflow).where(DailyEquityCashflow.trader_id == trader_id)).all())
    copiers = list(session.scalars(select(CopyistLifecycle).where(CopyistLifecycle.trader_id == trader_id)).all())

    cf_stats = compute_in_position_deposit_stats(t_rows)
    peak_bal = max((to_decimal(d.eod_real_balance) for d in daily), default=to_decimal(t.margin_balance))
    raw_pnl_30d = to_decimal(t.pnl_30d)
    raw_roi_30d = to_decimal(t.roi_30d)
    if t.performance_json:
        try:
            pj = json.loads(t.performance_json)
            p30 = pj.get("30D") if isinstance(pj, dict) else None
            if isinstance(p30, dict):
                if p30.get("pnl") not in (None, ""):
                    raw_pnl_30d = to_decimal(p30["pnl"])
                if p30.get("roi") not in (None, ""):
                    raw_roi_30d = to_decimal(p30["roi"])
        except ValueError:
            pass
    locked = compute_locked_denominator_roi(
        pnl_30d=raw_pnl_30d,
        displayed_roi_pct=raw_roi_30d,
        current_balance=to_decimal(t.margin_balance),
        peak_balance=peak_bal,
        total_deposits=to_decimal(cf_stats["total_deposit"]),
    )

    c_rows = [
        ClosedPositionRow(
            symbol=c.symbol,
            side=c.position_side,
            opened_at_ms=c.opened_at_ms,
            closed_at_ms=c.closed_at_ms,
            realized_pnl=to_decimal(c.realized_pnl),
            mfe_pct=to_decimal(c.mfe_pct) if c.mfe_pct is not None else None,
            mae_pct=to_decimal(c.mae_pct) if c.mae_pct is not None else None,
            mfe_capture_ratio=to_decimal(c.mfe_capture_ratio) if c.mfe_capture_ratio is not None else None,
        )
        for c in closed
    ]
    cp_rows = [
        CopierLifecycleRow(
            copy_portfolio_id=cp.copy_portfolio_id,
            status=cp.status,
            entry_time_ms=cp.entry_time_ms,
            total_pnl=to_decimal(cp.total_pnl),
            total_roi_pct=to_decimal(cp.total_roi_pct),
        )
        for cp in copiers
    ]
    cohorts = aggregate_copyist_cohorts(
        rows=cp_rows,
        now_ms=now_ms(),
        observation_start_ms=t.copier_observation_start_ms,
        exchange_total_copier_pnl=to_decimal(t.copier_pnl),
        exchange_current_copy_count=t.current_copy_count,
        exchange_total_copy_count=t.total_copy_count,
    )

    kpis = {
        "cumulative_pnl_30d": t.pnl_30d,
        "pnl_7d": t.pnl_7d,
        "mdd_30d": t.mdd_30d,
        "displayed_roi_30d": t.roi_30d,
        "implied_denominator": locked["implied_denominator"],
        "peak_equity": locked["peak_equity"],
        "in_position_deposit_ratio_pct": cf_stats["in_position_deposit_ratio_pct"],
        "underwater_deposit_ratio_pct": cf_stats["underwater_deposit_ratio_pct"],
        "in_position_deposit_count": cf_stats["in_position_deposit_count"],
        "underwater_deposit_count": cf_stats["underwater_deposit_count"],
        "averaging_rounds": cf_stats["averaging_rounds"],
        "total_copiers_pnl": cohorts["total_copiers_pnl"],
        "active_copiers_pnl": cohorts["active_copiers_pnl"],
        "exited_copiers_pnl": cohorts["exited_copiers_pnl"],
    }

    return AnalyticsOut(
        trader_id=trader_id,
        kpis=kpis,
        locked_denominator=locked,
        cashflow_stats=cf_stats,
        symbol_pnl=aggregate_symbol_pnl(c_rows),
        copyist_cohorts=cohorts,
        mfe_mae=aggregate_mfe_mae(c_rows),
        entry_hours=aggregate_entry_hours(c_rows, tz_name=tz),
    )
