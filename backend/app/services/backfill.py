from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from ..adapters.market_ws import MarkPriceCache
from ..db import immediate_transaction, now_ms
from ..domain.analytics import TransferSummaryRow, build_daily_equity_series
from ..domain.engine import compute_mfe_capture_ratio, evaluate_transfer_context, update_mfe_mae
from ..domain.identity import is_demo_trader_id
from ..domain.types import ZERO, d_str, ms_to_utc_date, to_decimal
from ..domain.valuation import (
    choose_kline_interval,
    compute_excursion_from_klines,
    kline_interval_ms,
)
from ..models import (
    DailyEquityCashflow,
    Operation,
    Position,
    ProjectionRun,
    Trader,
    TransferContextProjection,
    TransferRecord,
)
from ..ports.exchange import ExchangeAdapter
from ..storage.progress import advance_sync_state, get_backfill_cursor
from ..storage.projections import (
    active_transfer_contexts,
    get_projection_head,
    needs_rebuild,
    prune_old_runs,
    publish_projection_run,
    start_projection_run,
)
from .ingest import evaluate_risk_metrics, record_valuation
from .policies import get_effective_risk_rules
from .position_risk import MAX_EQUITY_AGE_MS, value_portfolio
from .proxy import candidate_proxies_for_trader

logger = logging.getLogger(__name__)

DAILY_EQUITY_ALGO_VERSION = 1
TRANSFER_CONTEXT_ALGO_VERSION = 4
EXCURSIONS_ALGO_VERSION = 2
KLINE_TRANSIENT_COOLDOWN_MS = 60_000


def _inventory(
    session: Session, trader_id: str, positions: list[Position],
) -> dict[str, list[tuple[int, Decimal, Decimal]]]:
    """Use the same allocated fills for historical exposure at transfers and candle extremes."""
    result: dict[str, list[tuple[int, Decimal, Decimal]]] = defaultdict(list)
    covered = [p.lifecycle_id for p in positions if p.fill_pnl is not None]
    if not covered:
        return result
    for lifecycle, raw in session.execute(select(Operation.lifecycle_id, Operation.parts_json).where(
        Operation.trader_id == trader_id, Operation.lifecycle_id.in_(covered),
    ).order_by(Operation.started_at_ms, Operation.ended_at_ms)):
        for part in json.loads(raw):
            result[lifecycle].append((part["time"], to_decimal(part["qty_after"]), to_decimal(part["entry_after"])))
    return result


