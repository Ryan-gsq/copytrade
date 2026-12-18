from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median

from .types import HUNDRED, ZERO, d_str, format_tz_label, ms_to_tz, resolve_tz


@dataclass(frozen=True)
class TransferSummaryRow:
    occurred_at_ms: int
    direction: str  # DEPOSIT, WITHDRAW
    trans_type: str
    amount: Decimal
    floating_pnl: Decimal | None
    in_position: bool


@dataclass(frozen=True)
class ClosedPositionRow:
    symbol: str
    side: str  # LONG, SHORT
    opened_at_ms: int
    closed_at_ms: int
    realized_pnl: Decimal
    mfe_pct: Decimal | None
    mae_pct: Decimal | None
    mfe_capture_ratio: Decimal | None


@dataclass(frozen=True)
class DailyPoint:
    date_utc: str
    cumulative_pnl: Decimal
    eod_real_balance: Decimal
    daily_deposit: Decimal
    daily_withdrawal: Decimal
    drawdown_from_peak_pct: Decimal
    daily_pnl_change: Decimal = ZERO


def compute_locked_denominator_roi(
    *,
    pnl_30d: Decimal,
    displayed_roi_pct: Decimal,
    current_balance: Decimal,
    peak_balance: Decimal,
    total_deposits: Decimal,
) -> dict[str, str | None]:
    """Expose Binance's locked denominator bias vs real peak/deposit denominators."""
    implied_denom: Decimal | None = None
    if displayed_roi_pct != ZERO and (pnl_30d * displayed_roi_pct) >= ZERO:
        implied_denom = pnl_30d / (displayed_roi_pct / HUNDRED)
        if implied_denom <= ZERO:
            implied_denom = None
    eff_peak = max(peak_balance, current_balance)
    roi_on_peak: Decimal | None = None
    if eff_peak > ZERO:
        roi_on_peak = (pnl_30d / eff_peak) * HUNDRED
    roi_on_deposits: Decimal | None = None
    if total_deposits > ZERO:
        roi_on_deposits = (pnl_30d / total_deposits) * HUNDRED
    return {
        "displayed_roi_pct": d_str(displayed_roi_pct, 2),
        "implied_denominator": d_str(implied_denom, 2),
        "peak_equity": d_str(eff_peak, 2),
        "roi_on_peak_pct": d_str(roi_on_peak, 2),
        "roi_on_deposits_pct": d_str(roi_on_deposits, 2),
    }


def compute_in_position_deposit_stats(transfers: list[TransferSummaryRow]) -> dict[str, object]:
    """Compute in-position / underwater deposit ratio and consecutive averaging-down rounds.

    A new round begins whenever an in-position deposit arrives after a flat/profitable gap,
    a withdrawal, or > 48h since the previous deposit in the same round.
    When exact historical floating PnL has not been backfilled yet (`floating_pnl is None`),
    we still count in-position deposits as rounds instead of falsely reporting 0.
    """
    ordered = sorted(transfers, key=lambda t: t.occurred_at_ms)
    total_deposit = ZERO
    total_withdrawal = ZERO
    underwater_deposit = ZERO
    in_position_deposit = ZERO
    underwater_count = 0
    in_position_count = 0
    in_pos_non_dust = 0
    resolved_non_dust = 0

    uw_rounds = 0
    in_uw_round = False
    last_uw_ms = 0

    pos_rounds = 0
    in_pos_round = False
    last_pos_ms = 0
    gap_ms = 48 * 3600 * 1000
    dust = Decimal("10")

    for t in ordered:
        amt = abs(t.amount)
        if t.direction == "DEPOSIT":
            total_deposit += amt
            if t.in_position and t.trans_type != "LEAD_INVEST":
                in_position_deposit += amt
                in_position_count += 1
                if amt >= dust:
                    in_pos_non_dust += 1
                    if t.floating_pnl is not None:
                        resolved_non_dust += 1
                    if not in_pos_round or (t.occurred_at_ms - last_pos_ms) > gap_ms:
                        pos_rounds += 1
                    in_pos_round = True
                    last_pos_ms = t.occurred_at_ms
                if t.floating_pnl is not None and t.floating_pnl < ZERO:
                    underwater_deposit += amt
                    underwater_count += 1
                    if amt >= dust:
                        if not in_uw_round or (t.occurred_at_ms - last_uw_ms) > gap_ms:
                            uw_rounds += 1
                        in_uw_round = True
                        last_uw_ms = t.occurred_at_ms
                elif t.floating_pnl is not None and t.floating_pnl >= ZERO and amt >= dust:
                    in_uw_round = False
            else:
                in_pos_round = False
                in_uw_round = False
        else:
            total_withdrawal += amt
            if amt >= dust:
                in_uw_round = False
            if not t.in_position:
                in_pos_round = False

    # Only switch from in-position round fallback to strict underwater rounds once ALL non-dust in-position deposits are resolved
    all_resolved = in_pos_non_dust > 0 and resolved_non_dust >= in_pos_non_dust
    in_pos_ratio = (in_position_deposit / total_deposit) * HUNDRED if total_deposit > ZERO else ZERO
    uw_ratio = (underwater_deposit / total_deposit) * HUNDRED if total_deposit > ZERO else ZERO
    rounds = uw_rounds if all_resolved else pos_rounds
    return {
        "total_deposit": d_str(total_deposit, 2) or "0",
        "total_withdrawal": d_str(total_withdrawal, 2) or "0",
        "net_cashflow": d_str(total_deposit - total_withdrawal, 2) or "0",
        "underwater_deposit": d_str(underwater_deposit, 2) or "0",
        "in_position_deposit": d_str(in_position_deposit, 2) or "0",
        "in_position_deposit_count": in_position_count,
        "underwater_deposit_count": underwater_count,
        "resolved_in_position_count": resolved_non_dust,
        "in_position_deposit_ratio_pct": d_str(in_pos_ratio, 1) or "0",
        "underwater_deposit_ratio_pct": d_str(uw_ratio, 1) or "0",
        "averaging_rounds": rounds,
        "in_position_rounds": pos_rounds,
    }


