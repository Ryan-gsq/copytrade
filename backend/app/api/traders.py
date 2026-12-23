from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..models import (
    AdminSession,
    OrderRecord,
    Position,
    ProxyNode,
    RiskHistory,
    RiskRule,
    RiskState,
    SubscriptionOverride,
    Trader,
)
from ..ports.exchange import ExchangeAdapter
from ..queries.analytics import get_trader_analytics, get_trader_equity_cashflow
from ..queries.ledger import (
    ledger_page,
    matched_order_ids,
    operations_funds_overview,
    round_history,
    snapshot_history,
)
from ..queries.traders import get_transfers_with_context, list_trader_summaries
from ..schemas import (
    ActivePositionOut,
    AnalyticsOut,
    EquityCashflowOut,
    FollowTraderRequest,
    OrdersPageOut,
    RiskHistoryOut,
    RiskRuleOut,
    RiskRuleUpdate,
    SubscriptionOverrideUpdate,
    TargetMatrixRowOut,
    TraderConfigUpdate,
    TraderDetailOut,
    TraderSummaryOut,
    TransfersPageOut,
)
from ..services.policies import parse_rule_thresholds
from ..services.presenter import (
    build_trader_matrix,
    closed_position_to_out,
    order_to_out,
    portfolio_positions,
    risk_history_to_out,
    rule_to_out,
    trader_to_summary,
)
from ..services.proxy import build_proxy_url
from ..storage.progress import get_sync_state
from .deps import get_app_settings, get_binance, get_db, require_admin

router = APIRouter(prefix="/api/traders", tags=["traders"])


def _get_trader_or_404(session: Session, trader_id: str) -> Trader:
    trader = session.get(Trader, trader_id)
    if trader is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该交易员")
    return trader


