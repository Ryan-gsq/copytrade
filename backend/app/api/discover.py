from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..domain.analytics import TransferSummaryRow, compute_in_position_deposit_stats
from ..domain.types import ZERO, TransferFact, d_str, ms_to_iso, to_decimal
from ..models import AdminSession, ProxyNode, Trader
from ..ports.exchange import ExchangeAdapter
from ..schemas import DiscoverCandidateOut, DiscoverPreviewOut, DiscoverSearchOut
from ..services.proxy import build_proxy_url
from .deps import get_app_settings, get_binance, get_db, require_admin

router = APIRouter(prefix="/api/discover", tags=["discover"])


def _resolve_proxy(session: Session, settings: Settings, proxy_id: str | None) -> str | None:
    if not proxy_id or proxy_id == "DIRECT":
        return None
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        return None
    return build_proxy_url(node, settings.resolved_secret_key())


def _followed_set(session: Session) -> set[str]:
    return set(session.scalars(select(Trader.portfolio_id)).all())


def _row_to_candidate(row: dict[str, Any], followed: set[str]) -> DiscoverCandidateOut:
    pid = str(row.get("leadPortfolioId") or "")
    raw_chart = row.get("chartItems") or []
    chart = []
    if isinstance(raw_chart, list):
        for pt in raw_chart:
            if isinstance(pt, dict):
                chart.append({"t": pt.get("dateTime"), "v": str(pt.get("value", 0))})
            elif isinstance(pt, (int, float, str)):
                chart.append({"v": str(pt)})
    return DiscoverCandidateOut(
        portfolio_id=pid,
        nickname=str(row.get("nickname") or f"组合 {pid[-6:]}"),
        avatar_url=row.get("avatarUrl"),
        portfolio_type=str(row.get("portfolioType") or "PUBLIC"),
        sign_tradfi=bool(row.get("tradFiTag") or row.get("signTradFi") or False),
        api_key_tag=bool(row.get("apiKeyTag") or False),
        roi=d_str(to_decimal(row.get("roi")), 2) or "0",
        pnl=d_str(to_decimal(row.get("pnl")), 2) or "0",
        mdd=d_str(to_decimal(row.get("mdd")), 2) or "0",
        win_rate=d_str(to_decimal(row.get("winRate")), 2) or "0",
        copy_aum=d_str(to_decimal(row.get("copyAum") or row.get("aum")), 2) or "0",
        copier_pnl=d_str(to_decimal(row.get("copierPnl")), 2) or "0",
        margin_balance=d_str(to_decimal(row.get("marginBalance")), 2) if row.get("marginBalance") is not None else None,
        current_copy_count=int(row.get("currentCopyCount") or 0),
        max_copy_count=int(row.get("maxCopyCount") or 0),
        start_time=ms_to_iso(int(row["startTime"])) if row.get("startTime") else None,
        chart_items=chart,
        already_followed=pid in followed,
    )