def apply_twr_drawdown(
    points: list[DailyPoint],
    *,
    weighted_cashflows: dict[str, Decimal] | None = None,
) -> list[DailyPoint]:
    """Recompute cashflow-neutral TWR (Modified Dietz) drawdown so withdrawals are NOT counted as losses.

    When exact intraday transfer timestamps are supplied via `weighted_cashflows` (sum of `w_i * cf_i`
    where `w_i = 1 - seconds_into_utc_day / 86400`), we use true time-weighted Modified Dietz; otherwise
    we fall back to midpoint weighting `0.5 * (daily_deposit - daily_withdrawal)`.
    Small accounts are not artificially zeroed out, and a >=100% wipeout resets NAV to 0 until re-funded.
    """
    if not points:
        return []
    nav = Decimal("1")
    peak_nav = Decimal("1")
    out: list[DailyPoint] = []
    prev_pnl = ZERO
    prev_bal = ZERO
    half = Decimal("0.5")

    for idx, pt in enumerate(points):
        if idx == 0:
            prev_pnl = pt.cumulative_pnl
            prev_bal = pt.eod_real_balance
            out.append(
                DailyPoint(
                    date_utc=pt.date_utc,
                    cumulative_pnl=pt.cumulative_pnl,
                    eod_real_balance=pt.eod_real_balance,
                    daily_deposit=pt.daily_deposit,
                    daily_withdrawal=pt.daily_withdrawal,
                    drawdown_from_peak_pct=ZERO,
                    daily_pnl_change=ZERO,
                )
            )
            continue

        chg = pt.cumulative_pnl - prev_pnl
        if weighted_cashflows is not None and pt.date_utc in weighted_cashflows:
            w_cf = weighted_cashflows[pt.date_utc]
        else:
            w_cf = (pt.daily_deposit - pt.daily_withdrawal) * half
        cap_base = prev_bal + w_cf
        if nav <= ZERO:
            if pt.daily_deposit > ZERO or pt.eod_real_balance > ZERO:
                # Re-capitalized after wipeout: restart NAV chain while preserving peak drawdown display until fresh capital grows
                nav = Decimal("1")
                peak_nav = Decimal("1")
                rt = ZERO
            else:
                rt = ZERO
        elif cap_base <= ZERO:
            rt = Decimal("-1") if chg < ZERO else ZERO
        else:
            raw_rt = chg / cap_base
            rt = max(Decimal("-1"), raw_rt)
        nav = max(ZERO, nav * (Decimal("1") + rt))
        if nav > peak_nav:
            peak_nav = nav
        dd_pct = ((peak_nav - nav) / peak_nav * HUNDRED) if peak_nav > ZERO else ZERO
        out.append(
            DailyPoint(
                date_utc=pt.date_utc,
                cumulative_pnl=pt.cumulative_pnl,
                eod_real_balance=pt.eod_real_balance,
                daily_deposit=pt.daily_deposit,
                daily_withdrawal=pt.daily_withdrawal,
                drawdown_from_peak_pct=dd_pct,
                daily_pnl_change=chg,
            )
        )
        prev_pnl = pt.cumulative_pnl
        prev_bal = pt.eod_real_balance
    return out


