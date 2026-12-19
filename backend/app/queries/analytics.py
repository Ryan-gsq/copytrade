from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.analytics import (
    PERFORMANCE_DAYS,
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
from ..domain.types import ZERO, d_str, format_tz_label, ms_to_utc_date, resolve_tz, to_decimal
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


@dataclass(frozen=True)
class AnalysisWindow:
    period: str
    start_ms: int
    end_ms: int

    @classmethod
    def ending_on(cls, period: str, last_date: str | None) -> AnalysisWindow:
        period = period.upper()
        if period not in PERFORMANCE_DAYS:
            period = "30D"
        last = datetime.fromisoformat(last_date or ms_to_utc_date(now_ms())).replace(tzinfo=UTC)
        end = last + timedelta(days=1)
        start = end - timedelta(days=PERFORMANCE_DAYS[period])
        return cls(period, int(start.timestamp() * 1000), int(end.timestamp() * 1000))


def _load_transfer_summary_rows(session: Session, trader_id: str, window: AnalysisWindow) -> list[TransferSummaryRow]:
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
        .where(
            TransferRecord.trader_id == trader_id,
            TransferRecord.occurred_at_ms >= window.start_ms,
            TransferRecord.occurred_at_ms < window.end_ms,
        )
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

    window = AnalysisWindow.ending_on(range_str, rows[-1].date_utc if rows else None)
    cutoff = ms_to_utc_date(window.start_ms)
    first = next((idx for idx, row in enumerate(rows) if row.date_utc >= cutoff), len(rows))
    sliced_rows = rows[first:]
    # Use the preceding close as the starting capital, so the first day's change counts.
    baseline = raw_all[first - 1].cumulative_pnl if first else ZERO
    needs_twr = first > 0 or (
        bool(rows) and not is_demo_trader_id(trader_id)
        and needs_rebuild(session, trader_id, "daily_equity", algorithm_version=1)
    )
    if needs_twr:
        cashflows = compute_weighted_daily_cashflows(_load_transfer_summary_rows(session, trader_id, window))
        revalued = apply_twr_drawdown(raw_all[max(0, first - 1):], weighted_cashflows=cashflows)
        domain_pts = revalued[1:] if first else revalued
    else:
        domain_pts = raw_all
    zones = compute_drawdown_zones(domain_pts, threshold_pct=Decimal("15"))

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
        range=window.period,
        timezone=tz_label,
        points=[
            EquityCashflowPointOut(
                date_utc=r.date_utc,
                cumulative_pnl=d_str(pt.cumulative_pnl - baseline, 2) or "0",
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


def _period_performance(t: Trader, period: str) -> dict[str, Decimal]:
    """Use only metrics from the requested Binance window, including pre-upgrade caches."""
    try:
        cache = json.loads(t.performance_json or "{}")
    except ValueError:
        cache = {}
    raw = cache.get(period) if isinstance(cache, dict) else None
    data = {}
    if period == "30D":
        data = {"pnl": to_decimal(t.pnl_30d), "roi": to_decimal(t.roi_30d), "mdd": to_decimal(t.mdd_30d)}
    elif period == "7D":
        data = {"pnl": to_decimal(t.pnl_7d)}
    if isinstance(raw, dict) and raw.get("timeRange", period) == period:
        for key in ("pnl", "roi", "mdd", "copierPnl"):
            if raw.get(key) not in (None, ""):
                data[key] = to_decimal(raw[key])
    return data


def get_trader_analytics(
    session: Session, t: Trader, *, range_str: str = "30D", tz: str | None = None,
) -> AnalyticsOut:
    trader_id = t.id
    daily = list(session.execute(
        select(DailyEquityCashflow.date_utc, DailyEquityCashflow.eod_real_balance)
        .where(DailyEquityCashflow.trader_id == trader_id)
        .order_by(DailyEquityCashflow.date_utc)
    ))
    window = AnalysisWindow.ending_on(range_str, daily[-1].date_utc if daily else None)
    cutoff = ms_to_utc_date(window.start_ms)
    peak_bal = max((to_decimal(d.eod_real_balance) for d in daily if d.date_utc >= cutoff), default=ZERO)
    cf_stats = compute_in_position_deposit_stats(_load_transfer_summary_rows(session, trader_id, window))
    closed = session.scalars(
        select(ClosedPosition).where(
            ClosedPosition.trader_id == trader_id,
            ClosedPosition.source != "snapshot_lifecycle",
            ClosedPosition.closed_at_ms >= window.start_ms,
            ClosedPosition.closed_at_ms < window.end_ms,
        )
    )
    copiers = session.scalars(
        select(CopyistLifecycle).where(
            CopyistLifecycle.trader_id == trader_id,
            CopyistLifecycle.entry_time_ms >= window.start_ms,
            CopyistLifecycle.entry_time_ms < window.end_ms,
        )
    )
    performance = _period_performance(t, window.period)
    locked = compute_locked_denominator_roi(
        pnl=performance.get("pnl"),
        displayed_roi_pct=performance.get("roi"),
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
        end_ms=window.end_ms,
        days=PERFORMANCE_DAYS[window.period],
        observation_start_ms=t.copier_observation_start_ms,
    )

    kpis = {
        "cumulative_pnl": d_str(performance.get("pnl"), 2),
        "mdd": d_str(performance.get("mdd"), 2),
        "displayed_roi": locked["displayed_roi_pct"],
        "implied_denominator": locked["implied_denominator"],
        "peak_equity": locked["peak_equity"],
        "in_position_deposit_ratio_pct": cf_stats["in_position_deposit_ratio_pct"],
        "underwater_deposit_ratio_pct": cf_stats["underwater_deposit_ratio_pct"],
        "in_position_deposit_count": cf_stats["in_position_deposit_count"],
        "underwater_deposit_count": cf_stats["underwater_deposit_count"],
        "averaging_rounds": cf_stats["averaging_rounds"],
        "total_copiers_pnl": d_str(performance.get("copierPnl"), 2),
    }

    return AnalyticsOut(
        trader_id=trader_id,
        range=window.period,
        kpis=kpis,
        locked_denominator=locked,
        cashflow_stats=cf_stats,
        symbol_pnl=aggregate_symbol_pnl(c_rows),
        copyist_cohorts=cohorts,
        mfe_mae=aggregate_mfe_mae(c_rows),
        entry_hours=aggregate_entry_hours([c for c in c_rows if c.opened_at_ms >= window.start_ms], tz_name=tz),
    )
