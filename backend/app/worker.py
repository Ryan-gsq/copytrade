from __future__ import annotations

import asyncio
import json
import logging
import signal
from collections.abc import Awaitable, Callable

from sqlalchemy import select

from .config import get_settings
from .db import immediate_transaction, now_ms
from .models import ActivePosition, Trader, WorkerHeartbeat
from .security import configure_logging
from .services.bootstrap import ensure_bootstrap
from .services.collector import CollectorService
from .services.ingest import flush_due_merge_windows
from .services.outbox import OutboxDispatcher
from .services.proxy import candidate_proxies_global
from .wiring import build_channel_adapters, build_runtime

logger = logging.getLogger("copytrade.worker")


async def _run_bounded(
    ids: list[str],
    concurrency: int,
    fn: Callable[[str], Awaitable[None]],
    stop_event: asyncio.Event,
) -> None:
    if not ids:
        return
    sem = asyncio.Semaphore(concurrency)

    async def _one(tid: str) -> None:
        if stop_event.is_set():
            return
        async with sem:
            if stop_event.is_set():
                return
            try:
                await fn(tid)
            except Exception as exc:
                logger.exception("Task failed for %s: %s", tid, exc)

    await asyncio.gather(*(_one(tid) for tid in ids))


async def run_worker() -> None:
    cfg = get_settings()
    configure_logging(cfg.log_level)

    runtime = build_runtime(cfg)
    sf = runtime.session_factory
    with sf() as session:
        _, vapid_priv = ensure_bootstrap(session, cfg)

    binance = runtime.exchange
    market = runtime.market_cache
    collector = CollectorService(sf, cfg, binance, market)
    adapters = build_channel_adapters(cfg, vapid_priv)
    dispatcher = OutboxDispatcher(sf, cfg, adapters)
    secret_key = cfg.resolved_secret_key()

    stop_event = asyncio.Event()

    def _request_stop() -> None:
        logger.info("Worker received shutdown signal")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    ws_task: asyncio.Task[None] | None = None
    if cfg.enable_market_ws:
        ws_task = asyncio.create_task(market.run_forever(stop_event), name="market-ws")

    async def _live_poll_loop() -> None:
        while not stop_event.is_set():
            try:
                with sf() as session:
                    ids = list(
                        session.scalars(
                            select(Trader.id).where(Trader.paused.is_(False), Trader.initial_sync_done.is_(True))
                        ).all()
                    )
                await _run_bounded(ids, 4, collector.poll_live, stop_event)
            except Exception as exc:
                logger.exception("Live poll loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except TimeoutError:
                pass

    async def _backfill_loop() -> None:
        while not stop_event.is_set():
            try:
                with sf() as session:
                    ids = list(session.scalars(select(Trader.id).where(Trader.paused.is_(False))).all())
                await _run_bounded(ids, 2, collector.poll_backfill, stop_event)
            except Exception as exc:
                logger.exception("Backfill loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            except TimeoutError:
                pass

    async def _outbox_and_merge_loop() -> None:
        while not stop_event.is_set():
            try:
                with sf() as session:
                    flush_due_merge_windows(session)
                while not stop_event.is_set():
                    handled = await dispatcher.dispatch_one()
                    if not handled:
                        break
            except Exception as exc:
                logger.exception("Outbox loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set():
            try:
                with sf() as session, immediate_transaction(session):
                    session.merge(
                        WorkerHeartbeat(
                            name="worker",
                            status="running",
                            ws_connected=market.connected,
                            details_json=json.dumps({"enable_market_ws": cfg.enable_market_ws}),
                            updated_at_ms=now_ms(),
                        )
                    )
            except Exception as exc:
                logger.warning("Heartbeat write failed: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=10.0)
            except TimeoutError:
                pass

    async def _peak_sync_loop() -> None:
        while not stop_event.is_set():
            try:
                if not market.ws_connected:
                    with sf() as session:
                        active_syms = list(
                            session.scalars(
                                select(ActivePosition.symbol)
                                .join(Trader, Trader.id == ActivePosition.trader_id)
                                .where(Trader.paused.is_(False))
                                .distinct()
                            ).all()
                        )
                        proxy_urls = [p.url for p in candidate_proxies_global(session, secret_key)]
                    real_syms = [s for s in active_syms if s]
                    if real_syms:
                        await market.ensure_fresh(real_syms, binance, max_age_ms=2500, proxy_urls=proxy_urls)
                collector.sync_live_peaks()
            except Exception as exc:
                logger.debug("Peak sync error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except TimeoutError:
                pass

    logger.info("Copytrade worker started (db=%s)", cfg.database_path)
    tasks = [
        asyncio.create_task(_live_poll_loop(), name="live-poll"),
        asyncio.create_task(_backfill_loop(), name="backfill"),
        asyncio.create_task(_outbox_and_merge_loop(), name="outbox"),
        asyncio.create_task(_heartbeat_loop(), name="heartbeat"),
        asyncio.create_task(_peak_sync_loop(), name="peak-sync"),
    ]
    if ws_task is not None:
        tasks.append(ws_task)

    try:
        await stop_event.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runtime.aclose()
        logger.info("Copytrade worker stopped")


def main() -> None:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