@router.get("/search", response_model=DiscoverSearchOut)
async def search_traders(
    q: str = Query(default=""),
    time_range: str = Query(default="30D"),
    sort: str = Query(default="ROI"),
    portfolio_type: str = Query(default="ALL"),
    hide_full: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    proxy_id: str | None = Query(default=None),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    binance: ExchangeAdapter = Depends(get_binance),
) -> DiscoverSearchOut:
    proxy_url = _resolve_proxy(session, settings, proxy_id)
    followed = _followed_set(session)
    direct_key = binance.parse_portfolio(q) if q.strip() else None
    direct_pid = direct_key.portfolio_id if direct_key else None

    if direct_pid:
        try:
            detail, _ = await binance.get_detail(direct_pid, proxy_url=proxy_url)
            perf, _ = await binance.get_performance(direct_pid, time_range=time_range, proxy_url=proxy_url)
            chart_raw, _ = await binance.get_chart_data(direct_pid, data_type="ROI", time_range=time_range, proxy_url=proxy_url)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"查询币安失败：{exc}") from exc
        merged = {**detail, **(perf or {}), "chartItems": chart_raw}
        return DiscoverSearchOut(
            items=[_row_to_candidate(merged, followed)],
            total=1,
            page=1,
            page_size=1,
            mode="direct",
        )

    try:
        rows, total, _ = await binance.query_list(
            nickname=q,
            time_range=time_range,
            data_type=sort,
            portfolio_type=portfolio_type,
            hide_full=hide_full,
            page_number=page,
            page_size=page_size,
            proxy_url=proxy_url,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"查询币安列表失败（可在设置页配置代理节点）：{exc}") from exc

    return DiscoverSearchOut(
        items=[_row_to_candidate(r, followed) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        mode="list",
    )


@router.get("/preview/{portfolio_id}", response_model=DiscoverPreviewOut)
async def preview_trader(
    portfolio_id: str,
    proxy_id: str | None = Query(default=None),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    binance: ExchangeAdapter = Depends(get_binance),
) -> DiscoverPreviewOut:
    parsed = binance.parse_portfolio(portfolio_id)
    if parsed is None:
        raise HTTPException(status_code=400, detail="无效的组合 ID")
    pid = parsed.portfolio_id
    proxy_url = _resolve_proxy(session, settings, proxy_id)
    followed = _followed_set(session)

    try:
        detail, _ = await binance.get_detail(pid, proxy_url=proxy_url)
        perf, _ = await binance.get_performance(pid, time_range="30D", proxy_url=proxy_url)
        chart_raw, _ = await binance.get_chart_data(pid, data_type="ROI", time_range="30D", proxy_url=proxy_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"预览加载失败：{exc}") from exc

    transfers: list[TransferFact] = []
    try:
        transfers, _, _ = await binance.get_transfers(pid, page_number=1, page_size=50, proxy_url=proxy_url)
    except Exception:
        pass

    ph_rows: list[dict[str, Any]] = []
    try:
        ph_rows, _, _ = await binance.get_position_history(pid, page_number=1, page_size=100, proxy_url=proxy_url)
    except Exception:
        pass

    positions = []
    try:
        pos_items, _, _ = await binance.get_positions(pid, proxy_url=proxy_url)
        positions = [
            {
                "symbol": p.symbol,
                "position_side": "LONG" if (p.position_side == "BOTH" and p.quantity > 0) or p.position_side == "LONG" else "SHORT",
                "quantity": d_str(abs(p.quantity)) or "0",
                "entry_price": d_str(p.entry_price) or "0",
                "mark_price": d_str(p.mark_price) or "0",
                "unrealized_pnl": d_str(p.unrealized_pnl, 2) or "0",
                "leverage": d_str(p.leverage) or "1",
            }
            for p in pos_items[:10]
        ]
    except Exception:
        pass

    # Approximate in-position deposit ratio by overlapping transfer timestamps with historical position windows
    intervals: list[tuple[int, int]] = []
    for r in ph_rows:
        op = int(r.get("opened") or 0)
        cl = int(r.get("closed") or r.get("updateTime") or 10**15)
        if op > 0:
            intervals.append((op, cl))

    summary_rows: list[TransferSummaryRow] = []
    for tf in transfers:
        in_pos = any(op <= tf.occurred_at_ms <= cl for op, cl in intervals)
        summary_rows.append(
            TransferSummaryRow(
                occurred_at_ms=tf.occurred_at_ms,
                direction=tf.direction,
                trans_type=tf.trans_type,
                amount=tf.amount,
                floating_pnl=None,
                in_position=in_pos,
            )
        )
    cf = compute_in_position_deposit_stats(summary_rows)
    margin = to_decimal(detail.get("marginBalance"))
    copy_aum = to_decimal(detail.get("copyAum") or detail.get("aumAmount"))
    mult = d_str(copy_aum / margin, 2) if margin > ZERO else None

    merged = {**detail, **(perf or {}), "chartItems": chart_raw}
    return DiscoverPreviewOut(
        candidate=_row_to_candidate(merged, followed),
        position_show=bool(detail.get("positionShow", True)),
        close_lead_count=int(detail.get("closeLeadCount") or 0),
        profit_sharing_rate=d_str(to_decimal(detail.get("profitSharingRate")), 2) or "0",
        description=detail.get("descTranslate") or detail.get("description"),
        aum_multiplier=mult,
        in_position_deposit_ratio_pct=str(cf["in_position_deposit_ratio_pct"]),
        total_deposit=str(cf["total_deposit"]),
        total_withdrawal=str(cf["total_withdrawal"]),
        averaging_rounds=int(str(cf["averaging_rounds"])),
        recent_transfers=[
            {
                "occurred_at": ms_to_iso(tf.occurred_at_ms),
                "direction": tf.direction,
                "trans_type": tf.trans_type,
                "coin": tf.coin,
                "amount": d_str(tf.amount, 2),
            }
            for tf in transfers[:10]
        ],
        sample_positions=positions,
    )
