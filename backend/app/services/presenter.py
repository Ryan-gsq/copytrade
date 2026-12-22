from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from ..domain.analytics import (
    TransferSummaryRow,
    compute_in_position_deposit_stats,
)
from ..domain.engine import resolve_effective_topic
from ..domain.formatter import format_event_numbers
from ..domain.types import TargetSubscription, Topic, d_str, ms_to_iso, to_decimal
from ..domain.valuation import percentage, position_roe_pct
from ..models import (
    FeedEvent,
    NotificationTarget,
    OrderRecord,
    OutboxTask,
    Position,
    ProjectionHead,
    ProxyNode,
    RiskHistory,
    RiskRule,
    RiskState,
    SubscriptionOverride,
    Trader,
    TransferContextProjection,
    TransferRecord,
)
from ..schemas import (
    ActivePositionOut,
    ClosedPositionOut,
    DeliveryReceiptOut,
    FeedEventOut,
    MatrixCellOut,
    OrderRecordOut,
    PortfolioOut,
    PortfolioRiskOut,
    ProxyNodeOut,
    RiskHistoryOut,
    RiskRuleOut,
    TargetMatrixRowOut,
    TargetOut,
    TraderSummaryOut,
    TransferOut,
)
from ..security import mask_secret
from .ledger import position_metrics
from .policies import get_effective_risk_rules
from .position_risk import ValuedPosition, capital_for, snapshot_equity, value_portfolio, value_positions


def _json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def portfolio_positions(
    session: Session, trader: Trader, prices: dict[str, str] | None = None,
) -> tuple[PortfolioOut, PortfolioRiskOut, list[ActivePositionOut]]:
    portfolio, risk, positions = value_portfolio(session, trader, prices)
    return (
        PortfolioOut.model_validate(portfolio.fields()),
        PortfolioRiskOut.model_validate(risk.fields(portfolio.equity)),
        [_position_to_out(p) for p in positions],
    )


def _position_to_out(value: ValuedPosition) -> ActivePositionOut:
    p, pos, pnl = value.row, value.exposure, value.pnl
    return ActivePositionOut(
        symbol=p.symbol,
        position_side=p.position_side,
        lifecycle_id=p.lifecycle_id,
        quantity=p.quantity,
        entry_price=p.entry_price,
        mark_price=d_str(pos.mark) or "0",
        leverage=p.leverage,
        isolated=p.isolated,
        unrealized_pnl=d_str(pnl, 4) or "0",
        unrealized_pnl_pct=d_str(position_roe_pct(pnl, pos.quantity, pos.mark, to_decimal(p.leverage)), 2) or "0",
        notional_value=d_str(pos.quantity * pos.mark, 2) or "0",
        **value.fields,
        **position_metrics(p, pnl),
        is_estimated=p.is_estimated,
        behavior_tags=[str(x) for x in _json_list(p.behavior_tags_json)],
        opened_at=ms_to_iso(p.opened_at_ms) or "",
        updated_at=ms_to_iso(p.updated_at_ms) or "",
        mfe_pct=p.mfe_pct,
        mfe_pnl=p.mfe_pnl,
        mfe_at=ms_to_iso(p.mfe_at_ms) or "",
        mae_pct=p.mae_pct,
        mae_pnl=p.mae_pnl,
        mae_at=ms_to_iso(p.mae_at_ms) or "",
    )


def closed_position_to_out(c: Position) -> ClosedPositionOut:
    return ClosedPositionOut(
        lifecycle_id=c.lifecycle_id,
        symbol=c.symbol,
        position_side=c.position_side,
        leverage=c.leverage,
        isolated=c.isolated,
        avg_cost=c.entry_price,
        avg_close_price=c.avg_close_price,
        **position_metrics(c),
        closed_volume=c.closed_volume,
        realized_pnl=c.realized_pnl,
        roi_pct=c.roi_pct,
        opened_at=ms_to_iso(c.opened_at_ms) or "",
        closed_at=ms_to_iso(c.closed_at_ms) or "",
        mfe_pct=c.mfe_pct if c.mfe_at_ms else None,
        mfe_pnl=c.mfe_pnl if c.mfe_at_ms else None,
        mae_pct=c.mae_pct if c.mae_at_ms else None,
        mae_pnl=c.mae_pnl if c.mae_at_ms else None,
        mfe_capture_ratio=c.mfe_capture_ratio,
        source=c.source,
        behavior_tags=[str(x) for x in _json_list(c.behavior_tags_json)],
    )