@router.get("", response_model=list[TraderSummaryOut])
def list_traders(
    sort: str = Query(default="risk"),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[TraderSummaryOut]:
    return list_trader_summaries(session, sort=sort)


@router.post("", response_model=TraderSummaryOut, status_code=status.HTTP_201_CREATED)
async def follow_trader(
    body: FollowTraderRequest,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    binance: ExchangeAdapter = Depends(get_binance),
) -> TraderSummaryOut:
    parsed = binance.parse_portfolio(body.portfolio_id)
    if parsed is None:
        raise HTTPException(status_code=400, detail="请输入有效的 19 位组合 ID 或币安带单链接")

    pid = parsed.portfolio_id
    trader_id = parsed.value
    existing = session.get(Trader, trader_id)
    if existing is not None:
        return trader_to_summary(session, existing)

    primary_node = session.get(ProxyNode, body.primary_proxy_id)
    if primary_node is None:
        raise HTTPException(status_code=400, detail="指定的主代理不存在")

    nickname = f"组合 {pid[-6:]}"
    avatar_url = None
    portfolio_type = "PUBLIC"
    position_show = True
    try:
        proxy_url = build_proxy_url(primary_node, settings.resolved_secret_key())
        detail, _ = await binance.get_detail(pid, proxy_url=proxy_url)
        nickname = str(detail.get("nickname") or nickname)
        avatar_url = detail.get("avatarUrl")
        portfolio_type = str(detail.get("portfolioType") or "PUBLIC")
        position_show = bool(detail.get("positionShow", True))
    except Exception:
        # Allow queuing even if API container cannot reach Binance directly (worker will use configured proxy)
        pass

    ts = now_ms()
    primary_node = session.get(ProxyNode, body.primary_proxy_id)
    with immediate_transaction(session):
        t = Trader(
            id=trader_id,
            exchange=parsed.exchange,
            portfolio_id=pid,
            nickname=nickname,
            avatar_url=avatar_url,
            portfolio_type=portfolio_type,
            position_show=position_show,
            sync_status="syncing",
            priority=body.priority,
            poll_interval_seconds=body.poll_interval_seconds,
            transfer_interval_seconds=body.transfer_interval_seconds,
            history_interval_seconds=body.history_interval_seconds,
            equity_interval_seconds=body.equity_interval_seconds,
            primary_proxy_id=body.primary_proxy_id,
            fallback_proxy_ids_json=json.dumps(body.fallback_proxy_ids),
            active_proxy_name=primary_node.name if primary_node else "DIRECT",
            sync_started_at_ms=ts,
            initial_sync_done=False,
            backfill_progress="等待后台采集",
            force_refresh_requested_at_ms=ts,
            created_at_ms=ts,
        )
        session.add(t)
    return trader_to_summary(session, _get_trader_or_404(session, trader_id))


@router.get("/{trader_id}", response_model=TraderDetailOut)
def get_trader(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> TraderDetailOut:
    t = _get_trader_or_404(session, trader_id)
    summary = trader_to_summary(session, t)
    _, risk, positions = portfolio_positions(session, t)
    return TraderDetailOut(
        **summary.model_dump(),
        **risk.model_dump(),
        description=t.description,
        positions=positions,
    )


@router.patch("/{trader_id}", response_model=TraderSummaryOut)
def update_trader(
    trader_id: str,
    body: TraderConfigUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> TraderSummaryOut:
    t = _get_trader_or_404(session, trader_id)
    with immediate_transaction(session):
        if body.priority is not None:
            t.priority = body.priority
        if body.poll_interval_seconds is not None:
            t.poll_interval_seconds = body.poll_interval_seconds
        if body.transfer_interval_seconds is not None:
            t.transfer_interval_seconds = body.transfer_interval_seconds
        if body.history_interval_seconds is not None:
            t.history_interval_seconds = body.history_interval_seconds
        if body.equity_interval_seconds is not None:
            t.equity_interval_seconds = body.equity_interval_seconds
        if body.primary_proxy_id is not None:
            node = session.get(ProxyNode, body.primary_proxy_id)
            if node is None:
                raise HTTPException(status_code=400, detail="指定的主代理不存在")
            t.primary_proxy_id = node.id
            t.active_proxy_name = node.name
        if body.fallback_proxy_ids is not None:
            t.fallback_proxy_ids_json = json.dumps(body.fallback_proxy_ids)
        if body.paused is not None:
            t.paused = body.paused
            if body.paused:
                t.sync_status = "paused"
            else:
                t.sync_status = "healthy" if t.initial_sync_done else "syncing"
                t.force_refresh_requested_at_ms = now_ms()
        if body.muted is not None:
            t.muted = body.muted
        t.config_version += 1
    return trader_to_summary(session, _get_trader_or_404(session, trader_id))


@router.delete("/{trader_id}")
def unfollow_trader(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    with immediate_transaction(session):
        _get_trader_or_404(session, trader_id)
        session.execute(delete(Trader).where(Trader.id == trader_id))
    return {"ok": True}


@router.post("/{trader_id}/refresh")
def request_refresh(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    t = _get_trader_or_404(session, trader_id)
    with immediate_transaction(session):
        t.force_refresh_requested_at_ms = now_ms()
        if not t.paused:
            t.sync_status = "syncing"
        perf_state = get_sync_state(session, trader_id, "performance", "backfill")
        if perf_state is not None:
            perf_state.next_due_ms = 0
    return {"ok": True}


@router.get("/{trader_id}/positions", response_model=list[ActivePositionOut])
def get_positions(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[ActivePositionOut]:
    _, _, positions = portfolio_positions(session, _get_trader_or_404(session, trader_id))
    return positions


@router.get("/{trader_id}/closed-positions")
def get_closed_positions(
    trader_id: str,
    cycle: int | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=200),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    _get_trader_or_404(session, trader_id)
    filters = [Position.trader_id == trader_id, Position.closed_at_ms > 0]
    if cycle is not None:
        filters.append(Position.round_start_ms == cycle)
    total = session.scalar(select(func.count(Position.id)).where(*filters))
    rows = session.scalars(select(Position).where(*filters).order_by(
        Position.closed_at_ms.desc(), Position.id.desc(),
    ).offset((page - 1) * page_size).limit(page_size))
    return {"items": [closed_position_to_out(c) for c in rows], "total": total}


@router.get("/{trader_id}/ledger")
def get_ledger(
    trader_id: str, timeline: bool = True, lifecycle: str | None = None, operation: str | None = None,
    cycle: int | None = None, symbol: str | None = None, side: Literal["BUY", "SELL"] | None = None,
    page: int = Query(default=1, ge=1), page_size: int = Query(default=30, ge=1, le=100),
    _admin: AdminSession = Depends(require_admin), session: Session = Depends(get_db),
) -> dict[str, Any]:
    _get_trader_or_404(session, trader_id)
    return ledger_page(session, trader_id, timeline=timeline, lifecycle=lifecycle, cycle=cycle, operation=operation,
                       symbol=symbol, side=side, page=page, size=page_size)


@router.get("/{trader_id}/rounds")
def get_rounds(
    trader_id: str, _admin: AdminSession = Depends(require_admin), session: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    return round_history(session, _get_trader_or_404(session, trader_id))


@router.get("/{trader_id}/operations-funds")
def get_operations_funds(
    trader_id: str,
    cycle: int | None = None,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    return operations_funds_overview(session, _get_trader_or_404(session, trader_id), cycle=cycle)


@router.get("/{trader_id}/snapshots")
def get_snapshots(
    trader_id: str, cycle: int, page: int = Query(default=1, ge=1), page_size: int = Query(default=30, ge=1, le=100),
    _admin: AdminSession = Depends(require_admin), session: Session = Depends(get_db),
) -> dict[str, Any]:
    _get_trader_or_404(session, trader_id)
    return snapshot_history(session, trader_id, cycle, page, page_size)


@router.get("/{trader_id}/orders", response_model=OrdersPageOut)
def get_orders(
    trader_id: str,
    unmatched: bool = False,
    symbol: str | None = Query(default=None),
    side: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=40, ge=1, le=200),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> OrdersPageOut:
    _get_trader_or_404(session, trader_id)
    matched = OrderRecord.id.in_(matched_order_ids(trader_id))
    stmt = select(OrderRecord, matched).where(OrderRecord.trader_id == trader_id)
    if unmatched:
        stmt = stmt.where(~matched)
    if symbol and symbol.strip():
        sym_u = symbol.strip().upper()
        stmt = stmt.where(OrderRecord.symbol == sym_u)
    if side and side.upper() in ("BUY", "SELL"):
        stmt = stmt.where(OrderRecord.side == side.upper())
    total = session.scalar(stmt.with_only_columns(func.count(OrderRecord.id))) or 0
    rows = list(
        session.execute(
            stmt.order_by(OrderRecord.order_update_time_ms.desc(), OrderRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    syms = list(
        session.scalars(
            select(OrderRecord.symbol)
            .where(OrderRecord.trader_id == trader_id)
            .distinct()
            .order_by(OrderRecord.symbol.asc())
        ).all()
    )
    return OrdersPageOut(
        items=[order_to_out(r, matched=bool(linked)) for r, linked in rows],
        total=total,
        page=page,
        page_size=page_size,
        symbols=syms,
    )


@router.get("/{trader_id}/equity-cashflow", response_model=EquityCashflowOut)
def get_equity_cashflow(
    trader_id: str,
    range: str = Query(default="30D"),
    tz: str | None = Query(default=None),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> EquityCashflowOut:
    _get_trader_or_404(session, trader_id)
    return get_trader_equity_cashflow(session, trader_id, range_str=range, tz=tz)


@router.get("/{trader_id}/transfers", response_model=TransfersPageOut)
def get_transfers(
    trader_id: str,
    direction: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> TransfersPageOut:
    _get_trader_or_404(session, trader_id)
    return get_transfers_with_context(session, trader_id, direction=direction, page=page, page_size=page_size)


@router.get("/{trader_id}/analytics", response_model=AnalyticsOut)
def get_analytics(
    trader_id: str,
    range: str = Query(default="30D"),
    tz: str | None = Query(default=None),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> AnalyticsOut:
    t = _get_trader_or_404(session, trader_id)
    return get_trader_analytics(session, t, range_str=range, tz=tz)


@router.get("/{trader_id}/risk-history", response_model=list[RiskHistoryOut])
def get_risk_history(
    trader_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[RiskHistoryOut]:
    _get_trader_or_404(session, trader_id)
    rows = list(
        session.scalars(
            select(RiskHistory)
            .where(RiskHistory.trader_id == trader_id)
            .order_by(RiskHistory.occurred_at_ms.desc())
            .limit(limit)
        ).all()
    )
    return [risk_history_to_out(r) for r in rows]


@router.get("/{trader_id}/subscriptions", response_model=list[TargetMatrixRowOut])
def get_trader_subscriptions(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[TargetMatrixRowOut]:
    _get_trader_or_404(session, trader_id)
    return build_trader_matrix(session, trader_id)


@router.put("/{trader_id}/subscriptions", response_model=list[TargetMatrixRowOut])
def update_trader_subscription(
    trader_id: str,
    body: SubscriptionOverrideUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[TargetMatrixRowOut]:
    t = _get_trader_or_404(session, trader_id)
    with immediate_transaction(session):
        ov = session.scalar(
            select(SubscriptionOverride).where(
                SubscriptionOverride.trader_id == trader_id,
                SubscriptionOverride.target_id == body.target_id,
                SubscriptionOverride.topic == body.topic,
            )
        )
        if body.state == "inherit":
            if ov is not None:
                session.delete(ov)
        elif ov is None:
            session.add(
                SubscriptionOverride(
                    trader_id=trader_id,
                    target_id=body.target_id,
                    topic=body.topic,
                    state=body.state,
                    updated_at_ms=now_ms(),
                )
            )
        else:
            ov.state = body.state
            ov.updated_at_ms = now_ms()
        t.config_version += 1
    return build_trader_matrix(session, trader_id)


@router.get("/{trader_id}/rules", response_model=list[RiskRuleOut])
def get_trader_rules(
    trader_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[RiskRuleOut]:
    _get_trader_or_404(session, trader_id)
    g_rules = list(session.scalars(select(RiskRule).where(RiskRule.trader_id.is_(None)).order_by(RiskRule.metric)).all())
    o_rules = {
        r.metric: r for r in session.scalars(select(RiskRule).where(RiskRule.trader_id == trader_id)).all()
    }
    return [rule_to_out(o_rules.get(r.metric, r)) for r in g_rules]


@router.put("/{trader_id}/rules/{metric}", response_model=RiskRuleOut)
def override_trader_rule(
    trader_id: str,
    metric: str,
    body: RiskRuleUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> RiskRuleOut:
    _get_trader_or_404(session, trader_id)
    base = session.scalar(select(RiskRule).where(RiskRule.trader_id.is_(None), RiskRule.metric == metric))
    if base is None:
        raise HTTPException(status_code=404, detail="未找到该风险规则")
    ts = now_ms()
    with immediate_transaction(session):
        ov = session.scalar(select(RiskRule).where(RiskRule.trader_id == trader_id, RiskRule.metric == metric))
        try:
            next_trig, next_rec = parse_rule_thresholds(
                metric=metric,
                comparator=base.comparator,
                current_trigger=ov.trigger_value if ov else base.trigger_value,
                current_recover=ov.recover_value if ov else base.recover_value,
                trigger_value=body.trigger_value,
                recover_value=body.recover_value,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if ov is None:
            ov = RiskRule(
                id=f"rule:{uuid.uuid4().hex[:10]}",
                trader_id=trader_id,
                metric=base.metric,
                name=base.name,
                description=base.description,
                unit=base.unit,
                comparator=base.comparator,
                trigger_value=str(next_trig),
                recover_value=str(next_rec),
                enabled=body.enabled if body.enabled is not None else base.enabled,
                version=base.version + 1,
                updated_at_ms=ts,
            )
            session.add(ov)
            # Clear stale RiskState from the overridden global rule for this trader
            session.execute(delete(RiskState).where(RiskState.trader_id == trader_id, RiskState.rule_id == base.id))
        else:
            if body.trigger_value is not None:
                ov.trigger_value = str(next_trig)
            if body.recover_value is not None:
                ov.recover_value = str(next_rec)
            if body.enabled is not None:
                ov.enabled = body.enabled
                if not body.enabled:
                    session.execute(delete(RiskState).where(RiskState.trader_id == trader_id, RiskState.rule_id == ov.id))
            ov.version += 1
            ov.updated_at_ms = ts
    saved = session.scalar(select(RiskRule).where(RiskRule.trader_id == trader_id, RiskRule.metric == metric))
    assert saved is not None
    return rule_to_out(saved)


@router.delete("/{trader_id}/rules/{metric}")
def reset_trader_rule(
    trader_id: str,
    metric: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    _get_trader_or_404(session, trader_id)
    with immediate_transaction(session):
        ov = session.scalar(select(RiskRule).where(RiskRule.trader_id == trader_id, RiskRule.metric == metric))
        if ov is not None:
            session.execute(delete(RiskState).where(RiskState.trader_id == trader_id, RiskState.rule_id == ov.id))
            session.delete(ov)
    return {"ok": True}
