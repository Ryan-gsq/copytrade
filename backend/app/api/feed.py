from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..domain.analytics import TransferSummaryRow, compute_in_position_deposit_stats
from ..domain.types import d_str, ms_to_iso, to_decimal
from ..models import AdminSession, FeedEvent, OutboxTask, Trader, TransferRecord
from ..schemas import EventLandingOut, FeedEventOut, FeedPageOut
from ..services.presenter import feed_event_to_out, portfolio_positions, trader_to_summary
from .deps import get_db, require_admin, require_admin_short

router = APIRouter(tags=["feed"])

MAX_SSE_PER_SESSION = 8
MAX_PRICE_STREAM_SYMBOLS = 50
SSE_SESSION_RECHECK_SECONDS = 30.0


def _sse_counts(request: Request) -> dict[str, int]:
    counts: dict[str, int] | None = getattr(request.app.state, "_sse_counts", None)
    if counts is None:
        counts = {}
        request.app.state._sse_counts = counts
    return counts


def _acquire_sse_slot(request: Request, session_id: str) -> dict[str, int]:
    counts = _sse_counts(request)
    cur = counts.get(session_id, 0)
    if cur >= MAX_SSE_PER_SESSION:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"当前会话并发实时连接数已达上限（{MAX_SSE_PER_SESSION}）",
        )
    counts[session_id] = cur + 1
    return counts


def _release_sse_slot(counts: dict[str, int], session_id: str) -> None:
    rem = counts.get(session_id, 0) - 1
    if rem <= 0:
        counts.pop(session_id, None)
    else:
        counts[session_id] = rem


def _is_session_active(sf: Any, session_id: str) -> bool:
    try:
        sid = int(session_id)
    except ValueError:
        return False
    ts = now_ms()
    try:
        with sf() as session:
            row = session.get(AdminSession, sid)
            return row is not None and row.revoked_at_ms is None and row.expires_at_ms > ts
    except Exception:
        return False


def _attach_deliveries(session: Session, events: list[FeedEvent]) -> list[FeedEventOut]:
    if not events:
        return []
    ids = [e.id for e in events]
    tasks = list(
        session.scalars(
            select(OutboxTask)
            .where(OutboxTask.event_id.in_(ids))
            .order_by(OutboxTask.channel.asc(), OutboxTask.id.asc())
        ).all()
    )
    by_ev: dict[str, list[OutboxTask]] = {}
    for t in tasks:
        by_ev.setdefault(t.event_id, []).append(t)
    return [feed_event_to_out(e, by_ev.get(e.id, [])) for e in events]