def compute_drawdown_zones(points: list[DailyPoint], threshold_pct: Decimal = Decimal("15")) -> list[dict[str, str]]:
    """Identify contiguous significant drawdown zones from peak_date to trough_date.

    Anchoring start_date at the preceding peak day ensures even a 1-day sharp drop has
    a visible non-zero width band in ECharts markArea (no floating label without a box).
    """
    zones: list[dict[str, str]] = []
    in_zone = False
    peak_date = points[0].date_utc if points else ""
    trough_date = ""
    max_dd = ZERO
    last_zero_date = points[0].date_utc if points else ""

    for pt in points:
        dd = abs(pt.drawdown_from_peak_pct)
        if dd == ZERO:
            if in_zone:
                zones.append(
                    {
                        "start_date": peak_date,
                        "end_date": trough_date or peak_date,
                        "trough_date": trough_date or peak_date,
                        "recovered_date": pt.date_utc,
                        "max_drawdown_pct": d_str(-max_dd, 1) or "0",
                        "label": f"回撤 -{d_str(max_dd, 1)}%",
                    }
                )
                in_zone = False
                max_dd = ZERO
            last_zero_date = pt.date_utc
            continue

        if dd >= threshold_pct:
            if not in_zone:
                in_zone = True
                peak_date = last_zero_date or pt.date_utc
                trough_date = pt.date_utc
                max_dd = dd
            elif dd > max_dd:
                max_dd = dd
                trough_date = pt.date_utc
        elif in_zone and dd > max_dd:
            max_dd = dd
            trough_date = pt.date_utc

    if in_zone and points:
        zones.append(
            {
                "start_date": peak_date,
                "end_date": trough_date or points[-1].date_utc,
                "trough_date": trough_date or points[-1].date_utc,
                "recovered_date": "",
                "max_drawdown_pct": d_str(-max_dd, 1) or "0",
                "label": f"回撤 -{d_str(max_dd, 1)}%",
            }
        )
    return zones


