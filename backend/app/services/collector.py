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
from ..domain.engine import compute_mfe_capture_ratio
from ..domain.identity import is_demo_trader_id
from ..domain.replay import reconstruct_hidden_positions
from ..domain.types import HUNDRED, ZERO, d_str, to_decimal
from ..models import (
    ActivePosition,
    ClosedPosition,
    MaintenanceSchedule,
    OrderRecord,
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
from .ingest import (
    ingest_copyist_snapshot,
    ingest_position_snapshot,
    ingest_transfers,
)
from .proxy import ResolvedProxy, candidate_proxies_for_trader, record_proxy_failure, record_proxy_success

logger = logging.getLogger(__name__)
T = TypeVar("T")

TRANSFER_POLL_MS = 60_000
ORDER_POLL_MS = 15_000
DETAIL_POLL_MS = 300_000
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
        self._backfill = BackfillService(session_factory, binance, market_cache, self._secret_key)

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
        """Fast live-monitoring cycle (positions, newest orders, detail, transfers); skips uninitialized traders."""
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None or trader.paused or is_demo_trader_id(trader.id) or not trader.initial_sync_done:
                return
            portfolio_id = trader.portfolio_id
            force = trader.force_refresh_requested_at_ms is not None
            pos_show = trader.position_show
            poll_ms = max(5, trader.poll_interval_seconds) * 1000
            ts = now_ms()
            due_detail = force or (ts - trader.last_detail_poll_ms >= DETAIL_POLL_MS)
            due_pos = force or (ts - trader.last_position_poll_ms >= (poll_ms if pos_show else max(poll_ms, 30_000)))
            due_order = force or (ts - trader.last_order_poll_ms >= ORDER_POLL_MS)
            due_transfer = force or (ts - trader.last_transfer_poll_ms >= TRANSFER_POLL_MS)

        if due_detail:
            pos_show, _ = await self._sync_detail_and_chart(trader_id, portfolio_id)
        if due_order:
            await self._sync_orders(trader_id, portfolio_id, max_pages=2, head_only=True)
        if due_pos or (not pos_show and due_order):
            await self._sync_positions(trader_id, portfolio_id, pos_show=pos_show, historical=False)
        if due_transfer:
            # Sync confirmed closed positions BEFORE transfers so overlap & mins_since_close are fresh
            await self._sync_position_history(trader_id, portfolio_id, max_pages=3)
            await self._sync_transfers(trader_id, portfolio_id, max_pages=3, historical=False)
        if force:
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.force_refresh_requested_at_ms = None

    async def poll_backfill(self, trader_id: str) -> None:
        """Background backfill cycle (initial sync, deep order pagination, copiers, projections, klines)."""
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None or trader.paused or is_demo_trader_id(trader.id):
                return
            portfolio_id = trader.portfolio_id
            initial_done = trader.initial_sync_done
            ts = now_ms()
            due_copier = ts - trader.last_copier_poll_ms >= COPIER_POLL_MS
            orders_incomplete = not is_stream_complete(session, trader_id, "orders", "backfill")
            need_eq = needs_rebuild(session, trader_id, "daily_equity", algorithm_version=DAILY_EQUITY_ALGO_VERSION)

        if not initial_done:
            await self._initial_backfill(trader_id, portfolio_id)
            return

        if orders_incomplete:
            await self._sync_orders(trader_id, portfolio_id, max_pages=5)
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
            pos_show, ok_detail = await self._sync_detail_and_chart(trader_id, portfolio_id)

            self._set_progress(trader_id, "回补历史仓位")
            await self._sync_position_history(trader_id, portfolio_id, max_pages=5)

            self._set_progress(trader_id, "回补买卖成交记录")
            await self._sync_orders(trader_id, portfolio_id, max_pages=10)

            self._set_progress(trader_id, "建立当前持仓基线")
            ok_pos = await self._sync_positions(trader_id, portfolio_id, pos_show=pos_show, historical=True)

            self._set_progress(trader_id, "回补完整出入金")
            await self._sync_transfers(trader_id, portfolio_id, max_pages=10, historical=False)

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

    async def _sync_detail_and_chart(self, trader_id: str, portfolio_id: str) -> tuple[bool, bool]:
        try:
            detail, _, _ = await self._call_with_failover(
                trader_id, lambda p: self._binance.get_detail(portfolio_id, proxy_url=p.url)
            )
            chart_rows, _, _ = await self._call_with_failover(
                trader_id, lambda p: self._binance.get_chart_data(portfolio_id, data_type="PNL", time_range="180D", proxy_url=p.url)
            )
        except Exception as exc:
            self._mark_stale(trader_id, str(exc))
            with self._sf() as session:
                with immediate_transaction(session):
                    record_sync_failure(session, trader_id, "detail", "live", error_code=type(exc).__name__)
                t = session.get(Trader, trader_id)
                return (bool(t.position_show) if t else True), False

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
        pos_show = bool(detail.get("positionShow", True))
        has_chart = False
        with self._sf() as session, immediate_transaction(session):
            t = session.get(Trader, trader_id)
            if t is None:
                return pos_show, False
            prev_perf: dict[str, Any] = {}
            if t.performance_json:
                try:
                    loaded = json.loads(t.performance_json)
                    if isinstance(loaded, dict):
                        prev_perf = loaded
                except ValueError:
                    prev_perf = {}
            t.nickname = str(detail.get("nickname") or t.nickname)
            t.avatar_url = detail.get("avatarUrl") or t.avatar_url
            t.portfolio_type = str(detail.get("portfolioType") or t.portfolio_type or "PUBLIC")
            t.position_show = pos_show
            t.sign_tradfi = bool(detail.get("signTradFi", False))
            t.close_lead_count = int(detail.get("closeLeadCount") or 0)
            t.profit_sharing_rate = d_str(to_decimal(detail.get("profitSharingRate")), 2) or "0"
            t.description = detail.get("descTranslate") or detail.get("description") or t.description
            prev_start_time = t.start_time_ms
            if detail.get("startTime"):
                t.start_time_ms = int(detail["startTime"])
            t.margin_balance = d_str(to_decimal(detail.get("marginBalance")), 2) or "0"
            t.estimated_balance = t.margin_balance
            t.copy_aum = d_str(to_decimal(detail.get("copyAum") or detail.get("aumAmount")), 2) or t.copy_aum
            t.copier_pnl = d_str(to_decimal(detail.get("copierPnl")), 2) or t.copier_pnl
            t.current_copy_count = int(detail.get("currentCopyCount") or 0)
            t.max_copy_count = int(detail.get("finalEffectiveMaxCopyCount") or detail.get("maxCopyCount") or 0)
            t.total_copy_count = int(detail.get("totalCopyCount") or 0)
            if perf_30 := performance.get("30D"):
                t.pnl_30d = d_str(to_decimal(perf_30.get("pnl")), 2) or t.pnl_30d
                t.roi_30d = d_str(to_decimal(perf_30.get("roi")), 2) or t.roi_30d
                t.mdd_30d = d_str(to_decimal(perf_30.get("mdd")), 2) or t.mdd_30d
                t.win_rate_30d = d_str(to_decimal(perf_30.get("winRate")), 2) or t.win_rate_30d
            if perf_7 := performance.get("7D"):
                t.pnl_7d = d_str(to_decimal(perf_7.get("pnl")), 2) or t.pnl_7d
            effective_chart = chart_rows if chart_rows else (prev_perf.get("chart_pnl") or [])
            has_chart = bool(effective_chart)
            t.performance_json = json.dumps(
                {
                    **prev_perf,
                    **performance,
                    "chart_pnl": effective_chart,
                },
                default=str,
            )
            t.last_detail_poll_ms = ts
            advance_sync_state(session, trader_id, "detail", "live", at_ms=ts)
            if has_chart:
                mark_projection_dirty(session, trader_id, "daily_equity")
            if t.start_time_ms != prev_start_time:
                mark_projection_dirty(session, trader_id, "transfer_context")

        if has_chart:
            self._backfill.rebuild_daily_equity(trader_id)
        return pos_show, True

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
        return [
            {
                "id": o.id,
                "symbol": o.symbol,
                "side": o.side,
                "position_side": o.position_side,
                "executed_qty": o.executed_qty,
                "avg_price": o.avg_price,
                "realized_pnl": o.realized_pnl,
                "order_time_ms": o.order_time_ms,
                "order_update_time_ms": o.order_update_time_ms,
            }
            for o in rows
        ]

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
                            select(func.count(ActivePosition.id)).where(ActivePosition.trader_id == trader_id)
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
                async def _fetch_ph(p: ResolvedProxy) -> tuple[list[dict[str, Any]], int]:
                    rows, _, lat = await self._binance.get_position_history(portfolio_id, page_number=1, page_size=100, proxy_url=p.url)
                    return rows, lat

                ph_rows, _, _ = await self._call_with_failover(trader_id, _fetch_ph)
                with self._sf() as session:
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
                        session.scalars(select(ActivePosition).where(ActivePosition.trader_id == trader_id)).all()
                    )
                    active_symbols = {p.symbol.upper() for p in active_rows}
                    active_opened: dict[str, int] = {}
                    for p in active_rows:
                        su = p.symbol.upper()
                        active_opened[su] = min(active_opened.get(su, p.opened_at_ms), p.opened_at_ms)

                    closed_rows = list(
                        session.scalars(
                            select(ClosedPosition).where(
                                ClosedPosition.trader_id == trader_id,
                                ClosedPosition.source != "snapshot_lifecycle",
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

            with self._sf() as session:
                ingest_position_snapshot(
                    session,
                    trader_id=trader_id,
                    items=items,
                    one_way_symbols=one_way,
                    at_ms=ts,
                    historical=historical,
                    merge_window_seconds=self._settings.merge_window_seconds,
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
        total_inserted = 0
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
                        page_ins = ingest_transfers(session, trader_id=trader_id, facts=facts, historical=False)
                        total_inserted += page_ins
                    if page_ins == 0:
                        break
                if len(all_facts) >= total:
                    break
                await asyncio.sleep(0.4)
            with self._sf() as session:
                if historical or existing_count == 0:
                    total_inserted = ingest_transfers(session, trader_id=trader_id, facts=all_facts, historical=historical)
                with immediate_transaction(session):
                    t = session.get(Trader, trader_id)
                    if t is not None:
                        t.last_transfer_poll_ms = now_ms()
                    advance_sync_state(session, trader_id, "transfers", "live", bump_revision=(total_inserted > 0))
                    if total_inserted > 0:
                        mark_projection_dirty(session, trader_id, "daily_equity")
                        mark_projection_dirty(session, trader_id, "transfer_context")
            if total_inserted > 0:
                self._backfill.rebuild_daily_equity(trader_id)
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
    ) -> None:
        """Incrementally pull buy/sell order fills with persistent resumable backfill cursor."""
        with self._sf() as session:
            existing_count = session.scalar(select(func.count(OrderRecord.id)).where(OrderRecord.trader_id == trader_id)) or 0
            complete = is_stream_complete(session, trader_id, "orders", "backfill")
            saved_raw = get_backfill_cursor(session, trader_id, "orders", "backfill")
            saved_cursor: str | None = saved_raw if isinstance(saved_raw, str) and saved_raw else None
        pages = max_pages if max_pages is not None else 10
        page_size = 200 if (existing_count == 0 or not complete) else 100
        seen_counts: dict[str, int] = defaultdict(int)
        exhausted = False
        total_inserted = 0
        min_ut: int | None = None
        max_ut: int | None = None
        last_cursor: str | None = None

        def _ingest_rows(session: Session, rows: list[dict[str, Any]]) -> int:
            nonlocal min_ut, max_ut
            inserted = 0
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
                        "executed_qty": d_str(qty, 8) or "0",
                        "avg_price": d_str(price, 8) or "0",
                        "quote_value": d_str(qty * price, 2) or "0",
                        "realized_pnl": d_str(pnl, 4) or "0",
                        "order_time_ms": ot if ot > 0 else ut,
                        "order_update_time_ms": ut,
                    },
                    index_elements=["trader_id", "source_id"],
                ).returning(OrderRecord.id)
                if session.execute(stmt).first() is not None:
                    inserted += 1
            return inserted

        pages_used = 0
        try:
            stop_on_dup = complete or (existing_count > 0 and saved_cursor is not None)
            cursor: str | None = None
            while pages_used < pages:
                async def _fetch_head(
                    p: ResolvedProxy, cur: str | None = cursor
                ) -> tuple[tuple[list[dict[str, Any]], str | None, int], int]:
                    rows, next_cur, total, lat = await self._binance.get_order_history(
                        portfolio_id, page_size=page_size, index_value=cur, proxy_url=p.url
                    )
                    return (rows, next_cur, total), lat

                (rows, next_cur, _total), _, _ = await self._call_with_failover(trader_id, _fetch_head)
                pages_used += 1
                if not rows:
                    exhausted = True
                    break
                with self._sf() as session, immediate_transaction(session):
                    if session.get(Trader, trader_id) is None:
                        return
                    inserted_in_page = _ingest_rows(session, rows)
                    total_inserted += inserted_in_page
                    if not complete and not stop_on_dup and next_cur and len(rows) >= page_size:
                        set_backfill_cursor(session, trader_id, "orders", "backfill", next_cur, coverage="partial")
                        saved_cursor = next_cur
                if not next_cur or len(rows) < page_size:
                    exhausted = True
                    break
                last_cursor = next_cur
                if stop_on_dup and inserted_in_page == 0:
                    break
                cursor = next_cur
                if pages_used < pages:
                    await asyncio.sleep(3.2)

            if not head_only and not complete and not exhausted and saved_cursor and pages_used < pages:
                bf_cursor: str | None = saved_cursor
                while pages_used < pages and bf_cursor:
                    if pages_used > 0:
                        await asyncio.sleep(3.2)

                    async def _fetch_bf(
                        p: ResolvedProxy, cur: str | None = bf_cursor
                    ) -> tuple[tuple[list[dict[str, Any]], str | None, int], int]:
                        rows, next_cur, total, lat = await self._binance.get_order_history(
                            portfolio_id, page_size=page_size, index_value=cur, proxy_url=p.url
                        )
                        return (rows, next_cur, total), lat

                    (rows, next_cur, _total), _, _ = await self._call_with_failover(trader_id, _fetch_bf)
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
                    last_cursor = next_cur

            ts_done = now_ms()
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.last_order_poll_ms = ts_done
                    if last_cursor is not None:
                        t.last_order_cursor = last_cursor
                advance_sync_state(
                    session,
                    trader_id,
                    "orders",
                    "live",
                    covered_from_ms=min_ut,
                    covered_to_ms=max_ut,
                    at_ms=ts_done,
                    bump_revision=(total_inserted > 0),
                )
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
                    mark_projection_dirty(session, trader_id, "transfer_context", from_ms=min_ut)
        except RateLimitError as exc:
            logger.debug("Order history rate-limited for %s: %s", trader_id, exc)
            ts_done = now_ms()
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.last_order_poll_ms = ts_done
                record_sync_failure(session, trader_id, "orders", "live", error_code="RateLimitError", at_ms=ts_done)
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
                    if session.get(Trader, trader_id) is None:
                        return
                    for r in rows:
                        if str(r.get("status") or "").lower() != "all closed":
                            continue
                        pos_id = str(r.get("positionId") or r.get("id") or "")
                        idx = str(r.get("index") or "0")
                        if not pos_id:
                            continue
                        lc_id = f"bn:{pos_id}:{idx}"
                        opened = int(r.get("opened") or 0)
                        closed = int(r.get("closed") or r.get("updateTime") or 0)
                        if opened <= 0 or closed <= 0:
                            continue
                        sym = str(r.get("symbol") or "").upper()
                        side = "SHORT" if str(r.get("side") or "").upper() == "SHORT" else "LONG"
                        realized = to_decimal(r.get("closingPnl"))
                        roi_dec = to_decimal(r.get("roi")) * HUNDRED
                        stmt = insert_or_ignore(
                            session,
                            ClosedPosition,
                            values={
                                "trader_id": trader_id,
                                "lifecycle_id": lc_id,
                                "symbol": sym,
                                "position_side": side,
                                "leverage": d_str(to_decimal(r.get("leverage"), Decimal("1"))) or "1",
                                "isolated": str(r.get("isolated") or "").lower() == "isolated",
                                "avg_cost": d_str(to_decimal(r.get("avgCost")), 8) or "0",
                                "avg_close_price": d_str(to_decimal(r.get("avgClosePrice")), 8) or "0",
                                "max_open_interest": d_str(to_decimal(r.get("maxOpenInterest")), 8) or "0",
                                "closed_volume": d_str(to_decimal(r.get("closedVolume")), 8) or "0",
                                "realized_pnl": d_str(realized, 4) or "0",
                                "roi_pct": d_str(roi_dec, 2) or "0",
                                "opened_at_ms": opened,
                                "closed_at_ms": closed,
                                "source": "binance",
                            },
                            index_elements=["trader_id", "lifecycle_id"],
                        ).returning(ClosedPosition.id)
                        new_id = session.scalar(stmt)
                        if new_id is not None:
                            inserted_in_page += 1
                            provisional = list(
                                session.scalars(
                                    select(ClosedPosition).where(
                                        ClosedPosition.trader_id == trader_id,
                                        ClosedPosition.source == "snapshot_lifecycle",
                                        ClosedPosition.symbol == sym,
                                        ClosedPosition.position_side == side,
                                        ClosedPosition.closed_at_ms >= opened - 600_000,
                                        ClosedPosition.closed_at_ms <= closed + 600_000,
                                    )
                                ).all()
                            )
                            if provisional:
                                new_row = session.get(ClosedPosition, new_id)
                                for prov in provisional:
                                    if new_row is not None and new_row.mfe_pct is None and prov.mfe_pct is not None:
                                        new_row.mfe_pct = prov.mfe_pct
                                        new_row.mfe_pnl = prov.mfe_pnl
                                        new_row.mae_pct = prov.mae_pct
                                        new_row.mae_pnl = prov.mae_pnl
                                        if prov.mfe_pnl is not None:
                                            new_row.mfe_capture_ratio = d_str(
                                                compute_mfe_capture_ratio(realized, to_decimal(prov.mfe_pnl)), 4
                                            )
                                    session.delete(prov)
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