@router.get("/api/feed", response_model=FeedPageOut)
def list_feed(
    trader_id: str | None = Query(default=None),
    topics: str | None = Query(default=None, description="Comma-separated: position,funds,risk"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=40, ge=1, le=100),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> FeedPageOut:
    stmt = select(FeedEvent)
    c_stmt = select(func.count(FeedEvent.seq))
    if trader_id:
        stmt = stmt.where(FeedEvent.trader_id == trader_id)
        c_stmt = c_stmt.where(FeedEvent.trader_id == trader_id)

    wanted = sorted({t.strip().lower() for t in (topics or "").split(",") if t.strip()})
    valid_topics = [t for t in wanted if t in {"position", "funds", "risk"}]
    if valid_topics:
        cond = or_(*(FeedEvent.matched_topics_json.contains(f'"{t}"') for t in valid_topics))
        stmt = stmt.where(cond)
        c_stmt = c_stmt.where(cond)
    elif wanted:
        return FeedPageOut(items=[], total=0, page=page, page_size=page_size)

    total = session.scalar(c_stmt) or 0
    page_rows = list(
        session.scalars(
            stmt.order_by(FeedEvent.occurred_at_ms.desc(), FeedEvent.seq.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )

    return FeedPageOut(
        items=_attach_deliveries(session, page_rows),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/api/events/stream")
async def stream_events(
    request: Request,
    since_seq: int | None = Query(default=None),
    admin_id: str = Depends(require_admin_short),
) -> StreamingResponse:
    sf = request.app.state.session_factory
    counts = _acquire_sse_slot(request, admin_id)
    try:
        last_id_hdr = request.headers.get("last-event-id")
        cursor = since_seq
        if cursor is None and last_id_hdr and last_id_hdr.isdigit():
            cursor = int(last_id_hdr)
        if cursor is None:
            with sf() as session:
                cursor = int(session.scalar(select(func.max(FeedEvent.seq))) or 0)
    except Exception:
        _release_sse_slot(counts, admin_id)
        raise

    async def _gen() -> AsyncIterator[str]:
        nonlocal cursor
        assert cursor is not None
        last_auth_check = time.monotonic()
        try:
            yield f"event: ready\ndata: {json.dumps({'cursor': cursor, 'at': ms_to_iso(now_ms())})}\n\n"
            ticks = 0
            while True:
                if await request.is_disconnected():
                    break
                if time.monotonic() - last_auth_check >= SSE_SESSION_RECHECK_SECONDS:
                    last_auth_check = time.monotonic()
                    if not _is_session_active(sf, admin_id):
                        yield 'event: unauthorized\ndata: {"reason":"session_revoked"}\n\n'
                        break
                try:
                    with sf() as session:
                        new_events = list(
                            session.scalars(
                                select(FeedEvent)
                                .where(FeedEvent.seq > cursor)
                                .order_by(FeedEvent.seq.asc())
                                .limit(50)
                            ).all()
                        )
                        if new_events:
                            dtos = _attach_deliveries(session, new_events)
                            for dto in dtos:
                                cursor = dto.seq
                                yield f"id: {dto.seq}\nevent: feed\ndata: {dto.model_dump_json()}\n\n"
                except Exception:
                    pass
                ticks += 1
                if ticks % 10 == 0:
                    yield f"event: heartbeat\ndata: {json.dumps({'at': ms_to_iso(now_ms())})}\n\n"
                await asyncio.sleep(1.5)
        finally:
            _release_sse_slot(counts, admin_id)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/prices/stream")
async def stream_prices(
    request: Request,
    symbols: str = Query(default="", description="Comma-separated symbols, e.g. BTCUSDT,SOXLUSDT"),
    trader_id: str | None = None,
    admin_id: str = Depends(require_admin_short),
) -> StreamingResponse:
    wanted = list(dict.fromkeys(s.strip().upper() for s in symbols.split(",") if s.strip()))
    if len(wanted) > MAX_PRICE_STREAM_SYMBOLS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单次最多订阅 {MAX_PRICE_STREAM_SYMBOLS} 个合约",
        )
    sf = request.app.state.session_factory
    market = getattr(request.app.state, "market_cache", None)
    binance = getattr(request.app.state, "binance", None)
    counts = _acquire_sse_slot(request, admin_id)

    async def _gen() -> AsyncIterator[str]:
        last_auth_check = time.monotonic()
        try:
            while True:
                if await request.is_disconnected():
                    break
                if time.monotonic() - last_auth_check >= SSE_SESSION_RECHECK_SECONDS:
                    last_auth_check = time.monotonic()
                    if not _is_session_active(sf, admin_id):
                        yield 'event: unauthorized\ndata: {"reason":"session_revoked"}\n\n'
                        break
                source = "ws"
                if market is not None and binance is not None and wanted:
                    try:
                        source = await market.ensure_fresh(wanted, binance, max_age_ms=850)
                    except Exception:
                        source = "rest"
                payload_prices: dict[str, str] = {}
                quote_times: list[int] = []
                if market is not None:
                    for sym in wanted:
                        # Only emit symbols with individually fresh quotes (<= 5s old)
                        val = market.get_fresh(sym, max_age_ms=5_000)
                        if val is not None:
                            s_val = d_str(val)
                            if s_val is not None:
                                payload_prices[sym] = s_val
                                qt = market.symbol_updated_ms(sym)
                                if qt > 0:
                                    quote_times.append(qt)
                eff_ts = max(quote_times) if quote_times else now_ms()
                payload: dict[str, Any] = {
                    "prices": payload_prices, "ts": eff_ts, "connected": bool(payload_prices), "source": source,
                }
                if trader_id and payload_prices:
                    with sf() as session:
                        trader = session.get(Trader, trader_id)
                        if trader is not None and not trader.paused:
                            equity, positions = portfolio_positions(session, trader, payload_prices)
                            payload["equity"] = d_str(equity, 2)
                            payload["positions"] = [p.model_dump() for p in positions]
                yield f"event: prices\ndata: {json.dumps(payload)}\n\n"
                await asyncio.sleep(1.0)
        finally:
            _release_sse_slot(counts, admin_id)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/events/{event_id}", response_model=EventLandingOut)
def get_event_landing(
    event_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> EventLandingOut:
    ev = session.scalar(select(FeedEvent).where(FeedEvent.id == event_id))
    if ev is None:
        raise HTTPException(status_code=404, detail="未找到该动态事件")
    ev_out = _attach_deliveries(session, [ev])[0]
    trader = session.get(Trader, ev.trader_id)
    trader_out = trader_to_summary(session, trader) if trader is not None else None
    positions = portfolio_positions(session, trader)[1] if trader is not None else []
    transfers = list(session.scalars(select(TransferRecord).where(TransferRecord.trader_id == ev.trader_id)).all())
    cf = compute_in_position_deposit_stats(
        [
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
    )
    return EventLandingOut(
        event=ev_out,
        trader=trader_out,
        current_positions=positions,
        cashflow_profile=cf,
    )