def order_to_out(o: OrderRecord, *, matched: bool = True) -> OrderRecordOut:
    return OrderRecordOut(
        matched=matched,
        id=str(o.id),
        source_id=o.source_id,
        symbol=o.symbol,
        base_asset=o.base_asset,
        quote_asset=o.quote_asset,
        side=o.side,
        position_side=o.position_side,
        order_type=o.order_type,
        executed_qty=o.executed_qty,
        avg_price=o.avg_price,
        quote_value=o.quote_value,
        realized_pnl=o.realized_pnl,
        order_time=ms_to_iso(o.order_time_ms) or "",
        order_update_time=ms_to_iso(o.order_update_time_ms) or "",
    )


def transfer_to_out(tr: TransferRecord, ctx: TransferContextProjection | None = None) -> TransferOut:
    fpnl = ctx.floating_pnl_at_time if ctx is not None else tr.floating_pnl_at_time
    in_pos = ctx.in_position_flag if ctx is not None else tr.in_position_flag
    tags_raw = ctx.context_tags_json if ctx is not None else tr.context_tags_json
    return TransferOut(
        id=str(tr.id),
        source_id=tr.source_id,
        occurred_at=ms_to_iso(tr.occurred_at_ms) or "",
        direction=tr.direction,
        trans_type=tr.trans_type,
        coin=tr.coin,
        amount=tr.amount,
        from_account=tr.from_account,
        to_account=tr.to_account,
        principal_before=tr.principal_before,
        principal_ratio_pct=d_str(percentage(to_decimal(tr.amount), to_decimal(tr.principal_before)), 2),
        floating_pnl_at_time=fpnl,
        in_position_flag=in_pos,
        context_tags=[str(x) for x in _json_list(tags_raw)],
        rule_version=tr.rule_version,
        feed_event_id=tr.feed_event_id,
    )


def delivery_to_out(d: OutboxTask) -> DeliveryReceiptOut:
    return DeliveryReceiptOut(
        id=str(d.id),
        event_id=d.event_id,
        target_id=d.target_id,
        channel=d.channel,
        target_label=d.target_label,
        status=d.status,
        attempts=d.attempts,
        max_attempts=d.max_attempts,
        receipt=d.receipt,
        last_error=d.last_error,
        next_attempt_at=ms_to_iso(d.next_attempt_at_ms),
        sent_at=ms_to_iso(d.sent_at_ms),
        created_at=ms_to_iso(d.created_at_ms) or "",
    )


def feed_event_to_out(ev: FeedEvent, deliveries: list[OutboxTask]) -> FeedEventOut:
    payload = _json_dict(ev.payload_json)
    return FeedEventOut(
        seq=ev.seq,
        id=ev.id,
        trader_id=ev.trader_id,
        trader_name=ev.trader_name,
        primary_topic=ev.primary_topic,
        matched_topics=[str(x) for x in _json_list(ev.matched_topics_json)],
        action=ev.action,
        symbol=ev.symbol,
        position_side=ev.position_side,
        title=ev.title,
        summary=format_event_numbers(ev.summary),
        merge_count=ev.merge_count,
        merge_window_seconds=ev.merge_window_seconds,
        has_risk=ev.has_risk,
        risk_reason=ev.risk_reason,
        rule_version=ev.rule_version,
        payload=payload,
        evidence=_json_dict(ev.evidence_json),
        occurred_at=ms_to_iso(ev.occurred_at_ms) or "",
        created_at=ms_to_iso(ev.created_at_ms) or "",
        deliveries=[delivery_to_out(d) for d in deliveries],
    )


