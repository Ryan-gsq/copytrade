from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from ..adapters.market_ws import MarkPriceCache
from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..domain.analytics import PERFORMANCE_DAYS
from ..domain.equity import (
    ORDER_RATE_LIMIT_BACKOFF_MS,
    RECHECK_BACKOFF_MS,
    WINDOW_LOOKBACK_MS,
    WINDOW_PREV_BUFFER_MS,
    parse_strict_decimal,
)
from ..domain.identity import is_demo_trader_id
from ..domain.position_risk import Exposure, cross_liquidations
from ..domain.replay import reconstruct_hidden_positions
from ..domain.types import ZERO, d_str, to_decimal
from ..models import (
    MaintenanceSchedule,
    OrderRecord,
    Position,
    PositionReport,
    Trader,
    TransferRecord,
)
from ..ports.exchange import (
    ExchangeAdapter,
    ExchangeError,
    RateLimitError,
    RegionBlockedError,
    SourceUnavailableError,
)
from ..security import sanitize_log_text
from ..storage.dialect import insert_or_ignore
from ..storage.progress import (
    advance_sync_state,
    get_backfill_cursor,
    get_sync_state,
    increment_empty_streak,
    is_stream_complete,
    record_sync_failure,
    reset_empty_streak,
    set_backfill_cursor,
)
from ..storage.projections import mark_projection_dirty, needs_rebuild
from .backfill import DAILY_EQUITY_ALGO_VERSION, BackfillService
from .equity import (
    apply_margin_balance_observation,
    build_window_inventory_segments,
    fetch_mark_klines_for_window,
    recompute_wallet_balance,
    reconcile_partial_report_settlements,
    sync_estimated_balance,
)
from .ingest import (
    ingest_copyist_snapshot,
    ingest_position_snapshot,
    ingest_transfers,
    replay_history,
    update_close_event,
)
from .ledger import (
    order_facts,
    pending_close,
    prune_old_poll_snapshots,
    rebuild_operations,
    reconcile_report,
)
from .position_risk import load_schedules, refresh_transfer_principals
from .proxy import ResolvedProxy, candidate_proxies_for_trader, record_proxy_failure, record_proxy_success

logger = logging.getLogger(__name__)
T = TypeVar("T")

PERFORMANCE_POLL_MS = 900_000  # 15 min
COPIER_POLL_MS = 1_200_000  # 20 min