def compute_weighted_daily_cashflows(transfers: list[TransferSummaryRow]) -> dict[str, Decimal]:
    """Compute Modified Dietz intraday time-weighted net cashflow per UTC day."""
    weighted: dict[str, Decimal] = defaultdict(lambda: ZERO)
    day_ms = Decimal("86400000")
    for t in transfers:
        day = datetime.fromtimestamp(t.occurred_at_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
        offset = Decimal(t.occurred_at_ms % 86_400_000)
        w = max(ZERO, min(Decimal("1"), (day_ms - offset) / day_ms))
        cf = abs(t.amount) if t.direction == "DEPOSIT" else -abs(t.amount)
        weighted[day] += w * cf
    return dict(weighted)


def build_daily_equity_series(
    *,
    pnl_chart: list[tuple[str, Decimal]],
    transfers: list[TransferSummaryRow],
    current_balance: Decimal,
    start_time_ms: int | None = None,
) -> list[DailyPoint]:
    """Combine cumulative UTC daily PnL series with daily deposits/withdrawals & time-weighted TWR drawdown.

    Excludes pre-inception padding days (`< start_time_ms` UTC date) and days outside `pnl_chart`
    coverage so backwards baseline derivation never fabricates balances before the portfolio existed.
    """
    pnl_map = dict(pnl_chart)
    if not pnl_map:
        return []
    start_day = (
        datetime.fromtimestamp(start_time_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
        if start_time_ms is not None and start_time_ms > 0
        else None
    )
    pnl_days = sorted(d for d in pnl_map if start_day is None or d >= start_day)
    if not pnl_days:
        pnl_days = sorted(pnl_map)
    min_day = pnl_days[0]

    dep_by_day: dict[str, Decimal] = defaultdict(lambda: ZERO)
    wd_by_day: dict[str, Decimal] = defaultdict(lambda: ZERO)
    kept_transfers: list[TransferSummaryRow] = []
    for t in transfers:
        day = datetime.fromtimestamp(t.occurred_at_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
        if day < min_day:
            continue
        kept_transfers.append(t)
        if t.direction == "DEPOSIT":
            dep_by_day[day] += abs(t.amount)
        else:
            wd_by_day[day] += abs(t.amount)

    all_days = sorted(set(pnl_days) | set(dep_by_day) | set(wd_by_day))
    if not all_days:
        return []

    first_pnl = pnl_map.get(pnl_days[0], ZERO)
    last_pnl = pnl_map.get(pnl_days[-1], ZERO)
    total_net_flow = sum(dep_by_day.values(), ZERO) - sum(wd_by_day.values(), ZERO)
    baseline = current_balance - (last_pnl - first_pnl) - total_net_flow

    raw_points: list[DailyPoint] = []
    running_pnl = first_pnl
    running_net_flow = ZERO
    for day in all_days:
        if day in pnl_map:
            running_pnl = pnl_map[day]
        dep = dep_by_day.get(day, ZERO)
        wd = wd_by_day.get(day, ZERO)
        running_net_flow += dep - wd
        eod_bal = max(ZERO, baseline + (running_pnl - first_pnl) + running_net_flow)
        raw_points.append(
            DailyPoint(
                date_utc=day,
                cumulative_pnl=running_pnl,
                eod_real_balance=eod_bal,
                daily_deposit=dep,
                daily_withdrawal=wd,
                drawdown_from_peak_pct=ZERO,
            )
        )
    return apply_twr_drawdown(raw_points, weighted_cashflows=compute_weighted_daily_cashflows(kept_transfers))


def aggregate_symbol_pnl(closed: list[ClosedPositionRow]) -> list[dict[str, object]]:
    """Aggregate realized PnL by arbitrary symbol (no hardcoded crypto whitelist)."""
    buckets: dict[str, dict[str, Decimal | int]] = defaultdict(
        lambda: {"long_pnl": ZERO, "short_pnl": ZERO, "long_count": 0, "short_count": 0}
    )
    for row in closed:
        sym = row.symbol.strip().upper()
        if not sym:
            continue
        b = buckets[sym]
        if row.side == "SHORT":
            b["short_pnl"] = Decimal(b["short_pnl"]) + row.realized_pnl
            b["short_count"] = int(b["short_count"]) + 1
        else:
            b["long_pnl"] = Decimal(b["long_pnl"]) + row.realized_pnl
            b["long_count"] = int(b["long_count"]) + 1

    out: list[dict[str, object]] = []
    for sym, b in buckets.items():
        lp = Decimal(b["long_pnl"])
        sp = Decimal(b["short_pnl"])
        net = lp + sp
        out.append(
            {
                "symbol": sym,
                "long_pnl": d_str(lp, 2) or "0",
                "short_pnl": d_str(sp, 2) or "0",
                "net_pnl": d_str(net, 2) or "0",
                "long_count": int(b["long_count"]),
                "short_count": int(b["short_count"]),
                "_sort": abs(net),
            }
        )
    out.sort(key=lambda x: Decimal(str(x["_sort"])), reverse=True)
    for item in out:
        item.pop("_sort", None)
    return out


def aggregate_mfe_mae(closed: list[ClosedPositionRow]) -> dict[str, object]:
    """Compute MFE/MAE summary statistics, grouped diverging bars, and diagnostic notes."""
    with_excursion = [c for c in closed if c.mfe_pct is not None and c.mae_pct is not None]
    if not with_excursion:
        return {
            "sample_count": 0,
            "median_mfe_pct": None,
            "median_mae_pct": None,
            "extreme_mae_pct": None,
            "median_capture_ratio_pct": None,
            "profit_giveback_pct": None,
            "sampling_note": "历史已平仓位与在途持仓的 MFE / MAE 自动通过币安 K 线高低点（相对开仓均价）回补；实时阶段结合 1s 标记价持续刷新极值。注：若盘中多次分批加减仓，K 线回补值属于基于最终均价的近似估算。",
            "groups": [],
            "diagnostics": ["尚无足够已平仓 MFE / MAE 样本，待后续平仓记录沉淀后自动生成诊断。"],
        }

    mfes = [float(c.mfe_pct or ZERO) for c in with_excursion]
    maes = [float(c.mae_pct or ZERO) for c in with_excursion]
    # Compute profit-taking capture ratio exclusively over winning closed trades
    captures = [
        float(c.mfe_capture_ratio) * 100.0
        for c in with_excursion
        if c.realized_pnl > ZERO and c.mfe_capture_ratio is not None
    ]

    med_mfe = Decimal(str(median(mfes)))
    med_mae = Decimal(str(median(maes)))
    ext_mae = Decimal(str(min(maes)))
    med_cap = Decimal(str(median(captures))) if captures else None
    giveback = (HUNDRED - med_cap) if med_cap is not None else None

    def _group_stats(label: str, rows: list[ClosedPositionRow]) -> dict[str, object]:
        if not rows:
            return {"label": label, "count": 0, "avg_mfe_pct": "0", "avg_mae_pct": "0"}
        avg_mfe = sum((r.mfe_pct or ZERO for r in rows), ZERO) / Decimal(len(rows))
        avg_mae = sum((r.mae_pct or ZERO for r in rows), ZERO) / Decimal(len(rows))
        return {
            "label": label,
            "count": len(rows),
            "avg_mfe_pct": d_str(avg_mfe, 1) or "0",
            "avg_mae_pct": d_str(avg_mae, 1) or "0",
        }

    winners = [r for r in with_excursion if r.realized_pnl > ZERO]
    deep_hold_winners = [r for r in winners if (r.mae_pct or ZERO) <= Decimal("-10")]
    losers = [r for r in with_excursion if r.realized_pnl < ZERO]

    groups = [
        _group_stats("盈利单均值", winners),
        _group_stats("扛单回本/翻红单", deep_hold_winners),
        _group_stats("亏损平仓单", losers),
    ]
    # Add top 2 symbols by count
    by_sym: dict[str, list[ClosedPositionRow]] = defaultdict(list)
    for r in with_excursion:
        by_sym[r.symbol].append(r)
    for sym, srows in sorted(by_sym.items(), key=lambda kv: len(kv[1]), reverse=True)[:2]:
        groups.append(_group_stats(f"{sym} 均值", srows))

    diagnostics: list[str] = []
    if ext_mae <= Decimal("-20"):
        diagnostics.append(f"存在深度扛单特征：极端 MAE 达 {d_str(ext_mae, 1)}%，需警惕高倍全仓爆仓风险。")
    if deep_hold_winners and winners:
        share = Decimal(len(deep_hold_winners)) / Decimal(len(winners)) * HUNDRED
        if share >= Decimal("25"):
            diagnostics.append(
                f"盈利单中有 {d_str(share, 0)}%（{len(deep_hold_winners)}/{len(winners)}）曾承受 ≥10% 浮亏后回本翻红。"
            )
    if giveback is not None and giveback >= Decimal("40"):
        diagnostics.append(f"利润回吐偏高：盈利单中位止盈兑现率 {d_str(med_cap, 1)}%，对应中位回吐 {d_str(giveback, 1)}%。")
    elif med_cap is not None and med_cap >= Decimal("65"):
        diagnostics.append(f"止盈执行较果断：盈利单中位 MFE 兑现率达 {d_str(med_cap, 1)}%。")
    if not diagnostics:
        diagnostics.append("当前样本波动与止盈兑现率处于常规区间，建议结合出入金台账交叉核验。")

    return {
        "sample_count": len(with_excursion),
        "median_mfe_pct": d_str(med_mfe, 1),
        "median_mae_pct": d_str(med_mae, 1),
        "extreme_mae_pct": d_str(ext_mae, 1),
        "median_capture_ratio_pct": d_str(med_cap, 1),
        "profit_giveback_pct": d_str(giveback, 1),
        "sampling_note": "历史已平仓位与在途持仓的 MFE / MAE 自动通过币安 K 线高低点（相对开仓均价）回补；实时阶段结合 1s 标记价持续刷新极值。注：若盘中多次分批加减仓，K 线回补值属于基于最终均价的近似估算。",
        "groups": groups,
        "diagnostics": diagnostics,
    }


def aggregate_entry_hours(closed: list[ClosedPositionRow], *, tz_name: str | None = None) -> dict[str, object]:
    """24-hour entry histogram in target/system timezone (default UTC+8) with weekday vs weekend split."""
    tz = resolve_tz(tz_name)
    tz_label = format_tz_label(tz)
    counts = [0] * 24
    weekday_count = 0
    weekend_count = 0
    for r in closed:
        dt = ms_to_tz(r.opened_at_ms, tz)
        counts[dt.hour] += 1
        if dt.weekday() < 5:
            weekday_count += 1
        else:
            weekend_count += 1
    total = weekday_count + weekend_count
    weekday_pct = (Decimal(weekday_count) / Decimal(total) * HUNDRED) if total > 0 else ZERO

    return {
        "timezone": tz_label,
        "hours": [{"hour": h, "label": f"{h:02d}:00", "count": counts[h]} for h in range(24)],
        "total_entries": total,
        "weekday_count": weekday_count,
        "weekend_count": weekend_count,
        "weekday_pct": d_str(weekday_pct, 1) or "0",
        "weekend_pct": d_str(HUNDRED - weekday_pct, 1) if total > 0 else "0",
        "sessions": [],
    }


@dataclass(frozen=True)
class CopierLifecycleRow:
    copy_portfolio_id: str
    status: str  # active, exited
    entry_time_ms: int
    total_pnl: Decimal
    total_roi_pct: Decimal


def aggregate_copyist_cohorts(
    *,
    rows: list[CopierLifecycleRow],
    now_ms: int,
    observation_start_ms: int | None,
    exchange_total_copier_pnl: Decimal,
    exchange_current_copy_count: int,
    exchange_total_copy_count: int,
) -> dict[str, object]:
    """Group surviving copiers by entry-day buckets and explicitly include coverage_note."""
    active = [r for r in rows if r.status == "active"]
    exited = [r for r in rows if r.status == "exited"]
    active_pnl = sum((r.total_pnl for r in active), ZERO)
    tracked_exited_pnl = sum((r.total_pnl for r in exited), ZERO)
    # Inferred exited PnL when total exchange copier PnL diverges from active sum
    inferred_exited_pnl = exchange_total_copier_pnl - active_pnl if active else tracked_exited_pnl

    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC)
    buckets_def = [
        ("近 3 天", now_dt - timedelta(days=3), now_dt + timedelta(days=1)),
        ("4–7 天", now_dt - timedelta(days=7), now_dt - timedelta(days=3)),
        ("8–14 天", now_dt - timedelta(days=14), now_dt - timedelta(days=7)),
        ("15–30 天", now_dt - timedelta(days=30), now_dt - timedelta(days=14)),
        ("30 天以上", datetime(2015, 1, 1, tzinfo=UTC), now_dt - timedelta(days=30)),
    ]
    cohorts: list[dict[str, object]] = []
    for label, start_dt, end_dt in buckets_def:
        s_ms = int(start_dt.timestamp() * 1000)
        e_ms = int(end_dt.timestamp() * 1000)
        grp = [r for r in active if s_ms <= r.entry_time_ms < e_ms]
        if not grp:
            cohorts.append(
                {
                    "label": label,
                    "count": 0,
                    "total_pnl": "0",
                    "median_roi_pct": "0",
                    "win_count": 0,
                    "loss_count": 0,
                }
            )
            continue
        tot = sum((r.total_pnl for r in grp), ZERO)
        med_roi = Decimal(str(median([float(r.total_roi_pct) for r in grp])))
        wins = sum(1 for r in grp if r.total_pnl > ZERO)
        losses = sum(1 for r in grp if r.total_pnl < ZERO)
        cohorts.append(
            {
                "label": label,
                "count": len(grp),
                "total_pnl": d_str(tot, 2) or "0",
                "median_roi_pct": d_str(med_roi, 1) or "0",
                "win_count": wins,
                "loss_count": losses,
            }
        )

    obs_iso = (
        datetime.fromtimestamp(observation_start_ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")
        if observation_start_ms is not None
        else None
    )
    coverage_note = (
        "币安接口仅返回现存 Top N（最多 1,000）跟单者，不直接提供历史全量离场名单；"
        "离场统计自本系统开始观测起通过完整快照 diff 累积，名次跌出 Top N 不等同于全量离场。"
    )
    return {
        "total_copiers": max(exchange_total_copy_count, len(rows)),
        "active_copiers": max(exchange_current_copy_count, len(active)),
        "tracked_active_copiers": len(active),
        "exited_copiers": len(exited),
        "total_copiers_pnl": d_str(exchange_total_copier_pnl, 2) or "0",
        "active_copiers_pnl": d_str(active_pnl, 2) or "0",
        "exited_copiers_pnl": d_str(inferred_exited_pnl, 2) or "0",
        "observation_start_at": obs_iso,
        "coverage_note": coverage_note,
        "cohorts": cohorts,
    }
