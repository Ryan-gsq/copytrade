from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from ..adapters.market_ws import MarkPriceCache
from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..domain.analytics import PERFORMANCE_DAYS, TransferSummaryRow, build_daily_equity_series
from ..domain.engine import compute_mfe_capture_ratio, evaluate_transfer_context, update_mfe_mae
from ..domain.identity import is_demo_trader_id
from ..domain.replay import reconstruct_hidden_positions, replay_position_at_time
from ..domain.types import HUNDRED, ZERO, d_str, ms_to_utc_date, to_decimal
from ..domain.valuation import (
    choose_kline_interval,
    compute_excursion_from_klines,
    kline_interval_ms,
    position_roe_pct,
)
from ..models import (
    ActivePosition,
    ClosedPosition,
    DailyEquityCashflow,
    MaintenanceSchedule,
    OrderRecord,
    ProjectionRun,
    Trader,
    TransferContextProjection,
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
from ..storage.projections import (
    active_transfer_contexts,
    get_projection_head,
    mark_projection_dirty,
    needs_rebuild,
    prune_old_runs,
    publish_projection_run,
    start_projection_run,
)
from .ingest import (
    evaluate_risk_metric,
    ingest_copyist_snapshot,
    ingest_position_snapshot,
    ingest_transfers,
)
from .policies import get_effective_risk_rules
from .proxy import ResolvedProxy, candidate_proxies_for_trader, record_proxy_failure, record_proxy_success

logger = logging.getLogger(__name__)
T = TypeVar("T")

TRANSFER_POLL_MS = 60_000
ORDER_POLL_MS = 15_000
DETAIL_POLL_MS = 300_000
COPIER_POLL_MS = 1_200_000  # 20 min

DAILY_EQUITY_ALGO_VERSION = 1
TRANSFER_CONTEXT_ALGO_VERSION = 2
EXCURSIONS_ALGO_VERSION = 1


class CollectorService:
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

    async def poll_trader(self, trader_id: str) -> None:
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None or trader.paused or is_demo_trader_id(trader.id):
                return
            portfolio_id = trader.portfolio_id
            initial_done = trader.initial_sync_done
            force = trader.force_refresh_requested_at_ms is not None
            pos_show = trader.position_show
            poll_ms = max(5, trader.poll_interval_seconds) * 1000
            ts = now_ms()
            due_detail = force or not initial_done or (ts - trader.last_detail_poll_ms >= DETAIL_POLL_MS)
            due_pos = force or not initial_done or (ts - trader.last_position_poll_ms >= (poll_ms if pos_show else max(poll_ms, 30_000)))
            due_order = force or not initial_done or (ts - trader.last_order_poll_ms >= ORDER_POLL_MS)
            due_transfer = force or not initial_done or (ts - trader.last_transfer_poll_ms >= TRANSFER_POLL_MS)
            due_copier = force or not initial_done or (ts - trader.last_copier_poll_ms >= COPIER_POLL_MS)

        if not initial_done:
            await self._initial_backfill(trader_id, portfolio_id)
            return

        if due_detail:
            pos_show, _ = await self._sync_detail_and_chart(trader_id, portfolio_id)
        if due_order:
            await self._sync_orders(trader_id, portfolio_id)
        if due_pos or (not pos_show and due_order):
            await self._sync_positions(trader_id, portfolio_id, pos_show=pos_show, historical=False)
        if due_transfer:
            # Sync confirmed closed positions BEFORE transfers so overlap & mins_since_close are fresh
            await self._sync_position_history(trader_id, portfolio_id, max_pages=5)
            await self._sync_transfers(trader_id, portfolio_id, max_pages=5, historical=False)
        if due_copier:
            await self._sync_copiers(trader_id, portfolio_id)
        with self._sf() as session:
            need_eq = needs_rebuild(session, trader_id, "daily_equity", algorithm_version=DAILY_EQUITY_ALGO_VERSION)
        if need_eq:
            self._rebuild_daily_equity(trader_id, emit_risk=False)
        # Progressively backfill MFE/MAE & historical transfer floating PnL from Binance klines
        await self.backfill_mfe_mae(trader_id, closed_limit=20)
        await self.backfill_transfer_context(trader_id, limit=25)
        if force:
            with self._sf() as session, immediate_transaction(session):
                t = session.get(Trader, trader_id)
                if t is not None:
                    t.force_refresh_requested_at_ms = None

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
            # Pass historical=False so transfers >= sync_started_at_ms are not silently lost during initial sync;
            # ingest_transfers already treats occurred_at_ms < sync_started_at_ms as historical.
            await self._sync_transfers(trader_id, portfolio_id, max_pages=10, historical=False)

            self._set_progress(trader_id, "拉取跟单者快照")
            await self._sync_copiers(trader_id, portfolio_id)

            self._set_progress(trader_id, "回补 MFE / MAE 与出入金上下文")
            await self.backfill_mfe_mae(trader_id, closed_limit=40)
            await self._rebuild_daily_equity_and_transfers(trader_id)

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
            # Preserve previous chart_pnl when upstream temporarily returns an empty list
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
            self._rebuild_daily_equity(trader_id)
        return pos_show, True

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
                # Reconstruct open positions from position-history + chronological order-history replay
                async def _fetch_ph(p: ResolvedProxy) -> tuple[list[dict[str, Any]], int]:
                    rows, _, lat = await self._binance.get_position_history(portfolio_id, page_number=1, page_size=100, proxy_url=p.url)
                    return rows, lat

                ph_rows, _, _ = await self._call_with_failover(trader_id, _fetch_ph)
                with self._sf() as session:
                    order_state = get_sync_state(session, trader_id, "orders", "live")
                    if order_state is None or order_state.failure_count:
                        raise SourceUnavailableError("等待成交记录同步成功后再推算隐藏持仓")
                    active_symbols = set(session.scalars(
                        select(ActivePosition.symbol).where(ActivePosition.trader_id == trader_id)
                    ))
                    ord_rows = list(
                        session.scalars(
                            select(OrderRecord)
                            .where(OrderRecord.trader_id == trader_id)
                            .order_by(OrderRecord.order_update_time_ms.asc(), OrderRecord.id.asc())
                        ).all()
                    )
                    orders_complete = is_stream_complete(session, trader_id, "orders", "backfill")
                    oldest_ord = (
                        ord_rows[0].order_update_time_ms
                        if (ord_rows and (len(ord_rows) >= 200 or not orders_complete))
                        else None
                    )
                    orders_dicts = [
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
                        for o in ord_rows
                    ]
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
                        if c.closed_at_ms > last_closed_sym.get(c.symbol, 0):
                            last_closed_sym[c.symbol] = c.closed_at_ms
                        k = (c.symbol, c.position_side)
                        if c.closed_at_ms > last_closed_key.get(k, 0):
                            last_closed_key[k] = c.closed_at_ms
                        closed_windows_sym[c.symbol].append((c.opened_at_ms, c.closed_at_ms, c.position_side))
                        lv = to_decimal(c.leverage)
                        if lv > ZERO:
                            last_lev_sym[c.symbol] = lv
                # Refresh mark prices via REST if WS is not actively streaming
                syms_needed = list(
                    active_symbols
                    | {str(r.get("symbol") or "").upper() for r in ph_rows if str(r.get("status") or "").lower() == "partially closed"}
                    | {str(o["symbol"]).upper() for o in orders_dicts[-200:]}
                )
                await self._market.ensure_fresh(syms_needed, self._binance, max_age_ms=2000)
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
                self._rebuild_daily_equity(trader_id, emit_risk=True)
        except Exception as exc:
            with self._sf() as session, immediate_transaction(session):
                record_sync_failure(session, trader_id, "transfers", "live", error_code=type(exc).__name__)
            logger.debug("Transfer poll failed for %s: %s", trader_id, exc)

    async def _sync_orders(self, trader_id: str, portfolio_id: str, *, max_pages: int | None = None) -> None:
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
            # Phase A: walk from head (cursor=None) to capture newest fills; if never completed and no saved
            # cursor exists yet, continue straight through until exhausted or page budget expires.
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

            # Phase B: resume interrupted older-history backfill from persisted cursor using remaining budget.
            if not complete and not exhausted and saved_cursor and pages_used < pages:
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
                            # Reconcile and remove any provisional snapshot_lifecycle duplicate, preserving observed excursions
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
                    # Short page before reaching expected_total is incomplete — skip diff to avoid false exits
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

    def _rebuild_daily_equity(self, trader_id: str, *, emit_risk: bool = True) -> None:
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
                # Never overwrite existing daily series or recover drawdown_pct risk state when chart_pnl is missing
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
            latest_dd = abs(series[-1].drawdown_from_peak_pct)
            is_hist = not t.initial_sync_done
        if emit_risk:
            # Evaluate TWR drawdown_pct hysteresis rule outside the rebuild transaction
            with self._sf() as session:
                evaluate_risk_metric(
                    session,
                    trader_id=trader_id,
                    metric="drawdown_pct",
                    value=latest_dd,
                    at_ms=now_ms(),
                    scope_key="portfolio",
                    historical=is_hist,
                )

    async def backfill_mfe_mae(self, trader_id: str, *, closed_limit: int = 20) -> int:
        """Backfill MFE/MAE using Binance Futures OHLCV klines (high/low vs avg_cost)."""
        updated = 0
        with self._sf() as session:
            active_rows = list(
                session.scalars(select(ActivePosition).where(ActivePosition.trader_id == trader_id)).all()
            )
            closed_rows = list(
                session.scalars(
                    select(ClosedPosition)
                    .where(
                        ClosedPosition.trader_id == trader_id,
                        ClosedPosition.mfe_pct.is_(None),
                        ClosedPosition.source == "binance",
                    )
                    .order_by(ClosedPosition.closed_at_ms.desc())
                    .limit(closed_limit)
                ).all()
            )
            trader = session.get(Trader, trader_id)
            proxy_url = None
            if trader is not None:
                cands = candidate_proxies_for_trader(session, trader, self._secret_key)
                if cands:
                    proxy_url = cands[0].url
            exc_cursor = get_backfill_cursor(session, trader_id, "excursions", "backfill")
            done_active: dict[str, str] = (
                {str(k): str(v) for k, v in exc_cursor.get("active", {}).items()}
                if isinstance(exc_cursor, dict) and isinstance(exc_cursor.get("active"), dict)
                else {}
            )
            exc_head = get_projection_head(session, trader_id, "excursions")
            exc_rev = exc_head.input_revision if exc_head is not None else 0

        ts_now = now_ms()
        active_cursor_changed = False
        had_active_transient = False
        # 1. Active positions (persisted per lifecycle_id -> opened:entry_price; merged monotonically)
        for ap in active_rows:
            if ts_now - ap.opened_at_ms < 60_000:
                continue
            bf_sig = f"{ap.opened_at_ms}:{ap.entry_price}"
            if done_active.get(ap.lifecycle_id) == bf_sig:
                continue
            interval = choose_kline_interval(ap.opened_at_ms, ts_now)
            step = kline_interval_ms(interval)
            aligned_start = (ap.opened_at_ms // step) * step
            klines = await self._binance.get_klines(
                ap.symbol,
                start_ms=aligned_start,
                end_ms=ts_now,
                interval=interval,
                limit=1000,
                proxy_url=proxy_url,
            )
            if klines is None:
                # Transient failure: do not record in sync_state so next poll retries
                had_active_transient = True
                continue
            exc = compute_excursion_from_klines(
                klines=klines,
                side=ap.position_side,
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
                row = session.get(ActivePosition, ap.id)
                # Optimistic guard: skip if position was reopened or entry_price changed mid-fetch
                if row is not None and row.lifecycle_id == ap.lifecycle_id and row.entry_price == ap.entry_price:
                    # Merge both MFE and MAE monotonically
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
                    row_c = session.get(ClosedPosition, cp.id)
                    if row_c is not None:
                        row_c.source = "binance_no_kline"
                continue
            if cp.closed_at_ms - cp.opened_at_ms < 60_000:
                # Sub-minute trade: a full 1m candle wick can wildly exceed the few-second holding window;
                # use realized entry->close excursion as an honest lower bound instead.
                with self._sf() as session, immediate_transaction(session):
                    row_c = session.get(ClosedPosition, cp.id)
                    if row_c is not None:
                        realized = to_decimal(row_c.realized_pnl)
                        roi_val = to_decimal(row_c.roi_pct)
                        mfe_v = max(ZERO, realized)
                        row_c.mfe_pct = d_str(max(ZERO, roi_val), 2) or "0"
                        row_c.mfe_pnl = d_str(mfe_v, 4) or "0"
                        row_c.mae_pct = d_str(min(ZERO, roi_val), 2) or "0"
                        row_c.mae_pnl = d_str(min(ZERO, realized), 4) or "0"
                        row_c.mfe_capture_ratio = d_str(compute_mfe_capture_ratio(realized, mfe_v), 4)
                        row_c.source = "binance_short"
                        updated += 1
                continue
            interval = choose_kline_interval(cp.opened_at_ms, cp.closed_at_ms)
            step = kline_interval_ms(interval)
            aligned_start = (cp.opened_at_ms // step) * step
            klines = await self._binance.get_klines(
                cp.symbol,
                start_ms=aligned_start,
                end_ms=cp.closed_at_ms,
                interval=interval,
                limit=1000,
                proxy_url=proxy_url,
            )
            if klines is None:
                # Transient error: keep source='binance' so it retries later
                continue
            exc = compute_excursion_from_klines(
                klines=klines,
                side=cp.position_side,
                avg_cost=to_decimal(cp.avg_cost),
                quantity=to_decimal(cp.max_open_interest),
                leverage=to_decimal(cp.leverage, Decimal("1")),
                start_ms=cp.opened_at_ms,
                end_ms=cp.closed_at_ms,
                interval_ms=step,
            )
            with self._sf() as session, immediate_transaction(session):
                row_c = session.get(ClosedPosition, cp.id)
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
                    row_c.source = "binance_kline"
                    updated += 1
            await asyncio.sleep(0.08)

        live_ids = {ap.lifecycle_id for ap in active_rows}
        pruned_active = {k: v for k, v in done_active.items() if k in live_ids}
        if active_cursor_changed or len(pruned_active) != len(done_active) or updated > 0:
            with self._sf() as session, immediate_transaction(session):
                rem_closed = (
                    session.scalar(
                        select(func.count(ClosedPosition.id)).where(
                            ClosedPosition.trader_id == trader_id,
                            ClosedPosition.mfe_pct.is_(None),
                            ClosedPosition.source == "binance",
                        )
                    )
                    or 0
                )
                cov = "complete" if (rem_closed == 0 and not had_active_transient) else "partial"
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
        """Update ActivePosition MFE/MAE peaks in DB when a fresh markPrice sets a new extreme (active traders only)."""
        prices = self._market.snapshot()
        if not prices:
            return 0
        ts = now_ms()
        changed = 0
        with self._sf() as session:
            active_trader_ids = set(session.scalars(select(Trader.id).where(Trader.paused.is_(False))).all())
            rows = list(session.scalars(select(ActivePosition)).all())
            to_update: list[tuple[int, str, str, int, str, str, int]] = []
            for r in rows:
                if is_demo_trader_id(r.trader_id) or r.trader_id not in active_trader_ids:
                    continue
                mp = self._market.get_fresh(r.symbol.upper(), max_age_ms=10_000)
                if mp is None or mp <= ZERO:
                    continue
                entry = to_decimal(r.entry_price)
                qty = to_decimal(r.quantity)
                lev = to_decimal(r.leverage, Decimal("1"))
                if entry <= ZERO or qty <= ZERO:
                    continue
                upnl = (mp - entry) * qty if r.position_side == "LONG" else (entry - mp) * qty
                upnl_pct = position_roe_pct(upnl, qty, mp, lev)
                mfe_p, mfe_v, mfe_t, mae_p, mae_v, mae_t = update_mfe_mae(
                    prev_mfe_pct=to_decimal(r.mfe_pct),
                    prev_mfe_pnl=to_decimal(r.mfe_pnl),
                    prev_mfe_at_ms=r.mfe_at_ms,
                    prev_mae_pct=to_decimal(r.mae_pct),
                    prev_mae_pnl=to_decimal(r.mae_pnl),
                    prev_mae_at_ms=r.mae_at_ms,
                    cur_pnl=upnl,
                    cur_pnl_pct=upnl_pct,
                    at_ms=ts,
                )
                ns_mfe_p = d_str(mfe_p, 6) or "0"
                ns_mae_p = d_str(mae_p, 6) or "0"
                ns_mfe_v = d_str(mfe_v, 4) or "0"
                ns_mae_v = d_str(mae_v, 4) or "0"
                if ns_mfe_p != r.mfe_pct or ns_mae_p != r.mae_pct or ns_mfe_v != r.mfe_pnl or ns_mae_v != r.mae_pnl:
                    to_update.append((r.id, ns_mfe_p, ns_mfe_v, mfe_t, ns_mae_p, ns_mae_v, mae_t))
            if to_update:
                with immediate_transaction(session):
                    for rid, mp_, mv_, mt_, ap_, av_, at_ in to_update:
                        row = session.get(ActivePosition, rid)
                        if row is not None:
                            row.mfe_pct = mp_
                            row.mfe_pnl = mv_
                            row.mfe_at_ms = mt_
                            row.mae_pct = ap_
                            row.mae_pnl = av_
                            row.mae_at_ms = at_
                            changed += 1
        return changed

    async def _rebuild_daily_equity_and_transfers(self, trader_id: str) -> None:
        self._rebuild_daily_equity(trader_id, emit_risk=True)
        await self.backfill_transfer_context(trader_id, limit=40)

    async def backfill_transfer_context(self, trader_id: str, *, limit: int = 25) -> int:
        """Build versioned `transfer_context` projection via order replay + 1m klines and publish with CAS.

        Emits zero FeedEvents and never filters on localized Chinese strings; missing-kline rows are
        recorded with `quality='no_kline'` in `transfer_context`, while transient kline errors are
        omitted so the next poll retries automatically.
        """
        with self._sf() as session:
            trader = session.get(Trader, trader_id)
            if trader is None:
                return 0
            all_transfers = list(
                session.scalars(
                    select(TransferRecord)
                    .where(TransferRecord.trader_id == trader_id)
                    .order_by(TransferRecord.occurred_at_ms.asc(), TransferRecord.id.asc())
                ).all()
            )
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
            active_map = active_transfer_contexts(session, trader_id)
            dirty = needs_rebuild(
                session,
                trader_id,
                "transfer_context",
                algorithm_version=TRANSFER_CONTEXT_ALGO_VERSION,
                parameters_hash=params_hash,
            )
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

            start_day = ms_to_utc_date(trader.start_time_ms) if trader.start_time_ms else None
            cands = candidate_proxies_for_trader(session, trader, self._secret_key)
            proxy_url = cands[0].url if cands else None
            closed_all = list(
                session.scalars(
                    select(ClosedPosition).where(
                        ClosedPosition.trader_id == trader_id,
                        ClosedPosition.source != "snapshot_lifecycle",
                    )
                ).all()
            )
            active_all = list(session.scalars(select(ActivePosition).where(ActivePosition.trader_id == trader_id)).all())
            ord_rows = list(
                session.scalars(
                    select(OrderRecord)
                    .where(OrderRecord.trader_id == trader_id)
                    .order_by(OrderRecord.order_update_time_ms.asc(), OrderRecord.id.asc())
                ).all()
            )
            orders_complete = is_stream_complete(session, trader_id, "orders", "backfill")
            oldest_ord = (
                ord_rows[0].order_update_time_ms
                if (ord_rows and (len(ord_rows) >= 200 or not orders_complete))
                else None
            )
            orders_by_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for o in ord_rows:
                orders_by_sym[o.symbol.upper()].append(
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
                )
            daily_rows = list(
                session.scalars(
                    select(DailyEquityCashflow)
                    .where(DailyEquityCashflow.trader_id == trader_id)
                    .order_by(DailyEquityCashflow.date_utc.asc())
                ).all()
            )

        # Value is Decimal price, "empty" on confirmed no kline, or "transient" on retryable error
        price_cache: dict[tuple[str, int], Decimal | str] = {}

        async def _price_at(sym: str, ts_ms: int) -> Decimal | str:
            minute_key = ts_ms // 60_000
            ck = (sym, minute_key)
            if ck in price_cache:
                return price_cache[ck]
            bars = await self._binance.get_klines(
                sym, start_ms=minute_key * 60_000, end_ms=(minute_key + 1) * 60_000, interval="1m", limit=1, proxy_url=proxy_url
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

        # (transfer_id -> dict of projection payload)
        computed: dict[int, dict[str, Any]] = {}
        transient_skipped = 0

        for tr in pending:
            t_ms = tr.occurred_at_ms
            if tr.trans_type == "LEAD_INVEST":
                computed[tr.id] = {
                    "equity_before": None,
                    "equity_ratio_pct": None,
                    "floating_pnl_at_time": "0",
                    "in_position_flag": False,
                    "context_tags": ["初始建仓资金"],
                    "quality": "lead_invest",
                    "rule_version": None,
                    "evidence": {"trans_type": "LEAD_INVEST"},
                }
                continue

            # Half-open [opened, closed) interval so a transfer at an exact flip ms doesn't count both old & new
            overlapping: list[tuple[str, str, int, Decimal, Decimal]] = []
            for c in closed_all:
                if c.opened_at_ms <= t_ms < c.closed_at_ms:
                    overlapping.append((c.symbol.upper(), c.position_side, c.opened_at_ms, to_decimal(c.avg_cost), to_decimal(c.max_open_interest)))
            for a in active_all:
                if a.opened_at_ms <= t_ms:
                    overlapping.append((a.symbol.upper(), a.position_side, a.opened_at_ms, to_decimal(a.entry_price), to_decimal(a.quantity)))

            in_pos = len(overlapping) > 0
            est_fpnl: Decimal | None = ZERO
            had_transient = False
            had_empty = False
            used_replay_syms: list[str] = []
            if in_pos:
                total_fpnl = ZERO
                all_priced = True
                for sym, side, opened_ms, fallback_entry, fallback_qty in overlapping:
                    qty = fallback_qty
                    entry = fallback_entry
                    sym_ords = orders_by_sym.get(sym, [])
                    if sym_ords and (oldest_ord is None or oldest_ord <= opened_ms):
                        is_hedge_pos = any(
                            str(o.get("position_side") or "BOTH").upper() in ("LONG", "SHORT")
                            for o in sym_ords
                            if int(o.get("order_update_time_ms") or 0) >= opened_ms
                        )
                        rep = replay_position_at_time(
                            sym_ords, start_ms=opened_ms, target_ms=t_ms, side=side, is_hedge=is_hedge_pos
                        )
                        if rep is not None and rep[0] > ZERO and rep[1] > ZERO:
                            qty, entry = rep
                            used_replay_syms.append(sym)
                    if entry <= ZERO or qty <= ZERO:
                        continue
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

            if had_transient and not had_empty:
                transient_skipped += 1
                continue

            day_str = ms_to_utc_date(t_ms)
            day_start_ms = (t_ms // 86_400_000) * 86_400_000
            prev_eod = ZERO
            for dr in reversed(daily_rows):
                if dr.date_utc < day_str:
                    if start_day is not None and dr.date_utc < start_day:
                        break
                    prev_eod = max(ZERO, to_decimal(dr.eod_real_balance))
                    break
            same_day_flow = ZERO
            for other in all_transfers:
                if other.occurred_at_ms < day_start_ms:
                    continue
                if other.occurred_at_ms > t_ms or (other.occurred_at_ms == t_ms and other.id >= tr.id):
                    break
                amt = abs(to_decimal(other.amount))
                same_day_flow += amt if other.direction == "DEPOSIT" else -amt
            same_day_rpnl = sum(
                (to_decimal(c.realized_pnl) for c in closed_all if day_start_ms <= c.closed_at_ms < t_ms),
                ZERO,
            )
            running_eq = prev_eod + same_day_flow + same_day_rpnl
            eq_before: Decimal | None = running_eq if running_eq > ZERO else None

            prev_closes = [c.closed_at_ms for c in closed_all if c.closed_at_ms <= t_ms]
            mins_since_close = (t_ms - max(prev_closes)) // 60_000 if prev_closes else None

            ev_eval = evaluate_transfer_context(
                direction=tr.direction,
                trans_type=tr.trans_type,
                amount=to_decimal(tr.amount),
                equity_before=eq_before,
                floating_pnl=est_fpnl,
                in_position=in_pos,
                minutes_since_last_close=mins_since_close,
                underwater_deposit_rule=uw_rule,
            )
            tags = list(ev_eval.context_tags)
            if ev_eval.rule_version is not None:
                tags.append(f"规则 v{ev_eval.rule_version}")
            quality = "no_kline" if (in_pos and had_empty) else "complete"
            computed[tr.id] = {
                "equity_before": d_str(eq_before, 2) if eq_before is not None else None,
                "equity_ratio_pct": d_str(ev_eval.equity_ratio_pct, 2) if eq_before is not None else None,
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

        if not computed and not dirty:
            return 0
        if not computed and transient_skipped > 0:
            return 0

        merged_rows: dict[int, dict[str, Any]] = {}
        valid_ids = {tr.id for tr in all_transfers}
        for tid, prev_row in base_map.items():
            if tid in valid_ids and tid not in computed:
                merged_rows[tid] = {
                    "equity_before": prev_row.equity_before,
                    "equity_ratio_pct": prev_row.equity_ratio_pct,
                    "floating_pnl_at_time": prev_row.floating_pnl_at_time,
                    "in_position_flag": prev_row.in_position_flag,
                    "context_tags_json": prev_row.context_tags_json,
                    "quality": prev_row.quality,
                    "evidence_json": prev_row.evidence_json,
                }
        for tid, item in computed.items():
            merged_rows[tid] = {
                "equity_before": item["equity_before"],
                "equity_ratio_pct": item["equity_ratio_pct"],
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
            # Re-check surviving transfer IDs inside the tx in case a row was deleted mid-fetch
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
                        equity_before=vals["equity_before"],
                        equity_ratio_pct=vals["equity_ratio_pct"],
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
                # Mirror newly computed rows onto TransferRecord during Phase 1 compatibility window
                for tid, item in computed.items():
                    row = session.get(TransferRecord, tid)
                    if row is None:
                        continue
                    row.in_position_flag = item["in_position_flag"]
                    row.floating_pnl_at_time = item["floating_pnl_at_time"]
                    row.equity_before = item["equity_before"]
                    row.equity_ratio_pct = item["equity_ratio_pct"]
                    row.context_tags_json = json.dumps(item["context_tags"], ensure_ascii=False)
                    row.rule_version = item["rule_version"]
            prune_old_runs(session, trader_id, "transfer_context", keep=2)
        return len(computed) if published else 0