def build_trader_summary(
    t: Trader,
    *,
    positions: list[Position],
    transfer_rows: list[TransferSummaryRow],
    latest_ev: FeedEvent | None,
    has_active_risk: bool,
) -> TraderSummaryOut:
    portfolio, _, _ = value_positions(
        t, positions, {}, snapshot_equity(t), capital_for(t, transfer_rows), {}, priced=False,
    )
    cf = compute_in_position_deposit_stats(transfer_rows)

    return TraderSummaryOut(
        id=t.id,
        exchange=t.exchange,
        portfolio_id=t.portfolio_id,
        nickname=t.nickname,
        avatar_url=t.avatar_url,
        portfolio_type=t.portfolio_type,
        position_show=t.position_show,
        sign_tradfi=t.sign_tradfi,
        close_lead_count=t.close_lead_count,
        profit_sharing_rate=t.profit_sharing_rate,
        start_time=ms_to_iso(t.start_time_ms),
        margin_balance=t.margin_balance,
        **PortfolioOut.model_validate(portfolio.fields()).model_dump(),
        copy_aum=t.copy_aum,
        copier_pnl=t.copier_pnl,
        current_copy_count=t.current_copy_count,
        max_copy_count=t.max_copy_count,
        total_copy_count=t.total_copy_count,
        pnl_7d=t.pnl_7d,
        pnl_30d=t.pnl_30d,
        roi_30d=t.roi_30d,
        mdd_30d=t.mdd_30d,
        win_rate_30d=t.win_rate_30d,
        active_position_count=len(positions),
        in_position_deposit_ratio_pct=str(cf["in_position_deposit_ratio_pct"]),
        sync_status="paused" if t.paused else t.sync_status,
        paused=t.paused,
        muted=t.muted,
        priority=t.priority,
        poll_interval_seconds=t.poll_interval_seconds,
        primary_proxy_id=t.primary_proxy_id,
        fallback_proxy_ids=[str(x) for x in _json_list(t.fallback_proxy_ids_json)],
        active_proxy_name=t.active_proxy_name,
        active_proxy_latency_ms=t.active_proxy_latency_ms,
        initial_sync_done=t.initial_sync_done,
        backfill_progress=t.backfill_progress,
        last_trusted_at=ms_to_iso(t.last_trusted_at_ms),
        last_event_at=ms_to_iso(t.last_event_at_ms),
        last_error=t.last_error,
        recent_event_title=latest_ev.title if latest_ev else None,
        recent_event_topics=[str(x) for x in _json_list(latest_ev.matched_topics_json)] if latest_ev else [],
        recent_event_at=ms_to_iso(latest_ev.occurred_at_ms) if latest_ev else None,
        has_active_risk=has_active_risk,
        created_at=ms_to_iso(t.created_at_ms) or "",
    )


def load_transfer_summary_rows(
    session: Session,
    trader_ids: list[str],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, list[TransferSummaryRow]]:
    """Load transfer summary rows joined with the active `transfer_context` projection."""
    if not trader_ids:
        return {}
    stmt = (
        select(
            TransferRecord.trader_id,
            TransferRecord.occurred_at_ms,
            TransferRecord.direction,
            TransferRecord.trans_type,
            TransferRecord.amount,
            TransferRecord.coin,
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
        .where(TransferRecord.trader_id.in_(trader_ids))
    )
    if start_ms is not None:
        stmt = stmt.where(TransferRecord.occurred_at_ms >= start_ms)
    if end_ms is not None:
        stmt = stmt.where(TransferRecord.occurred_at_ms < end_ms)

    grouped: dict[str, list[TransferSummaryRow]] = defaultdict(list)
    for r in session.execute(stmt).all():
        has_ctx = r.run_id is not None
        fpnl_raw = r.ctx_fpnl if has_ctx else r.floating_pnl_at_time
        in_pos = bool(r.ctx_in_pos) if has_ctx else bool(r.in_position_flag)
        grouped[r.trader_id].append(
            TransferSummaryRow(
                occurred_at_ms=r.occurred_at_ms,
                direction=r.direction,
                trans_type=r.trans_type,
                amount=to_decimal(r.amount),
                coin=r.coin,
                floating_pnl=to_decimal(fpnl_raw) if fpnl_raw is not None else None,
                in_position=in_pos,
            )
        )
    return grouped


def trader_to_summary(session: Session, t: Trader) -> TraderSummaryOut:
    positions = list(session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == t.id)).all())
    t_rows = load_transfer_summary_rows(session, [t.id]).get(t.id, [])
    latest_ev = session.scalar(
        select(FeedEvent).where(FeedEvent.trader_id == t.id).order_by(FeedEvent.occurred_at_ms.desc(), FeedEvent.seq.desc()).limit(1)
    )
    eff_rules = get_effective_risk_rules(session, t.id)
    enabled_rule_ids = [r.rule_id for r in eff_rules.values() if r.enabled]
    if enabled_rule_ids:
        active_risk = (
            session.scalar(
                select(func.count(RiskState.id)).where(
                    RiskState.trader_id == t.id,
                    RiskState.triggered.is_(True),
                    RiskState.rule_id.in_(enabled_rule_ids),
                )
            )
            or 0
        ) > 0
    else:
        active_risk = False
    return build_trader_summary(
        t,
        positions=positions,
        transfer_rows=t_rows,
        latest_ev=latest_ev,
        has_active_risk=active_risk,
    )