class CollectorService:
    """Live exchange polling with proxy failover; delegates offline projections/klines to BackfillService."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        binance: ExchangeAdapter,
        market_cache: MarkPriceCache,
    ) -> None:
        self._sf = session_factory
        self._settings = settings
        self._binance = binance
        self._market = market_cache
        self._secret_key = settings.resolved_secret_key()
        self._next_schedule_refresh_ms = 0
        self._order_locks: dict[str, asyncio.Lock] = {}
        self._mark_kline_cache: dict[tuple[str, int], tuple[Decimal, Decimal]] = {}
        self._backfill = BackfillService(session_factory, binance, market_cache, self._secret_key)

    def _order_lock(self, trader_id: str) -> asyncio.Lock:
        lock = self._order_locks.get(trader_id)
        if lock is None:
            lock = asyncio.Lock()
            self._order_locks[trader_id] = lock
        return lock

    async def backfill_mfe_mae(self, trader_id: str, *, closed_limit: int = 20, force: bool = False) -> int:
        return await self._backfill.backfill_mfe_mae(trader_id, closed_limit=closed_limit, force=force)

    async def backfill_transfer_context(self, trader_id: str, *, limit: int = 25, force: bool = False) -> int:
        return await self._backfill.backfill_transfer_context(trader_id, limit=limit, force=force)

    def sync_live_peaks(self) -> int:
        return self._backfill.sync_live_peaks()

    async def _refresh_maintenance_schedules(self, trader_id: str) -> None:
        # The public response covers every symbol. Refresh once per worker, outside the position transaction.
        ts = now_ms()
        if ts < self._next_schedule_refresh_ms:
            return
        self._next_schedule_refresh_ms = ts + 60_000
        try:
            schedules, _, _ = await self._call_with_failover(
                trader_id, lambda p: self._binance.get_maintenance_schedules(proxy_url=p.url),
            )
            with self._sf() as session, immediate_transaction(session):
                existing = {row.symbol: row for row in session.scalars(select(MaintenanceSchedule))}
                for symbol, tiers in schedules.items():
                    row = existing.get(symbol)
                    if row is None:
                        row = MaintenanceSchedule(symbol=symbol)
                        session.add(row)
                    row.tiers_json = json.dumps(tiers, default=str)
                    row.fetched_at_ms = ts
            self._next_schedule_refresh_ms = ts + 3_600_000
        except Exception as exc:
            logger.warning("Maintenance schedule refresh failed: %s", type(exc).__name__)

    async def _call_with_failover(
        self,
        trader_id: str,
        fn: Callable[[ResolvedProxy], Awaitable[tuple[T, int]]],
    ) -> tuple[T, ResolvedProxy, int]:
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None:
                raise SourceUnavailableError("组合已移除")
            candidates = candidate_proxies_for_trader(session, trader, self._secret_key)

        last_exc: Exception | None = None
        for proxy in candidates:
            try:
                result, latency = await fn(proxy)
                with self._sf() as session, immediate_transaction(session):
                    record_proxy_success(session, proxy.id, latency)
                    t = session.get(Trader, trader_id)
                    if t is not None:
                        t.active_proxy_name = proxy.name
                        t.active_proxy_latency_ms = latency
                return result, proxy, latency
            except RateLimitError as exc:
                last_exc = exc
                with self._sf() as session, immediate_transaction(session):
                    record_proxy_failure(
                        session, proxy.id, str(exc), count_toward_circuit=(not exc.per_portfolio)
                    )
                if exc.per_portfolio:
                    # Per-portfolio 11012005 cooldown should not burn through backup proxies
                    raise
            except (RegionBlockedError, SourceUnavailableError) as exc:
                last_exc = exc
                with self._sf() as session, immediate_transaction(session):
                    record_proxy_failure(session, proxy.id, str(exc), count_toward_circuit=True)
                continue
        raise last_exc or SourceUnavailableError("所有可用线路均失败")

    def _mark_stale(self, trader_id: str, error: str) -> None:
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is None or t.paused:
                return
            t.last_error = sanitize_log_text(error)[:480]
            if t.last_trusted_at_ms is not None:
                t.sync_status = "stale"

    async def poll_live(self, trader_id: str) -> None:
        """Fast live-monitoring cycle with 4 independent per-trader polling intervals."""
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None or trader.paused or is_demo_trader_id(trader.id) or not trader.initial_sync_done:
                return
            portfolio_id = trader.portfolio_id
            force_ts = trader.force_refresh_requested_at_ms
            force = force_ts is not None
            pos_show = trader.position_show
            poll_ms = max(5, trader.poll_interval_seconds) * 1000
            transfer_ms = max(10, trader.transfer_interval_seconds) * 1000
            history_ms = max(30, trader.history_interval_seconds) * 1000
            equity_ms = max(60, trader.equity_interval_seconds) * 1000
            ts = now_ms()

            ord_state = get_sync_state(session, trader_id, "orders", "live")
            ord_not_backed_off = ord_state is None or not ord_state.next_due_ms or ts >= ord_state.next_due_ms
            hist_state = get_sync_state(session, trader_id, "position_history", "live")
            last_hist_ms = hist_state.last_success_ms or 0 if hist_state else 0
            eq_state = get_sync_state(session, trader_id, "equity", "live")
            eq_recheck_due = bool(
                trader.equity_suspect and eq_state and eq_state.next_due_ms and ts >= eq_state.next_due_ms
            )

            due_detail = force or eq_recheck_due or (ts - trader.last_detail_poll_ms >= equity_ms)
            due_pos = force or (ts - trader.last_position_poll_ms >= poll_ms)
            due_order = (force or eq_recheck_due or (ts - trader.last_order_poll_ms >= poll_ms)) and (force or ord_not_backed_off)
            due_transfer = force or eq_recheck_due or (ts - trader.last_transfer_poll_ms >= transfer_ms)
            due_history = force or eq_recheck_due or (ts - last_hist_ms >= history_ms)

        if due_order:
            await self._sync_orders(trader_id, portfolio_id, max_pages=2, head_only=True, force=force)
        # If both history and transfers are due, run position_history first so overlap & settlements are fresh.
        if due_history:
            await self._sync_position_history(trader_id, portfolio_id, max_pages=3)
        if due_transfer:
            await self._sync_transfers(trader_id, portfolio_id, max_pages=3, historical=False)
        if due_pos or due_order or due_detail or due_history:
            await self._sync_positions(trader_id, portfolio_id, pos_show=pos_show, historical=False)
        if due_detail:
            pos_show, _ = await self._sync_detail(trader_id, portfolio_id, recheck=eq_recheck_due)
        if force and force_ts is not None:
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None and t.force_refresh_requested_at_ms == force_ts:
                    t.force_refresh_requested_at_ms = None
                    perf_state = get_sync_state(session, trader_id, "performance", "backfill")
                    if perf_state is not None and (perf_state.last_success_ms or 0) < force_ts:
                        perf_state.next_due_ms = 0

    async def poll_backfill(self, trader_id: str) -> None:
        """Background backfill cycle (initial sync, deep order pagination, perf/chart, copiers, projections, klines)."""
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None or trader.paused or is_demo_trader_id(trader.id):
                return
            portfolio_id = trader.portfolio_id
            initial_done = trader.initial_sync_done
            ts = now_ms()
            due_copier = ts - trader.last_copier_poll_ms >= COPIER_POLL_MS
            perf_state = get_sync_state(session, trader_id, "performance", "backfill")
            due_perf = (
                trader.force_refresh_requested_at_ms is not None
                or perf_state is None
                or not perf_state.next_due_ms
                or ts >= perf_state.next_due_ms
            )
            ord_state = get_sync_state(session, trader_id, "orders", "live")
            ord_not_backed_off = ord_state is None or not ord_state.next_due_ms or ts >= ord_state.next_due_ms
            orders_incomplete = not is_stream_complete(session, trader_id, "orders", "backfill") and ord_not_backed_off
            need_eq = needs_rebuild(session, trader_id, "daily_equity", algorithm_version=DAILY_EQUITY_ALGO_VERSION)

        if not initial_done:
            await self._initial_backfill(trader_id, portfolio_id)
            return

        if orders_incomplete:
            await self._sync_orders(trader_id, portfolio_id, max_pages=5)
        if due_perf:
            await self._sync_performance_and_chart(trader_id, portfolio_id)
        if due_copier:
            await self._sync_copiers(trader_id, portfolio_id)
        if need_eq:
            self._backfill.rebuild_daily_equity(trader_id)
        await self._backfill.backfill_mfe_mae(trader_id, closed_limit=20)
        await self._backfill.backfill_transfer_context(trader_id, limit=25)

    async def poll_trader(self, trader_id: str) -> None:
        await self.poll_live(trader_id)
        await self.poll_backfill(trader_id)

    async def _initial_backfill(self, trader_id: str, portfolio_id: str) -> None:
        logger.info("Starting initial backfill for %s", trader_id)
        try:
            self._set_progress(trader_id, "同步组合详情")
            pos_show, ok_detail = await self._sync_detail(trader_id, portfolio_id, calibrate=False)

            self._set_progress(trader_id, "回补历史仓位")
            await self._sync_position_history(trader_id, portfolio_id, max_pages=5)

            self._set_progress(trader_id, "回补买卖成交记录")
            await self._sync_orders(trader_id, portfolio_id, max_pages=10)

            self._set_progress(trader_id, "建立当前持仓基线")
            ok_pos = await self._sync_positions(trader_id, portfolio_id, pos_show=pos_show, historical=True)

            self._set_progress(trader_id, "回补完整出入金")
            await self._sync_transfers(trader_id, portfolio_id, max_pages=10, historical=False)

            with self._sf() as session, immediate_transaction(session):
                trader = session.get(Trader, trader_id)
                if trader:
                    rebuild_operations(session, trader)
                    reconcile_partial_report_settlements(session, trader.id)

            if ok_detail:
                if ok_pos:
                    self._set_progress(trader_id, "校准账户权益")
                    pos_show, ok_detail = await self._sync_detail(trader_id, portfolio_id, calibrate=True)
                await self._sync_performance_and_chart(trader_id, portfolio_id)
            self._set_progress(trader_id, "拉取跟单者快照")
            await self._sync_copiers(trader_id, portfolio_id)

            self._set_progress(trader_id, "回补 MFE / MAE 与出入金上下文")
            await self._backfill.backfill_mfe_mae(trader_id, closed_limit=40, force=True)
            self._backfill.rebuild_daily_equity(trader_id)
            await self._backfill.backfill_transfer_context(trader_id, limit=40, force=True)

            if not (ok_detail and ok_pos):
                self._mark_stale(trader_id, "首次同步必要接口（详情或持仓）失败，稍后自动重试")
                self._set_progress(trader_id, "部分接口失败，等待重试")
                return

            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.initial_sync_done = True
                    t.backfill_progress = None
                    t.force_refresh_requested_at_ms = None
                    t.last_trusted_at_ms = now_ms()
                    if not t.paused:
                        t.sync_status = "healthy"
        except Exception as exc:
            logger.warning("Initial backfill failed for %s: %s", trader_id, exc)
            self._mark_stale(trader_id, str(exc))
            self._set_progress(trader_id, f"回补重试中: {str(exc)[:40]}")

    def _set_progress(self, trader_id: str, label: str | None) -> None:
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is not None:
                t.backfill_progress = label

    async def _sync_detail(
        self, trader_id: str, portfolio_id: str, *, calibrate: bool = True, recheck: bool = False,
    ) -> tuple[bool, bool]:
        """Lightweight single-request detail poll driving raw marginBalance & wallet calibration."""
        try:
            detail, proxy, _ = await self._call_with_failover(
                trader_id, lambda p: self._binance.get_detail(portfolio_id, proxy_url=p.url)
            )
        except Exception as exc:
            self._mark_stale(trader_id, str(exc))
            with self._sf() as session:
                with immediate_transaction(session):
                    ts_err = now_ms()
                    record_sync_failure(session, trader_id, "detail", "live", error_code=type(exc).__name__, at_ms=ts_err)
                    if recheck:
                        eq_state = get_sync_state(session, trader_id, "equity", "live")
                        if eq_state is not None:
                            try:
                                eq_cursor = json.loads(eq_state.cursor_json) if eq_state.cursor_json else {}
                            except ValueError:
                                eq_cursor = {}
                            if not isinstance(eq_cursor, dict):
                                eq_cursor = {}
                            next_step = min(int(eq_cursor.get("backoff_step") or 0) + 1, len(RECHECK_BACKOFF_MS))
                            eq_state.cursor_json = json.dumps({**eq_cursor, "backoff_step": next_step}, ensure_ascii=False)
                            eq_state.next_due_ms = ts_err + RECHECK_BACKOFF_MS[next_step - 1]
                            eq_state.last_attempt_ms = ts_err
                t = session.get(Trader, trader_id)
                return (bool(t.position_show) if t else True), False

        ts = now_ms()
        pos_show = bool(detail.get("positionShow", True))
        raw_margin = parse_strict_decimal(detail.get("marginBalance"))

        # Prepare window inventory segments & fetch 1m mark klines OUTSIDE DB write transactions.
        need_calibration = False
        need_recheck = False
        segments: list[tuple[int, int, dict[tuple[str, str], tuple[Decimal, Decimal]]]] = []
        win_symbols: set[str] = set()
        is_flat_window = False
        win_start = ts - WINDOW_LOOKBACK_MS
        if calibrate and raw_margin is not None:
            with self._sf() as session:
                t = session.get(Trader, trader_id)
                if t is None:
                    return pos_show, False
                prev_raw = parse_strict_decimal(t.margin_balance)
                has_prior = t.last_detail_poll_ms > 0 and t.wallet_anchor is not None
                if has_prior and prev_raw is not None and raw_margin == prev_raw:
                    if t.equity_suspect and recheck:
                        need_recheck = True
                else:
                    need_calibration = True
                    prev_changed = t.margin_balance_changed_at_ms
                    win_start = (
                        max(ts - WINDOW_LOOKBACK_MS, prev_changed - WINDOW_PREV_BUFFER_MS)
                        if prev_changed is not None
                        else ts - WINDOW_LOOKBACK_MS
                    )
                    segments, win_symbols, is_flat_window = build_window_inventory_segments(
                        session, trader_id, win_start, ts,
                    )

        mark_series: dict[str, list[tuple[int, Decimal, Decimal]]] = {}
        if need_calibration and win_symbols and not is_flat_window:
            mark_series = await fetch_mark_klines_for_window(
                win_symbols,
                win_start,
                ts,
                self._binance,
                self._market,
                self._mark_kline_cache,
                proxy_url=proxy.url,
            )

        current_marks = self._market.snapshot()
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is None:
                return pos_show, False
            t.nickname = str(detail.get("nickname") or t.nickname)
            t.avatar_url = detail.get("avatarUrl") or t.avatar_url
            t.portfolio_type = str(detail.get("portfolioType") or t.portfolio_type or "PUBLIC")
            t.position_show = pos_show
            t.sign_tradfi = bool(detail.get("signTradFi", False))
            t.close_lead_count = int(detail.get("closeLeadCount") or 0)
            t.profit_sharing_rate = d_str(to_decimal(detail.get("profitSharingRate")), 2) or "0"
            t.description = detail.get("descTranslate") or detail.get("description") or t.description
            if detail.get("startTime"):
                t.start_time_ms = int(detail["startTime"])
            t.copy_aum = d_str(to_decimal(detail.get("copyAum") or detail.get("aumAmount")), 2) or t.copy_aum
            t.copier_pnl = d_str(to_decimal(detail.get("copierPnl")), 2) or t.copier_pnl
            t.current_copy_count = int(detail.get("currentCopyCount") or 0)
            t.max_copy_count = int(detail.get("finalEffectiveMaxCopyCount") or detail.get("maxCopyCount") or 0)
            t.total_copy_count = int(detail.get("totalCopyCount") or 0)

            if not calibrate and raw_margin is not None:
                t.margin_balance = format(raw_margin, "f")
            elif (need_calibration or need_recheck) and raw_margin is not None:
                liq_buffer: Decimal | None = None
                if need_calibration:
                    active_rows = list(
                        session.scalars(select(Position).where(Position.trader_id == trader_id, Position.closed_at_ms == 0))
                    )
                    if active_rows:
                        exposures = {
                            (p.symbol, p.position_side): Exposure(
                                to_decimal(p.quantity), to_decimal(p.entry_price),
                                current_marks.get(p.symbol, to_decimal(p.mark_price)), p.isolated,
                            )
                            for p in active_rows
                        }
                        schedules = load_schedules(session, {p.symbol for p in active_rows})
                        risk = cross_liquidations(exposures, raw_margin, schedules)
                        if risk.maintenance is not None:
                            liq_buffer = raw_margin - risk.maintenance
                apply_margin_balance_observation(
                    session,
                    t,
                    raw_margin_balance=raw_margin,
                    observed_at_ms=ts,
                    mark_series=mark_series,
                    current_marks=current_marks,
                    liquidation_buffer=liq_buffer,
                    segments=segments,
                    is_flat_window=is_flat_window,
                    recheck=need_recheck,
                )

            t.last_detail_poll_ms = ts
            prune_old_poll_snapshots(session, trader_id)
            advance_sync_state(session, trader_id, "detail", "live", at_ms=ts)
        return pos_show, True

    async def _sync_performance_and_chart(self, trader_id: str, portfolio_id: str) -> bool:
        """Heavy 15-minute poll: 4 performance windows + 180D chart-data; marks daily_equity dirty."""
        try:
            chart_rows, _, _ = await self._call_with_failover(
                trader_id, lambda p: self._binance.get_chart_data(portfolio_id, data_type="PNL", time_range="180D", proxy_url=p.url)
            )
        except Exception as exc:
            logger.warning("Chart refresh failed for %s: %s", trader_id, type(exc).__name__)
            chart_rows = []

        performance: dict[str, dict[str, Any]] = {}
        for period in PERFORMANCE_DAYS:
            async def fetch_performance(proxy: ResolvedProxy, period: str = period) -> tuple[dict[str, Any], int]:
                return await self._binance.get_performance(portfolio_id, time_range=period, proxy_url=proxy.url)

            try:
                data, _, _ = await self._call_with_failover(trader_id, fetch_performance)
            except ExchangeError as exc:
                logger.warning("Performance refresh failed for %s: %s", period, type(exc).__name__)
                if isinstance(exc, RateLimitError):
                    break
                continue
            if data.get("timeRange", period) == period and all(data.get(k) not in (None, "") for k in ("pnl", "roi")):
                performance[period] = data

        ts = now_ms()
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is None:
                return False
            prev_perf: dict[str, Any] = {}
            if t.performance_json:
                try:
                    loaded = json.loads(t.performance_json)
                    if isinstance(loaded, dict):
                        prev_perf = loaded
                except ValueError:
                    prev_perf = {}
            if perf_30 := performance.get("30D"):
                t.pnl_30d = d_str(to_decimal(perf_30.get("pnl")), 2) or t.pnl_30d
            effective_chart = chart_rows if chart_rows else (prev_perf.get("chart_pnl") or [])
            has_chart = bool(effective_chart)
            t.performance_json = json.dumps(
                {**prev_perf, **performance, "chart_pnl": effective_chart},
                default=str,
            )
            advance_sync_state(
                session, trader_id, "performance", "backfill",
                next_due_ms=ts + PERFORMANCE_POLL_MS, at_ms=ts, bump_revision=bool(performance or chart_rows),
            )
            if has_chart:
                mark_projection_dirty(session, trader_id, "daily_equity")
        return bool(performance or chart_rows)

    async def _sync_detail_and_chart(
        self, trader_id: str, portfolio_id: str, *, calibrate: bool = True,
    ) -> tuple[bool, bool]:
        """Compatibility wrapper running lightweight detail followed by performance & chart sync."""
        pos_show, ok_detail = await self._sync_detail(trader_id, portfolio_id, calibrate=calibrate)
        if ok_detail:
            await self._sync_performance_and_chart(trader_id, portfolio_id)
        return pos_show, ok_detail

    def _load_bounded_orders(
        self,
        session: Session,
        trader_id: str,
        *,
        relevant_symbols: set[str],
        sym_cutoffs: dict[str, int],
        last_order_id: int,
    ) -> list[dict[str, Any]]:
        if not relevant_symbols:
            return []
        conds = []
        for sym in sorted(relevant_symbols):
            cutoff = sym_cutoffs.get(sym, 0)
            if cutoff > 0:
                conds.append(and_(OrderRecord.symbol == sym, OrderRecord.order_update_time_ms >= cutoff))
            else:
                conds.append(OrderRecord.symbol == sym)
        if last_order_id > 0:
            conds.append(OrderRecord.id > last_order_id)
        rows = session.scalars(
            select(OrderRecord)
            .where(OrderRecord.trader_id == trader_id, or_(*conds))
            .order_by(OrderRecord.order_update_time_ms.asc(), OrderRecord.id.asc())
        ).all()
        return order_facts(list(rows))

    async def _sync_positions(self, trader_id: str, portfolio_id: str, *, pos_show: bool, historical: bool) -> bool:
        await self._refresh_maintenance_schedules(trader_id)
        ts = now_ms()
        untrusted_syms: set[str] = set()
        orders_dicts: list[dict[str, Any]] | None = None
        try:
            if pos_show:
                async def _fetch_pos(p: ResolvedProxy) -> tuple[tuple[Any, set[str]], int]:
                    items, one_way, lat = await self._binance.get_positions(portfolio_id, proxy_url=p.url)
                    return (items, one_way), lat

                (items, one_way), _, _ = await self._call_with_failover(trader_id, _fetch_pos)
                if not items and not historical:
                    with self._sf() as session:
                        prev_count = session.scalar(
                            select(func.count(Position.id)).where(Position.closed_at_ms == 0, Position.trader_id == trader_id)
                        ) or 0
                        st = get_sync_state(session, trader_id, "positions", "live")
                        streak = st.empty_streak if st is not None else 0
                    if prev_count > 0 and streak < 1:
                        with self._sf() as session, immediate_transaction(session):
                            increment_empty_streak(session, trader_id, "positions", "live")
                        logger.info("Empty position snapshot for %s (prev=%d); awaiting 2nd poll to confirm close", trader_id, prev_count)
                        return True
                with self._sf() as session, immediate_transaction(session):
                    reset_empty_streak(session, trader_id, "positions", "live")
                eval_risk = True
            else:
                with self._sf() as session:
                    payload = PositionReport.payload_json
                    ph_rows = [json.loads(raw) for raw in session.scalars(select(payload).where(
                        PositionReport.trader_id == trader_id,
                        func.lower(func.json_extract(payload, "$.status")) == "partially closed",
                    ))]
                    order_state = get_sync_state(session, trader_id, "orders", "live")
                    if order_state is None or order_state.failure_count:
                        raise SourceUnavailableError("等待成交记录同步成功后再推算隐藏持仓")
                    trader = session.get(Trader, trader_id)
                    proxy_urls: list[str | None] = (
                        [c.url for c in candidate_proxies_for_trader(session, trader, self._secret_key)]
                        if trader is not None
                        else [None]
                    )
                    active_rows = list(
                        session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader_id)).all()
                    )
                    active_symbols = {p.symbol.upper() for p in active_rows}
                    active_opened: dict[str, int] = {}
                    for p in active_rows:
                        su = p.symbol.upper()
                        active_opened[su] = min(active_opened.get(su, p.opened_at_ms), p.opened_at_ms)

                    closed_rows = list(
                        session.scalars(
                            select(Position).where(
                                Position.trader_id == trader_id,
                                Position.closed_at_ms > 0, Position.source.like("binance%"),
                            )
                        ).all()
                    )
                    last_closed_sym: dict[str, int] = {}
                    last_closed_key: dict[tuple[str, str], int] = {}
                    last_lev_sym: dict[str, Decimal] = {}
                    closed_windows_sym: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
                    for c in sorted(closed_rows, key=lambda x: x.closed_at_ms):
                        su = c.symbol.upper()
                        if c.closed_at_ms > last_closed_sym.get(su, 0):
                            last_closed_sym[su] = c.closed_at_ms
                        k = (su, c.position_side)
                        if c.closed_at_ms > last_closed_key.get(k, 0):
                            last_closed_key[k] = c.closed_at_ms
                        closed_windows_sym[su].append((c.opened_at_ms, c.closed_at_ms, c.position_side))
                        lv = to_decimal(c.leverage)
                        if lv > ZERO:
                            last_lev_sym[su] = lv

                    for active in active_rows:
                        report = pending_close(session, active)
                        if report:
                            symbol, side = active.symbol, active.position_side
                            closed = int(report["closed"])
                            last_closed_sym[symbol] = max(last_closed_sym.get(symbol, 0), closed)
                            last_closed_key[symbol, side] = max(last_closed_key.get((symbol, side), 0), closed)
                            closed_windows_sym[symbol].append((int(report["opened"]), closed, side))
                            closed_windows_sym[symbol].sort(key=lambda window: window[1])
                    pos_cursor = get_backfill_cursor(session, trader_id, "positions", "live") or {}
                    last_order_id = int(pos_cursor.get("order_id") or 0)
                    orders_complete = is_stream_complete(session, trader_id, "orders", "backfill")
                    min_ord_ms, total_ord_count = session.execute(
                        select(func.min(OrderRecord.order_update_time_ms), func.count(OrderRecord.id))
                        .where(OrderRecord.trader_id == trader_id)
                    ).one()
                    oldest_ord = (
                        int(min_ord_ms)
                        if (min_ord_ms is not None and (int(total_ord_count or 0) >= 200 or not orders_complete))
                        else None
                    )
                    pc_opened: dict[str, int] = {}
                    for r in ph_rows:
                        if str(r.get("status") or "").lower() != "partially closed":
                            continue
                        su = str(r.get("symbol") or "").strip().upper()
                        if not su:
                            continue
                        op = int(r.get("opened") or 0)
                        pc_opened[su] = min(pc_opened.get(su, op), op) if op > 0 else 0

                    sym_stats = session.execute(
                        select(OrderRecord.symbol, func.max(OrderRecord.order_update_time_ms), func.max(OrderRecord.id))
                        .where(OrderRecord.trader_id == trader_id)
                        .group_by(OrderRecord.symbol)
                    ).all()
                    relevant_symbols = active_symbols | set(pc_opened) | {
                        str(sym).upper()
                        for sym, max_ut, max_id in sym_stats
                        if int(max_id or 0) > last_order_id or int(max_ut or 0) >= last_closed_sym.get(str(sym).upper(), 0)
                    }
                    sym_cutoffs: dict[str, int] = {}
                    for sym in relevant_symbols:
                        wins = closed_windows_sym.get(sym, [])
                        if not wins:
                            sym_cutoffs[sym] = 0
                            continue
                        anchors = [wins[-2][0] if len(wins) >= 2 else wins[0][0]]
                        if sym in active_opened and active_opened[sym] > 0:
                            anchors.append(active_opened[sym])
                        if sym in pc_opened and pc_opened[sym] > 0:
                            anchors.append(pc_opened[sym])
                        sym_cutoffs[sym] = max(0, min(anchors) - 60_000)

                    orders_dicts = self._load_bounded_orders(
                        session,
                        trader_id,
                        relevant_symbols=relevant_symbols,
                        sym_cutoffs=sym_cutoffs,
                        last_order_id=last_order_id,
                    )

                syms_needed = list(
                    active_symbols
                    | set(pc_opened)
                    | {str(o["symbol"]).upper() for o in orders_dicts[-200:]}
                )
                await self._market.ensure_fresh(syms_needed, self._binance, max_age_ms=2000, proxy_urls=proxy_urls)
                prices = self._market.snapshot()
                items, one_way = reconstruct_hidden_positions(
                    ph_rows,
                    prices,
                    orders=orders_dicts,
                    last_all_closed_by_symbol=last_closed_sym,
                    last_all_closed_by_key=last_closed_key,
                    last_leverage_by_symbol=last_lev_sym,
                    closed_windows_by_symbol=closed_windows_sym,
                    oldest_order_ms=oldest_ord,
                    untrusted_out=untrusted_syms,
                )
                # If a bounded symbol had >2 chained flip cycles, retry once with full orders for that symbol
                retry_syms = {s for s in untrusted_syms if sym_cutoffs.get(s, 0) > 0}
                if retry_syms:
                    for s in retry_syms:
                        sym_cutoffs[s] = 0
                    with self._sf() as session:
                        orders_dicts = self._load_bounded_orders(
                            session,
                            trader_id,
                            relevant_symbols=relevant_symbols,
                            sym_cutoffs=sym_cutoffs,
                            last_order_id=last_order_id,
                        )
                    untrusted_syms.clear()
                    items, one_way = reconstruct_hidden_positions(
                        ph_rows,
                        prices,
                        orders=orders_dicts,
                        last_all_closed_by_symbol=last_closed_sym,
                        last_all_closed_by_key=last_closed_key,
                        last_leverage_by_symbol=last_lev_sym,
                        closed_windows_by_symbol=closed_windows_sym,
                        oldest_order_ms=oldest_ord,
                        untrusted_out=untrusted_syms,
                    )
                eval_risk = orders_complete and all(
                    (self._market.get_fresh(item.symbol) or ZERO) > ZERO for item in items
                )
                # Ensure mark-price freshness covers ALL reconstructed open position symbols.
                missing_item_syms = sorted({
                    item.symbol.upper()
                    for item in items
                    if item.symbol.upper() not in set(syms_needed) or (self._market.get_fresh(item.symbol) or ZERO) <= ZERO
                })
                if missing_item_syms:
                    await self._market.ensure_fresh(
                        missing_item_syms, self._binance, max_age_ms=2000, proxy_urls=proxy_urls,
                    )
                    refreshed = self._market.snapshot()
                    updated_items = []
                    for item in items:
                        mp = refreshed.get(item.symbol) or ZERO
                        if mp > ZERO and mp != item.mark_price:
                            upnl = (mp - item.entry_price) * item.quantity if item.position_side == "LONG" else (item.entry_price - mp) * item.quantity
                            updated_items.append(
                                type(item)(
                                    symbol=item.symbol,
                                    position_side=item.position_side,
                                    quantity=item.quantity,
                                    entry_price=item.entry_price,
                                    mark_price=mp,
                                    leverage=item.leverage,
                                    isolated=item.isolated,
                                    unrealized_pnl=upnl,
                                    notional_value=item.quantity * mp,
                                    is_estimated=item.is_estimated,
                                    opened_at_ms=item.opened_at_ms,
                                )
                            )
                        else:
                            updated_items.append(item)
                    items = updated_items
                    eval_risk = orders_complete and all(
                        (self._market.get_fresh(item.symbol) or ZERO) > ZERO for item in items
                    )

            with self._sf() as session:
                ingest_position_snapshot(
                    session,
                    trader_id=trader_id,
                    items=items,
                    one_way_symbols=one_way,
                    at_ms=ts,
                    historical=historical,
                    replay_orders=orders_dicts,
                    evaluate_risk=eval_risk,
                    untrusted_symbols=untrusted_syms,
                )
            return True
        except Exception as exc:
            with self._sf() as session, immediate_transaction(session):
                reset_empty_streak(session, trader_id, "positions", "live")
                record_sync_failure(session, trader_id, "positions", "live", error_code=type(exc).__name__)
            self._mark_stale(trader_id, str(exc))
            return False

    async def _sync_transfers(self, trader_id: str, portfolio_id: str, *, max_pages: int, historical: bool) -> None:
        all_facts = []
        seen_counts: dict[str, int] = defaultdict(int)
        try:
            with self._sf() as session:
                existing_count = session.scalar(
                    select(func.count(TransferRecord.id)).where(TransferRecord.trader_id == trader_id)
                ) or 0
            for page in range(1, max_pages + 1):
                async def _fetch(p: ResolvedProxy, pg: int = page) -> tuple[tuple[list[Any], int], int]:
                    facts, total, lat = await self._binance.get_transfers(
                        portfolio_id, page_number=pg, page_size=50, proxy_url=p.url, seen_counts=seen_counts
                    )
                    return (facts, total), lat

                (facts, total), _, _ = await self._call_with_failover(trader_id, _fetch)
                if not facts:
                    break
                all_facts.extend(facts)
                if not historical and existing_count > 0:
                    with self._sf() as session:
                        known = set(session.scalars(select(TransferRecord.source_id).where(
                            TransferRecord.trader_id == trader_id,
                            TransferRecord.source_id.in_([f.source_id for f in facts]),
                        )))
                    if all(f.source_id in known for f in facts):
                        break
                if len(all_facts) >= total:
                    break
                await asyncio.sleep(0.4)
            with self._sf() as session:
                total_inserted = ingest_transfers(session, trader_id=trader_id, facts=all_facts, historical=historical)
                with immediate_transaction(session):
                    t = session.get(Trader, trader_id)
                    if t is not None:
                        t.last_transfer_poll_ms = now_ms()
                    advance_sync_state(session, trader_id, "transfers", "live", bump_revision=(total_inserted > 0))
                    if total_inserted > 0:
                        mark_projection_dirty(session, trader_id, "daily_equity")
                        mark_projection_dirty(session, trader_id, "transfer_context")
        except Exception as exc:
            with self._sf() as session, immediate_transaction(session):
                record_sync_failure(session, trader_id, "transfers", "live", error_code=type(exc).__name__)
            logger.debug("Transfer poll failed for %s: %s", trader_id, exc)

    async def _sync_orders(
        self,
        trader_id: str,
        portfolio_id: str,
        *,
        max_pages: int | None = None,
        head_only: bool = False,
        force: bool = False,
    ) -> None:
        """Incrementally pull buy/sell order fills with per-trader lock and resumable cursors."""
        async with self._order_lock(trader_id):
            await self._sync_orders_locked(
                trader_id, portfolio_id, max_pages=max_pages, head_only=head_only, force=force,
            )

    async def _sync_orders_locked(
        self,
        trader_id: str,
        portfolio_id: str,
        *,
        max_pages: int | None = None,
        head_only: bool = False,
        force: bool = False,
    ) -> None:
        with self._sf() as session:
            existing_count = session.scalar(select(func.count(OrderRecord.id)).where(OrderRecord.trader_id == trader_id)) or 0
            complete = is_stream_complete(session, trader_id, "orders", "backfill")
            saved_raw = get_backfill_cursor(session, trader_id, "orders", "backfill")
            saved_cursor: str | None = saved_raw if isinstance(saved_raw, str) and saved_raw else None
            live = get_sync_state(session, trader_id, "orders", "live")
            covered_to = live.covered_to_ms if live else None
            resume = get_backfill_cursor(session, trader_id, "orders", "live")
        pages = max_pages if max_pages is not None else 10
        page_size = 200 if (existing_count == 0 or not complete) else 100
        exhausted = False
        total_inserted = 0
        min_ut: int | None = None
        max_ut: int | None = None

        def _ingest_rows(session: Session, rows: list[dict[str, Any]]) -> int:
            nonlocal min_ut, max_ut
            seen_counts: dict[str, int] = defaultdict(int)
            inserted = 0
            trader = session.get(Trader, trader_id)
            historical_pnl = ZERO
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sym = str(r.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                side = str(r.get("side") or "").strip().upper()
                pos_side = str(r.get("positionSide") or "BOTH").strip().upper()
                if side not in ("BUY", "SELL") or pos_side not in ("LONG", "SHORT", "BOTH"):
                    raise SourceUnavailableError("成交方向无效，等待下一轮同步")
                otype = str(r.get("type") or "LIMIT").strip().upper()
                qty = to_decimal(r.get("executedQty"))
                price = to_decimal(r.get("avgPrice"))
                pnl = to_decimal(r.get("totalPnl"))
                ot = int(r.get("orderTime") or 0)
                ut = int(r.get("orderUpdateTime") or ot)
                if ut <= 0 or qty <= ZERO:
                    continue
                min_ut = ut if min_ut is None else min(min_ut, ut)
                max_ut = ut if max_ut is None else max(max_ut, ut)
                sig = f"{ut}|{ot}|{sym}|{side}|{pos_side}|{otype}|{qty}|{price}|{pnl}"
                seen_counts[sig] += 1
                source_id = hashlib.sha256(f"{sig}#{seen_counts[sig]}".encode()).hexdigest()[:24]
                stmt = insert_or_ignore(
                    session,
                    OrderRecord,
                    values={
                        "trader_id": trader_id,
                        "source_id": source_id,
                        "symbol": sym,
                        "base_asset": str(r.get("baseAsset") or "") or None,
                        "quote_asset": str(r.get("quoteAsset") or "USDT") or "USDT",
                        "side": side,
                        "position_side": pos_side,
                        "order_type": otype,
                        "executed_qty": d_str(qty) or "0",
                        "avg_price": d_str(price) or "0",
                        "quote_value": d_str(qty * price) or "0",
                        "realized_pnl": d_str(pnl) or "0",
                        "order_time_ms": ot if ot > 0 else ut,
                        "order_update_time_ms": ut,
                    },
                    index_elements=["trader_id", "source_id"],
                ).returning(OrderRecord.id)
                if session.execute(stmt).first() is not None:
                    inserted += 1
                    if (
                        trader and trader.current_round and trader.current_round.estimated_at_ms is not None
                        and trader.current_round.started_at_ms <= ut <= trader.current_round.estimated_at_ms
                        and (trader.wallet_anchor_at_ms is None or ut <= trader.wallet_anchor_at_ms)
                    ):
                        historical_pnl += pnl
            if trader and inserted > 0 and trader.wallet_anchor is not None:
                recompute_wallet_balance(session, trader)
                sync_estimated_balance(session, trader)
            if trader and trader.current_round and historical_pnl:
                trader.current_round.opening_balance = d_str(to_decimal(trader.current_round.opening_balance) - historical_pnl)
                refresh_transfer_principals(session, trader)
            return inserted

        async def fetch_page(cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
            async def fetch(proxy: ResolvedProxy) -> tuple[tuple[list[dict[str, Any]], str | None], int]:
                rows, boundary, _, latency = await self._binance.get_order_history(
                    portfolio_id, page_size=page_size, index_value=cursor, proxy_url=proxy.url,
                )
                return (rows, boundary), latency

            (rows, boundary), _, _ = await self._call_with_failover(trader_id, fetch)
            if len(rows) < page_size:
                return rows, None
            if boundary and boundary.isdigit() and any(
                str(rows[-1].get(field)) == boundary for field in ("orderTime", "orderUpdateTime")
            ):
                boundary = str(int(boundary) + 1)
            if not boundary or boundary == cursor or (
                cursor and cursor.isdigit() and boundary.isdigit() and int(boundary) >= int(cursor)
            ):
                raise SourceUnavailableError("成交分页未前进，无法确认同一时刻的成交是否完整")
            return rows, boundary

        pages_used = 0
        try:
            stop_on_dup = complete or (existing_count > 0 and saved_cursor is not None)
            cursor = resume if isinstance(resume, str) else None
            while pages_used < pages:
                rows, next_cur = await fetch_page(cursor)
                pages_used += 1
                if not rows:
                    exhausted = True
                    break
                with self._sf() as session, immediate_transaction(session):
                    if session.get(Trader, trader_id) is None:
                        return
                    inserted_in_page = _ingest_rows(session, rows)
                    total_inserted += inserted_in_page
                    # Decouple gap from inserted_in_page: gap closes only when min_ut <= covered_to
                    # or the stream naturally exhausts.
                    gap = bool(next_cur and covered_to and min_ut and min_ut > covered_to)
                    if gap:
                        set_backfill_cursor(session, trader_id, "orders", "live", next_cur, coverage="partial")
                    if not complete and not stop_on_dup and next_cur and len(rows) >= page_size:
                        set_backfill_cursor(session, trader_id, "orders", "backfill", next_cur, coverage="partial")
                        saved_cursor = next_cur
                if not next_cur or len(rows) < page_size:
                    exhausted = True
                    break
                if gap and pages_used == pages:
                    raise SourceUnavailableError("成交记录尚未衔接，下一轮继续补齐")
                if not gap and stop_on_dup and inserted_in_page == 0:
                    break
                cursor = next_cur
                if pages_used < pages:
                    await asyncio.sleep(3.2)

            if not head_only and not complete and not exhausted and saved_cursor and pages_used < pages:
                bf_cursor: str | None = saved_cursor
                while pages_used < pages and bf_cursor:
                    if pages_used > 0:
                        await asyncio.sleep(3.2)

                    rows, next_cur = await fetch_page(bf_cursor)
                    pages_used += 1
                    if not rows:
                        exhausted = True
                        break
                    with self._sf() as session, immediate_transaction(session):
                        if session.get(Trader, trader_id) is None:
                            return
                        total_inserted += _ingest_rows(session, rows)
                        if next_cur and len(rows) >= page_size:
                            set_backfill_cursor(session, trader_id, "orders", "backfill", next_cur, coverage="partial")
                        else:
                            exhausted = True
                    if exhausted or not next_cur:
                        break
                    bf_cursor = next_cur

            ts_done = now_ms()
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.last_order_poll_ms = ts_done
                ord_live = advance_sync_state(
                    session,
                    trader_id,
                    "orders",
                    "live",
                    cursor=None,
                    coverage="complete",
                    covered_from_ms=min_ut,
                    covered_to_ms=session.scalar(select(func.max(OrderRecord.order_update_time_ms)).where(
                        OrderRecord.trader_id == trader_id,
                    )) if resume else max_ut,
                    at_ms=ts_done,
                    bump_revision=(total_inserted > 0),
                )
                if force and ord_live is not None:
                    ord_live.next_due_ms = None
                if exhausted:
                    advance_sync_state(
                        session,
                        trader_id,
                        "orders",
                        "backfill",
                        cursor=None,
                        covered_from_ms=min_ut,
                        covered_to_ms=max_ut,
                        coverage="complete",
                        at_ms=ts_done,
                    )
                if total_inserted > 0:
                    if t is not None and t.wallet_anchor is not None:
                        recompute_wallet_balance(session, t)
                        sync_estimated_balance(session, t)
                    mark_projection_dirty(session, trader_id, "transfer_context", from_ms=min_ut)
                    if t and t.initial_sync_done and not head_only:
                        replay_history(session, t)
        except RateLimitError as exc:
            logger.debug("Order history rate-limited for %s: %s", trader_id, exc)
            ts_done = now_ms()
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.last_order_poll_ms = ts_done
                st = get_sync_state(session, trader_id, "orders", "live")
                failures = (st.failure_count if st else 0)
                backoff_ms = ORDER_RATE_LIMIT_BACKOFF_MS[min(failures, len(ORDER_RATE_LIMIT_BACKOFF_MS) - 1)]
                record_sync_failure(
                    session, trader_id, "orders", "live",
                    error_code="RateLimitError", next_due_ms=ts_done + backoff_ms, at_ms=ts_done,
                )
                if total_inserted > 0:
                    mark_projection_dirty(session, trader_id, "transfer_context", from_ms=min_ut)
        except Exception as exc:
            with self._sf() as session, immediate_transaction(session):
                record_sync_failure(session, trader_id, "orders", "live", error_code=type(exc).__name__)
                if total_inserted > 0:
                    mark_projection_dirty(session, trader_id, "transfer_context", from_ms=min_ut)
            logger.debug("Order poll failed for %s: %s", trader_id, exc)

    async def _sync_position_history(self, trader_id: str, portfolio_id: str, *, max_pages: int) -> None:
        total_inserted = 0
        try:
            for page in range(1, max_pages + 1):
                async def _fetch(p: ResolvedProxy, pg: int = page) -> tuple[tuple[list[dict[str, Any]], int], int]:
                    rows, total, lat = await self._binance.get_position_history(portfolio_id, page_number=pg, page_size=100, proxy_url=p.url)
                    return (rows, total), lat

                (rows, total), _, _ = await self._call_with_failover(trader_id, _fetch)
                if not rows:
                    break
                inserted_in_page = 0
                with self._sf() as session, immediate_transaction(session):
                    trader = session.get(Trader, trader_id)
                    if trader is None:
                        return
                    revised = []
                    for r in rows:
                        position, changed = reconcile_report(
                            session, trader_id, r,
                            closed_through_ms=trader.last_position_poll_ms if trader.initial_sync_done else None,
                        )
                        if changed:
                            inserted_in_page += 1
                        if position is not None and changed:
                            revised.append(position)
                    if revised and trader.initial_sync_done:
                        replay_history(session, trader, {p.symbol for p in revised})
                        for position in revised:
                            update_close_event(session, trader, position)
                    if trader.initial_sync_done:
                        reconcile_partial_report_settlements(session, trader_id)
                    if trader.wallet_anchor is not None and (revised or inserted_in_page > 0):
                        recompute_wallet_balance(session, trader)
                        sync_estimated_balance(session, trader)
                total_inserted += inserted_in_page
                if len(rows) < 100 or page * 100 >= total or (page > 1 and inserted_in_page == 0):
                    break
                await asyncio.sleep(0.4)
            with self._sf() as session, immediate_transaction(session):
                advance_sync_state(session, trader_id, "position_history", "live", bump_revision=(total_inserted > 0))
                if total_inserted > 0:
                    mark_projection_dirty(session, trader_id, "transfer_context")
                    mark_projection_dirty(session, trader_id, "excursions")
        except Exception as exc:
            with self._sf() as session, immediate_transaction(session):
                record_sync_failure(session, trader_id, "position_history", "live", error_code=type(exc).__name__)
            logger.debug("Position history poll failed for %s: %s", trader_id, exc)

    async def _sync_copiers(self, trader_id: str, portfolio_id: str) -> None:
        all_rows: list[dict[str, Any]] = []
        unique_ids: set[str] = set()
        expected_total = 0
        complete = False
        try:
            for page in range(1, 35):  # up to 1,020 (Binance caps at 1,000, 30/page)
                async def _fetch(p: ResolvedProxy, pg: int = page) -> tuple[tuple[list[dict[str, Any]], int], int]:
                    rows, total, lat = await self._binance.get_copy_traders_page(portfolio_id, page_number=pg, page_size=30, proxy_url=p.url)
                    return (rows, total), lat

                (rows, total), _, _ = await self._call_with_failover(trader_id, _fetch)
                if page == 1:
                    expected_total = min(max(total, 0), 1000)
                    if expected_total == 0 and not rows:
                        complete = True
                        break
                if not rows:
                    complete = len(unique_ids) >= expected_total
                    break
                for r in rows:
                    cpid = str(r.get("copyPortfolioId") or "").strip()
                    if cpid and cpid not in unique_ids:
                        unique_ids.add(cpid)
                        all_rows.append(r)
                if len(unique_ids) >= expected_total or len(unique_ids) >= 1000:
                    complete = True
                    break
                if len(rows) < 30:
                    complete = False
                    break
                await asyncio.sleep(0.35)
        except Exception as exc:
            logger.debug("Copier snapshot interrupted for %s: %s (skipping diff)", trader_id, exc)
            complete = False

        with self._sf() as session:
            if complete:
                ingest_copyist_snapshot(
                    session, trader_id=trader_id, captured_at_ms=now_ms(), rows=all_rows, is_complete=True
                )
            with immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.last_copier_poll_ms = now_ms()