class BackfillService:
    """Offline projection rebuilds, kline-based MFE/MAE excursions, and transfer context backfill."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        binance: ExchangeAdapter,
        market_cache: MarkPriceCache,
        secret_key: str,
    ) -> None:
        self._sf = session_factory
        self._binance = binance
        self._market = market_cache
        self._secret_key = secret_key
        self._mfe_cooldown_ms: dict[str, int] = {}
        self._transfer_cooldown_ms: dict[str, int] = {}

    async def _fetch_klines_failover(
        self,
        proxy_urls: list[str | None],
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        interval: str,
        limit: int,
    ) -> list[list[Any]] | None:
        candidates: list[str | None] = proxy_urls if proxy_urls else [None]
        for proxy_url in candidates:
            bars = await self._binance.get_klines(
                symbol,
                start_ms=start_ms,
                end_ms=end_ms,
                interval=interval,
                limit=limit,
                proxy_url=proxy_url,
            )
            if bars is not None:
                return bars
        return None

    def rebuild_daily_equity(self, trader_id: str) -> None:
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is None:
                return
            pnl_chart: list[tuple[str, Decimal]] = []
            if t.performance_json:
                try:
                    perf = json.loads(t.performance_json)
                    for item in perf.get("chart_pnl") or []:
                        dt_ms = int(item.get("dateTime") or 0)
                        if dt_ms > 0:
                            pnl_chart.append((ms_to_utc_date(dt_ms), to_decimal(item.get("value"))))
                except ValueError:
                    pass
            if not pnl_chart:
                # Never overwrite existing daily series when chart_pnl is missing
                return
            head = get_projection_head(session, trader_id, "daily_equity")
            input_rev = head.input_revision if head is not None else 0
            transfers = list(session.scalars(select(TransferRecord).where(TransferRecord.trader_id == trader_id)).all())
            t_rows = [
                TransferSummaryRow(
                    occurred_at_ms=tr.occurred_at_ms,
                    direction=tr.direction,
                    trans_type=tr.trans_type,
                    amount=to_decimal(tr.amount),
                    floating_pnl=to_decimal(tr.floating_pnl_at_time) if tr.floating_pnl_at_time is not None else None,
                    in_position=tr.in_position_flag,
                )
                for tr in transfers
            ]
            series = build_daily_equity_series(
                pnl_chart=pnl_chart,
                transfers=t_rows,
                current_balance=to_decimal(t.margin_balance),
                start_time_ms=t.start_time_ms,
            )
            if not series:
                return
            run = start_projection_run(
                session,
                trader_id,
                "daily_equity",
                algorithm_version=DAILY_EQUITY_ALGO_VERSION,
                input_revision=input_rev,
            )
            if run is None:
                return
            session.execute(delete(DailyEquityCashflow).where(DailyEquityCashflow.trader_id == trader_id))
            for pt in series:
                session.add(
                    DailyEquityCashflow(
                        trader_id=trader_id,
                        date_utc=pt.date_utc,
                        cumulative_pnl=d_str(pt.cumulative_pnl, 2) or "0",
                        eod_real_balance=d_str(pt.eod_real_balance, 2) or "0",
                        daily_deposit=d_str(pt.daily_deposit, 2) or "0",
                        daily_withdrawal=d_str(pt.daily_withdrawal, 2) or "0",
                        drawdown_from_peak_pct=d_str(pt.drawdown_from_peak_pct, 2) or "0",
                    )
                )
            publish_projection_run(
                session,
                run.id,
                expected_input_revision=input_rev,
                result_count=len(series),
                quality={"first_date": series[0].date_utc, "last_date": series[-1].date_utc},
            )
            prune_old_runs(session, trader_id, "daily_equity", keep=2)

    async def backfill_mfe_mae(self, trader_id: str, *, closed_limit: int = 20, force: bool = False) -> int:
        """Backfill MFE/MAE using Binance Futures OHLCV klines (high/low vs avg_cost) with proxy failover."""
        ts_now = now_ms()
        if not force and ts_now < self._mfe_cooldown_ms.get(trader_id, 0):
            return 0

        updated = 0
        with self._sf() as session:
            active_rows = list(
                session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader_id)).all()
            )
            closed_rows = list(
                session.scalars(
                    select(Position)
                    .where(
                        Position.trader_id == trader_id,
                        Position.mfe_at_ms == 0,
                        Position.source == "binance",
                    )
                    .order_by(Position.closed_at_ms.desc())
                    .limit(closed_limit)
                ).all()
            )
            exc_cursor = get_backfill_cursor(session, trader_id, "excursions", "backfill")
            done_active: dict[str, str] = (
                {str(k): str(v) for k, v in exc_cursor.get("active", {}).items()}
                if isinstance(exc_cursor, dict) and isinstance(exc_cursor.get("active"), dict)
                else {}
            )
            pending_active = [
                ap
                for ap in active_rows
                if ts_now - ap.opened_at_ms >= 60_000
                and done_active.get(ap.lifecycle_id) != f"{ap.opened_at_ms}:{ap.entry_price}"
            ]
            if not pending_active and not closed_rows:
                return 0
            trader = session.get(Trader, trader_id)
            proxy_urls: list[str | None] = (
                [c.url for c in candidate_proxies_for_trader(session, trader, self._secret_key)]
                if trader is not None
                else [None]
            )
            inventory = _inventory(session, trader_id, pending_active + closed_rows)
            exc_head = get_projection_head(session, trader_id, "excursions")
            exc_rev = exc_head.input_revision if exc_head is not None else 0

        active_cursor_changed = False
        had_transient = False
        # 1. Active positions (persisted per lifecycle_id -> opened:entry_price; merged monotonically)
        for ap in pending_active:
            bf_sig = f"{ap.opened_at_ms}:{ap.entry_price}"
            interval = choose_kline_interval(ap.opened_at_ms, ts_now)
            step = kline_interval_ms(interval)
            aligned_start = (ap.opened_at_ms // step) * step
            klines = await self._fetch_klines_failover(
                proxy_urls,
                ap.symbol,
                start_ms=aligned_start,
                end_ms=ts_now,
                interval=interval,
                limit=1000,
            )
            if klines is None:
                had_transient = True
                continue
            exc = compute_excursion_from_klines(
                klines=klines,
                side=ap.position_side,
                inventory=inventory.get(ap.lifecycle_id),
                avg_cost=to_decimal(ap.entry_price),
                quantity=to_decimal(ap.quantity),
                leverage=to_decimal(ap.leverage, Decimal("1")),
                start_ms=ap.opened_at_ms,
                end_ms=ts_now,
                interval_ms=step,
            )
            if exc is None:
                done_active[ap.lifecycle_id] = bf_sig
                active_cursor_changed = True
                continue
            k_mfe_p, k_mfe_v, k_mfe_t, k_mae_p, k_mae_v, k_mae_t = exc
            with self._sf() as session, immediate_transaction(session):
                row = session.get(Position, ap.id)
                if row is not None and row.closed_at_ms == 0 and row.lifecycle_id == ap.lifecycle_id and row.entry_price == ap.entry_price:
                    mfe_p, mfe_v, mfe_t, mae_p, mae_v, mae_t = update_mfe_mae(
                        prev_mfe_pct=to_decimal(row.mfe_pct),
                        prev_mfe_pnl=to_decimal(row.mfe_pnl),
                        prev_mfe_at_ms=row.mfe_at_ms,
                        prev_mae_pct=to_decimal(row.mae_pct),
                        prev_mae_pnl=to_decimal(row.mae_pnl),
                        prev_mae_at_ms=row.mae_at_ms,
                        cur_pnl=k_mfe_v,
                        cur_pnl_pct=k_mfe_p,
                        at_ms=k_mfe_t,
                    )
                    mfe_p, mfe_v, mfe_t, mae_p, mae_v, mae_t = update_mfe_mae(
                        prev_mfe_pct=mfe_p,
                        prev_mfe_pnl=mfe_v,
                        prev_mfe_at_ms=mfe_t,
                        prev_mae_pct=mae_p,
                        prev_mae_pnl=mae_v,
                        prev_mae_at_ms=mae_t,
                        cur_pnl=k_mae_v,
                        cur_pnl_pct=k_mae_p,
                        at_ms=k_mae_t,
                    )
                    row.mfe_pct = d_str(mfe_p, 6) or "0"
                    row.mfe_pnl = d_str(mfe_v, 4) or "0"
                    row.mfe_at_ms = mfe_t
                    row.mae_pct = d_str(mae_p, 6) or "0"
                    row.mae_pnl = d_str(mae_v, 4) or "0"
                    row.mae_at_ms = mae_t
                    updated += 1
                    done_active[ap.lifecycle_id] = bf_sig
                    active_cursor_changed = True
            await asyncio.sleep(0.08)

        # 2. Historical closed positions (newest first)
        for cp in closed_rows:
            if cp.closed_at_ms <= cp.opened_at_ms:
                with self._sf() as session, immediate_transaction(session):
                    row_c = session.get(Position, cp.id)
                    if row_c is not None:
                        row_c.source = "binance_no_kline"
                continue
            if cp.closed_at_ms - cp.opened_at_ms < 60_000:
                with self._sf() as session, immediate_transaction(session):
                    row_c = session.get(Position, cp.id)
                    if row_c is not None:
                        realized = to_decimal(row_c.realized_pnl)
                        roi_val = to_decimal(row_c.roi_pct)
                        mfe_v = max(ZERO, realized)
                        row_c.mfe_pct = d_str(max(ZERO, roi_val), 2) or "0"
                        row_c.mfe_pnl = d_str(mfe_v, 4) or "0"
                        row_c.mae_pct = d_str(min(ZERO, roi_val), 2) or "0"
                        row_c.mae_pnl = d_str(min(ZERO, realized), 4) or "0"
                        row_c.mfe_capture_ratio = d_str(compute_mfe_capture_ratio(realized, mfe_v), 4)
                        row_c.mfe_at_ms = row_c.mae_at_ms = cp.closed_at_ms
                        row_c.source = "binance_short"
                        updated += 1
                continue
            interval = choose_kline_interval(cp.opened_at_ms, cp.closed_at_ms)
            step = kline_interval_ms(interval)
            aligned_start = (cp.opened_at_ms // step) * step
            klines = await self._fetch_klines_failover(
                proxy_urls,
                cp.symbol,
                start_ms=aligned_start,
                end_ms=cp.closed_at_ms,
                interval=interval,
                limit=1000,
            )
            if klines is None:
                had_transient = True
                continue
            exc = compute_excursion_from_klines(
                klines=klines,
                side=cp.position_side,
                inventory=inventory.get(cp.lifecycle_id),
                avg_cost=to_decimal(cp.entry_price),
                quantity=to_decimal(cp.max_open_interest),
                leverage=to_decimal(cp.leverage, Decimal("1")),
                start_ms=cp.opened_at_ms,
                end_ms=cp.closed_at_ms,
                interval_ms=step,
            )
            with self._sf() as session, immediate_transaction(session):
                row_c = session.get(Position, cp.id)
                if row_c is None:
                    continue
                if exc is None:
                    row_c.source = "binance_no_kline"
                else:
                    mfe_p, mfe_v, _mt, mae_p, mae_v, _at = exc
                    realized = to_decimal(row_c.realized_pnl)
                    cap = compute_mfe_capture_ratio(realized, mfe_v)
                    row_c.mfe_pct = d_str(mfe_p, 2) or "0"
                    row_c.mfe_pnl = d_str(mfe_v, 4) or "0"
                    row_c.mae_pct = d_str(mae_p, 2) or "0"
                    row_c.mae_pnl = d_str(mae_v, 4) or "0"
                    row_c.mfe_capture_ratio = d_str(cap, 4)
                    row_c.mfe_at_ms, row_c.mae_at_ms = _mt, _at
                    row_c.source = "binance_kline" if cp.lifecycle_id in inventory else "binance_kline_approx"
                    updated += 1
            await asyncio.sleep(0.08)

        if had_transient and updated == 0:
            self._mfe_cooldown_ms[trader_id] = now_ms() + KLINE_TRANSIENT_COOLDOWN_MS

        live_ids = {ap.lifecycle_id for ap in active_rows}
        pruned_active = {k: v for k, v in done_active.items() if k in live_ids}
        if active_cursor_changed or len(pruned_active) != len(done_active) or updated > 0:
            with self._sf() as session, immediate_transaction(session):
                rem_closed = (
                    session.scalar(
                        select(func.count(Position.id)).where(
                            Position.trader_id == trader_id,
                            Position.mfe_at_ms == 0,
                            Position.source == "binance",
                        )
                    )
                    or 0
                )
                cov = "complete" if (rem_closed == 0 and not had_transient) else "partial"
                advance_sync_state(
                    session,
                    trader_id,
                    "excursions",
                    "backfill",
                    cursor={"active": pruned_active},
                    coverage=cov,
                    bump_revision=(updated > 0),
                )
                if cov == "complete":
                    run = start_projection_run(
                        session,
                        trader_id,
                        "excursions",
                        algorithm_version=EXCURSIONS_ALGO_VERSION,
                        input_revision=exc_rev,
                    )
                    if run is not None:
                        publish_projection_run(
                            session,
                            run.id,
                            expected_input_revision=exc_rev,
                            result_count=updated,
                            quality={"remaining_closed": 0},
                        )
                        prune_old_runs(session, trader_id, "excursions", keep=2)
        return updated

    def sync_live_peaks(self) -> int:
        """Use the same fresh marks for the dashboard, high-water marks and alert transitions."""
        ts = now_ms()
        changed = 0
        with self._sf() as session:
            ids = session.scalars(select(Trader.id).where(
                Trader.paused.is_(False), Trader.initial_sync_done.is_(True), Trader.sync_status == "healthy",
                Trader.last_position_poll_ms >= ts - MAX_EQUITY_AGE_MS,
                Trader.last_detail_poll_ms >= ts - MAX_EQUITY_AGE_MS,
                Trader.id.in_(select(Position.trader_id).where(Position.closed_at_ms == 0)),
            )).all()
        for tid in ids:
            if is_demo_trader_id(tid):
                continue
            with self._sf() as session, immediate_transaction(session):
                trader = session.get(Trader, tid)
                if not trader or trader.paused or trader.sync_status != "healthy":
                    continue
                cursor = get_backfill_cursor(session, tid, "positions", "live") or {}
                if not cursor.get("priced"):
                    continue
                symbols = set(session.scalars(select(Position.symbol).where(
                    Position.trader_id == tid, Position.closed_at_ms == 0,
                )))
                marks = {sym: str(price) for sym in symbols if (price := self._market.get_fresh(sym)) and price > ZERO}
                if not marks or len(marks) != len(symbols):
                    continue
                portfolio, risk, valued = value_portfolio(session, trader, marks)
                changed += record_valuation(session, trader, ts, portfolio, risk, valued, live=True)
                evaluate_risk_metrics(session, trader, ts, portfolio, risk, valued)
        return changed

    async def backfill_transfer_context(self, trader_id: str, *, limit: int = 25, force: bool = False) -> int:
        """Build versioned `transfer_context` projection via order replay + 1m klines and publish with CAS."""
        if not force and now_ms() < self._transfer_cooldown_ms.get(trader_id, 0):
            return 0

        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None:
                return 0
            rules = get_effective_risk_rules(session, trader_id)
            uw_rule = rules.get("underwater_deposit_pct")
            params_src = json.dumps(
                {
                    "start_time_ms": trader.start_time_ms,
                    "uw": (
                        {
                            "enabled": uw_rule.enabled,
                            "trigger": str(uw_rule.trigger_value),
                            "version": uw_rule.version,
                        }
                        if uw_rule is not None
                        else None
                    ),
                },
                sort_keys=True,
            )
            params_hash = hashlib.sha256(params_src.encode("utf-8")).hexdigest()[:32]
            head = get_projection_head(session, trader_id, "transfer_context")
            input_rev = head.input_revision if head is not None else 0
            active_run = session.get(ProjectionRun, head.active_run_id) if (head and head.active_run_id) else None
            dirty = needs_rebuild(
                session,
                trader_id,
                "transfer_context",
                algorithm_version=TRANSFER_CONTEXT_ALGO_VERSION,
                parameters_hash=params_hash,
            )
            if not dirty and active_run is not None:
                try:
                    q_meta = json.loads(active_run.quality_json or "{}")
                except ValueError:
                    q_meta = {}
                total_tr = session.scalar(select(func.count(TransferRecord.id)).where(TransferRecord.trader_id == trader_id)) or 0
                if q_meta.get("complete") is True and active_run.result_count == total_tr:
                    return 0

            all_transfers = list(
                session.scalars(
                    select(TransferRecord)
                    .where(TransferRecord.trader_id == trader_id)
                    .order_by(TransferRecord.occurred_at_ms.asc(), TransferRecord.id.asc())
                ).all()
            )
            active_map = active_transfer_contexts(session, trader_id)
            same_base = (
                active_run is not None
                and active_run.status == "published"
                and active_run.algorithm_version == TRANSFER_CONTEXT_ALGO_VERSION
                and active_run.input_revision == input_rev
                and active_run.parameters_hash == params_hash
            )
            base_map = active_map if same_base else {}
            if not all_transfers:
                if dirty:
                    with immediate_transaction(session):
                        run = start_projection_run(
                            session,
                            trader_id,
                            "transfer_context",
                            algorithm_version=TRANSFER_CONTEXT_ALGO_VERSION,
                            input_revision=input_rev,
                            parameters_hash=params_hash,
                        )
                        if run is not None:
                            publish_projection_run(
                                session,
                                run.id,
                                expected_input_revision=input_rev,
                                result_count=0,
                                quality={"total": 0, "covered": 0, "complete": True},
                            )
                            prune_old_runs(session, trader_id, "transfer_context", keep=2)
                return 0

            missing = [tr for tr in all_transfers if tr.id not in base_map]
            if not dirty and not missing:
                return 0
            pending = missing[: max(1, limit)]
            if not pending and not dirty:
                return 0

            proxy_urls = [c.url for c in candidate_proxies_for_trader(session, trader, self._secret_key)]
            positions = list(session.scalars(select(Position).where(Position.trader_id == trader_id)))
            closed_all = [p for p in positions if p.closed_at_ms]
            inventory = _inventory(session, trader_id, positions)

        price_cache: dict[tuple[str, int], Decimal | str] = {}

        async def _price_at(sym: str, ts_ms: int) -> Decimal | str:
            minute_key = ts_ms // 60_000
            ck = (sym, minute_key)
            if ck in price_cache:
                return price_cache[ck]
            bars = await self._fetch_klines_failover(
                proxy_urls,
                sym,
                start_ms=minute_key * 60_000,
                end_ms=(minute_key + 1) * 60_000,
                interval="1m",
                limit=1,
            )
            if bars is None:
                return "transient"
            if bars and len(bars[0]) >= 5:
                px = to_decimal(bars[0][4])
                if px > ZERO:
                    price_cache[ck] = px
                    return px
            price_cache[ck] = "empty"
            return "empty"

        computed: dict[int, dict[str, Any]] = {}
        transient_skipped = 0

        for tr in pending:
            t_ms = tr.occurred_at_ms
            if tr.trans_type == "LEAD_INVEST":
                computed[tr.id] = {
                    "floating_pnl_at_time": "0",
                    "in_position_flag": False,
                    "context_tags": ["初始建仓资金"],
                    "quality": "lead_invest",
                    "rule_version": None,
                    "evidence": {"trans_type": "LEAD_INVEST"},
                }
                continue

            overlapping = [p for p in positions if p.opened_at_ms <= t_ms and (not p.closed_at_ms or t_ms < p.closed_at_ms)]
            in_pos = len(overlapping) > 0
            est_fpnl: Decimal | None = ZERO
            had_transient = False
            had_empty = False
            used_replay_syms: list[str] = []
            if in_pos:
                total_fpnl = ZERO
                all_priced = True
                for position in overlapping:
                    sym, side = position.symbol, position.position_side
                    points = inventory.get(position.lifecycle_id, [])
                    idx = bisect_right(points, t_ms, key=lambda point: point[0]) - 1
                    if idx < 0:
                        all_priced = False
                        continue
                    _, qty, entry = points[idx]
                    if entry <= ZERO or qty <= ZERO:
                        all_priced = False
                        continue
                    used_replay_syms.append(sym)
                    px_res = await _price_at(sym, t_ms)
                    if isinstance(px_res, str):
                        all_priced = False
                        if px_res == "transient":
                            had_transient = True
                        else:
                            had_empty = True
                        continue
                    diff = (px_res - entry) if side == "LONG" else (entry - px_res)
                    total_fpnl += diff * qty
                est_fpnl = total_fpnl if all_priced else None
                if tr.feed_event_id and tr.floating_pnl_at_time is not None and tr.in_position_flag:
                    est_fpnl = to_decimal(tr.floating_pnl_at_time)
                    had_transient = False

            if had_transient and not had_empty:
                transient_skipped += 1
                continue

            prev_closes = [c.closed_at_ms for c in closed_all if c.closed_at_ms <= t_ms]
            mins_since_close = (t_ms - max(prev_closes)) // 60_000 if prev_closes else None

            ev_eval = evaluate_transfer_context(
                direction=tr.direction,
                trans_type=tr.trans_type,
                amount=to_decimal(tr.amount),
                principal_before=to_decimal(tr.principal_before),
                floating_pnl=est_fpnl,
                in_position=in_pos,
                minutes_since_last_close=mins_since_close,
                underwater_deposit_rule=uw_rule,
            )
            tags = list(ev_eval.context_tags)
            if ev_eval.rule_version is not None:
                tags.append(f"规则 v{ev_eval.rule_version}")
            quality = "complete"
            if est_fpnl is None:
                quality = "no_kline" if had_empty else "incomplete_fills"
            computed[tr.id] = {
                "floating_pnl_at_time": (d_str(est_fpnl, 2) or "0") if est_fpnl is not None else None,
                "in_position_flag": in_pos,
                "context_tags": tags,
                "quality": quality,
                "rule_version": ev_eval.rule_version,
                "evidence": {
                    "overlapping_count": len(overlapping),
                    "replayed_symbols": sorted(set(used_replay_syms)),
                    "had_empty_kline": had_empty,
                },
            }
            if in_pos:
                await asyncio.sleep(0.05)

        if not computed and transient_skipped > 0:
            self._transfer_cooldown_ms[trader_id] = now_ms() + KLINE_TRANSIENT_COOLDOWN_MS
            return 0
        if not computed and not dirty:
            return 0

        merged_rows: dict[int, dict[str, Any]] = {}
        valid_ids = {tr.id for tr in all_transfers}
        for tid, prev_row in base_map.items():
            if tid in valid_ids and tid not in computed:
                merged_rows[tid] = {
                    "floating_pnl_at_time": prev_row.floating_pnl_at_time,
                    "in_position_flag": prev_row.in_position_flag,
                    "context_tags_json": prev_row.context_tags_json,
                    "quality": prev_row.quality,
                    "evidence_json": prev_row.evidence_json,
                }
        for tid, item in computed.items():
            merged_rows[tid] = {
                "floating_pnl_at_time": item["floating_pnl_at_time"],
                "in_position_flag": item["in_position_flag"],
                "context_tags_json": json.dumps(item["context_tags"], ensure_ascii=False),
                "quality": item["quality"],
                "evidence_json": json.dumps(item["evidence"], ensure_ascii=False),
            }

        covered_count = len(merged_rows)
        is_complete = covered_count >= len(all_transfers) and transient_skipped == 0
        with self._sf() as session, immediate_transaction(session):
            run = start_projection_run(
                session,
                trader_id,
                "transfer_context",
                algorithm_version=TRANSFER_CONTEXT_ALGO_VERSION,
                input_revision=input_rev,
                parameters_hash=params_hash,
            )
            if run is None:
                return 0
            existing_tids = set(
                session.scalars(select(TransferRecord.id).where(TransferRecord.trader_id == trader_id)).all()
            )
            written = 0
            for tid, vals in merged_rows.items():
                if tid not in existing_tids:
                    continue
                session.add(
                    TransferContextProjection(
                        run_id=run.id,
                        transfer_id=tid,
                        floating_pnl_at_time=vals["floating_pnl_at_time"],
                        in_position_flag=vals["in_position_flag"],
                        context_tags_json=vals["context_tags_json"],
                        quality=vals["quality"],
                        evidence_json=vals["evidence_json"],
                    )
                )
                written += 1
            published = publish_projection_run(
                session,
                run.id,
                expected_input_revision=input_rev,
                result_count=written,
                covered_from_ms=all_transfers[0].occurred_at_ms,
                covered_to_ms=all_transfers[-1].occurred_at_ms,
                quality={
                    "total": len(all_transfers),
                    "covered": written,
                    "transient_skipped": transient_skipped,
                    "complete": is_complete,
                },
                clear_dirty=is_complete,
            )
            if published:
                for tid, item in computed.items():
                    row = session.get(TransferRecord, tid)
                    if row is None:
                        continue
                    row.in_position_flag = item["in_position_flag"]
                    row.floating_pnl_at_time = item["floating_pnl_at_time"]
                    row.context_tags_json = json.dumps(item["context_tags"], ensure_ascii=False)
                    row.rule_version = item["rule_version"]
            prune_old_runs(session, trader_id, "transfer_context", keep=2)
        return len(computed) if published else 0