def target_to_out(t: NotificationTarget) -> TargetOut:
    dest = t.destination
    if t.channel == "webpush" and "://" in dest:
        host_part = dest.split("://", 1)[1].split("/", 1)[0]
        tail = dest[-8:] if len(dest) > 12 else dest
        masked = f"https://{host_part}/…{tail}"
    else:
        masked = mask_secret(dest) or "••••"
    return TargetOut(
        id=t.id,
        channel="telegram" if t.channel == "telegram" else "webpush",
        label=t.label,
        destination_masked=masked,
        enabled=t.enabled,
        default_position=t.default_position,
        default_funds=t.default_funds,
        default_risk=t.default_risk,
        has_custom_token=bool(t.config_encrypted and t.channel == "telegram"),
        user_agent=t.user_agent,
        last_sent_at=ms_to_iso(t.last_sent_at_ms),
        last_error=t.last_error,
        created_at=ms_to_iso(t.created_at_ms) or "",
    )


def proxy_to_out(p: ProxyNode, bound_count: int = 0) -> ProxyNodeOut:
    return ProxyNodeOut(
        id=p.id,
        name=p.name,
        protocol=p.protocol,
        host=p.host,
        port=p.port,
        username=p.username,
        has_password=bool(p.password_encrypted),
        region=p.region,
        enabled=p.enabled,
        is_builtin=p.is_builtin,
        status=p.status,
        latency_ms=p.latency_ms,
        consecutive_failures=p.consecutive_failures,
        last_error=p.last_error,
        last_checked_at=ms_to_iso(p.last_checked_at_ms),
        bound_trader_count=bound_count,
    )


def rule_to_out(r: RiskRule) -> RiskRuleOut:
    return RiskRuleOut(
        id=r.id,
        trader_id=r.trader_id,
        metric=r.metric,
        name=r.name,
        description=r.description,
        unit=r.unit,
        comparator=r.comparator,
        trigger_value=r.trigger_value,
        recover_value=r.recover_value,
        enabled=r.enabled,
        version=r.version,
        updated_at=ms_to_iso(r.updated_at_ms) or "",
    )


def risk_history_to_out(rh: RiskHistory) -> RiskHistoryOut:
    return RiskHistoryOut(
        id=str(rh.id),
        trader_id=rh.trader_id,
        rule_id=rh.rule_id,
        rule_name=rh.rule_name,
        metric=rh.metric,
        scope_key=rh.scope_key,
        transition=rh.transition,
        observed_value=rh.observed_value,
        threshold_value=rh.threshold_value,
        unit=rh.unit,
        rule_version=rh.rule_version,
        feed_event_id=rh.feed_event_id,
        occurred_at=ms_to_iso(rh.occurred_at_ms) or "",
    )


def build_trader_matrix(session: Session, trader_id: str) -> list[TargetMatrixRowOut]:
    targets = list(session.scalars(select(NotificationTarget).order_by(NotificationTarget.channel, NotificationTarget.created_at_ms)).all())
    overrides = list(
        session.scalars(select(SubscriptionOverride).where(SubscriptionOverride.trader_id == trader_id)).all()
    )
    ov_map: dict[tuple[str, str], str] = {(o.target_id, o.topic): o.state for o in overrides}
    rows: list[TargetMatrixRowOut] = []
    for t in targets:
        sub = TargetSubscription(
            target_id=t.id,
            channel=t.channel,
            label=t.label,
            enabled=t.enabled,
            default_position=t.default_position,
            default_funds=t.default_funds,
            default_risk=t.default_risk,
            overrides={k.value: ov_map.get((t.id, k.value), "inherit") for k in Topic},
        )
        cells: list[MatrixCellOut] = []
        for topic in ("position", "funds", "risk"):
            eff, src = resolve_effective_topic(sub, topic)
            st = ov_map.get((t.id, topic), "inherit")
            cells.append(
                MatrixCellOut(
                    topic=topic,  # type: ignore[arg-type]
                    state=st if st in ("inherit", "on", "off") else "inherit",  # type: ignore[arg-type]
                    effective=eff,
                    source="override" if src == "override" else "global",
                )
            )
        rows.append(
            TargetMatrixRowOut(
                target_id=t.id,
                channel=t.channel,
                label=t.label,
                enabled=t.enabled,
                cells=cells,
            )
        )
    return rows
