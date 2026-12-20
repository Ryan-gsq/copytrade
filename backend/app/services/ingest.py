from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..db import immediate_transaction, now_ms
from ..domain.engine import (
    ExistingPositionState,
    PositionDelta,
    compute_mfe_capture_ratio,
    diff_positions,
    evaluate_hysteresis,
    evaluate_transfer_context,
    normalize_positions,
    select_recipients,
    update_mfe_mae,
)
from ..domain.formatter import format_event_numbers, risk_summary
from ..domain.position_risk import (
    Exposure,
    Liquidation,
    changed_notional,
    percentage,
    remaining_entry_pct,
    risk_fields,
)
from ..domain.replay import replay_live_deltas
from ..domain.types import (
    HUNDRED,
    ZERO,
    EventAction,
    PositionSnapshotItem,
    Topic,
    TransferFact,
    d_str,
    to_decimal,
)
from ..models import (
    ActivePosition,
    ClosedPosition,
    CopyistLifecycle,
    CopyistSnapshot,
    FeedEvent,
    Observation,
    OutboxTask,
    PendingMergeWindow,
    RiskHistory,
    RiskState,
    Trader,
    TransferRecord,
)
from ..storage.dialect import insert_or_ignore
from ..storage.progress import advance_sync_state, get_backfill_cursor, get_sync_state
from .policies import (
    get_effective_risk_rules,
    load_quiet_hours,
    load_target_subscriptions,
)
from .position_risk import alert_metrics, equity_at_changes, snapshot_equity, value_portfolio


def _record_observation(
    session: Session,
    *,
    trader_id: str,
    stream: str,
    source_id: str,
    source_at_ms: int,
    historical: bool,
    payload: dict[str, Any],
) -> bool:
    """Insert immutable observation; returns True if new, False if duplicate."""
    stmt = insert_or_ignore(
        session,
        Observation,
        values={
            "trader_id": trader_id,
            "stream": stream,
            "source_id": source_id,
            "source_at_ms": source_at_ms,
            "collected_at_ms": now_ms(),
            "historical": historical,
            "quality": "trusted",
            "payload_json": json.dumps(payload, ensure_ascii=False, default=str),
        },
        index_elements=["trader_id", "stream", "source_id"],
    )
    res = session.execute(stmt.returning(Observation.id)).first()
    return res is not None


def publish_event_in_tx(
    session: Session,
    *,
    trader: Trader,
    event_id: str,
    primary_topic: str,
    matched_topics: list[str],
    action: str,
    title: str,
    summary: str,
    occurred_at_ms: int,
    symbol: str | None = None,
    position_side: str | None = None,
    merge_count: int = 1,
    merge_window_seconds: int | None = None,
    has_risk: bool = False,
    risk_reason: str | None = None,
    rule_version: int | None = None,
    payload: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
) -> FeedEvent:
    """Insert a FeedEvent and deduplicated OutboxTasks inside the caller's transaction."""
    existing = session.scalar(select(FeedEvent).where(FeedEvent.id == event_id))
    if existing is not None:
        return existing

    ts = now_ms()
    if has_risk:
        session.flush()
        payload = {**(payload or {}), **alert_metrics(session, trader, symbol, position_side)}
    if payload and (extra := risk_summary(action, payload)):
        summary = f"{summary} · {extra}"
    ev = FeedEvent(
        id=event_id,
        trader_id=trader.id,
        trader_name=trader.nickname,
        primary_topic=primary_topic,
        matched_topics_json=json.dumps(list(dict.fromkeys(matched_topics))),
        action=action,
        symbol=symbol,
        position_side=position_side,
        title=f"【推算】{title}" if payload and payload.get("is_estimated") else title,
        summary=format_event_numbers(summary),
        merge_count=merge_count,
        merge_window_seconds=merge_window_seconds,
        has_risk=has_risk,
        risk_reason=risk_reason,
        rule_version=rule_version,
        payload_json=json.dumps(payload or {}, ensure_ascii=False, default=str),
        evidence_json=json.dumps(evidence or {}, ensure_ascii=False, default=str),
        occurred_at_ms=occurred_at_ms,
        created_at_ms=ts,
    )
    session.add(ev)
    session.flush()

    if (trader.last_event_at_ms or 0) < occurred_at_ms:
        trader.last_event_at_ms = occurred_at_ms

    targets = load_target_subscriptions(session, trader.id)
    quiet = load_quiet_hours(session)
    recipients = select_recipients(
        matched_topics=matched_topics,
        targets=targets,
        trader_muted=trader.muted,
        quiet=quiet,
        at_ms=ts,
    )
    for rec in recipients:
        stmt = insert_or_ignore(
            session,
            OutboxTask,
            values={
                "event_id": ev.id,
                "target_id": rec.target_id,
                "channel": rec.channel,
                "target_label": rec.label,
                "config_version": trader.config_version,
                "status": "pending",
                "attempts": 0,
                "max_attempts": 5,
                "next_attempt_at_ms": ts,
                "created_at_ms": ts,
            },
            index_elements=["event_id", "target_id"],
        )
        session.execute(stmt)
    return ev


def _flush_merge_row(
    session: Session, trader: Trader, win: PendingMergeWindow, *, delete_row: bool = True
) -> FeedEvent:
    side_cn = "多" if win.position_side == "LONG" else "空"
    action_cn = "加仓" if win.action == EventAction.ADD.value else "减仓"
    try:
        meta = json.loads(win.payload_json)
    except ValueError:
        meta = {}
    tag = meta.get("behavior_tag") or action_cn
    for name in ("change_notional", "change_notional_pct"):
        if meta.get(name) is not None:
            meta[name] = d_str(to_decimal(meta[name]), 2)
    window_sec = max(1, (win.flush_at_ms - win.started_at_ms) // 1000)
    summary = f"{win.qty_before} -> {win.qty_after} · 均价 {win.avg_price} · {tag}"
    payload = {
        **meta,
        "symbol": win.symbol,
        "position_side": win.position_side,
        "qty_before": win.qty_before,
        "qty_after": win.qty_after,
        "avg_price": win.avg_price,
        "behavior_tag": tag,
        "merge_count": win.merge_count,
        "merge_window_seconds": window_sec if win.merge_count > 1 else None,
        "is_estimated": bool(meta.get("is_estimated", False)),
    }
    ev = publish_event_in_tx(
        session,
        trader=trader,
        event_id=f"evt:pos:{trader.portfolio_id}:{win.symbol}:{win.position_side}:{win.action}:{win.started_at_ms}",
        primary_topic=Topic.POSITION.value,
        matched_topics=[Topic.POSITION.value],
        action=win.action,
        symbol=win.symbol,
        position_side=win.position_side,
        title=f"{win.symbol} {side_cn} · {action_cn}",
        summary=summary,
        occurred_at_ms=win.last_event_at_ms,
        merge_count=win.merge_count,
        merge_window_seconds=window_sec if win.merge_count > 1 else None,
        payload=payload,
        evidence={"window_started_at_ms": win.started_at_ms, "merged_fills": win.merge_count},
    )
    if delete_row:
        session.delete(win)
    return ev


def flush_due_merge_windows(session: Session, *, current_ms: int | None = None) -> int:
    ts = current_ms if current_ms is not None else now_ms()
    flushed = 0
    with immediate_transaction(session):
        due = list(
            session.scalars(
                select(PendingMergeWindow)
                .where(PendingMergeWindow.flush_at_ms <= ts)
                .order_by(PendingMergeWindow.started_at_ms.asc())
            ).all()
        )
        for win in due:
            trader = session.get(Trader, win.trader_id)
            if trader is None:
                session.delete(win)
                continue
            _flush_merge_row(session, trader, win)
            flushed += 1
    return flushed


def _emit_or_merge_delta(
    session: Session,
    trader: Trader,
    delta: PositionDelta,
    *,
    at_ms: int,
    merge_window_seconds: int,
    metrics: dict[str, Any],
) -> None:
    existing_win = session.scalar(
        select(PendingMergeWindow).where(
            PendingMergeWindow.trader_id == trader.id,
            PendingMergeWindow.symbol == delta.symbol,
            PendingMergeWindow.position_side == delta.side,
        )
    )
    # Also check opposite side if REVERSE
    if delta.action == EventAction.REVERSE and delta.prev_side:
        opp_win = session.scalar(
            select(PendingMergeWindow).where(
                PendingMergeWindow.trader_id == trader.id,
                PendingMergeWindow.symbol == delta.symbol,
                PendingMergeWindow.position_side == delta.prev_side,
            )
        )
        if opp_win is not None:
            _flush_merge_row(session, trader, opp_win)

    if delta.action in (EventAction.ADD, EventAction.REDUCE):
        meta = {**metrics, "behavior_tag": delta.behavior_tag, "is_estimated": delta.is_estimated}
        if existing_win is not None and existing_win.action == delta.action.value and at_ms <= existing_win.flush_at_ms:
            previous = json.loads(existing_win.payload_json)
            for name in ("change_notional", "change_notional_pct"):
                meta[name] = (
                    d_str(to_decimal(previous[name]) + to_decimal(metrics[name]))
                    if previous.get(name) is not None and metrics.get(name) is not None else None
                )
            existing_win.qty_after = d_str(delta.qty_after) or "0"
            existing_win.avg_price = d_str(delta.entry_price_after or delta.price) or "0"
            existing_win.last_event_at_ms = at_ms
            existing_win.merge_count += 1
            existing_win.payload_json = json.dumps(meta, ensure_ascii=False)
            return
        if existing_win is not None:
            # Flush old window and reuse the SAME row in place to avoid SQLAlchemy INSERT-before-DELETE
            # unique-key collisions when switching ADD <-> REDUCE inside one flush window.
            _flush_merge_row(session, trader, existing_win, delete_row=False)
            existing_win.action = delta.action.value
            existing_win.started_at_ms = at_ms
            existing_win.flush_at_ms = at_ms + merge_window_seconds * 1000
            existing_win.last_event_at_ms = at_ms
            existing_win.merge_count = 1
            existing_win.qty_before = d_str(delta.qty_before) or "0"
            existing_win.qty_after = d_str(delta.qty_after) or "0"
            existing_win.avg_price = d_str(delta.entry_price_after or delta.price) or "0"
            existing_win.payload_json = json.dumps(meta, ensure_ascii=False)
            return
        session.add(
            PendingMergeWindow(
                trader_id=trader.id,
                symbol=delta.symbol,
                position_side=delta.side,
                action=delta.action.value,
                started_at_ms=at_ms,
                flush_at_ms=at_ms + merge_window_seconds * 1000,
                last_event_at_ms=at_ms,
                merge_count=1,
                qty_before=d_str(delta.qty_before) or "0",
                qty_after=d_str(delta.qty_after) or "0",
                avg_price=d_str(delta.entry_price_after or delta.price) or "0",
                payload_json=json.dumps(meta, ensure_ascii=False),
            )
        )
        return

    # OPEN, CLOSE, REVERSE -> flush any pending merge window first, then emit immediately
    if existing_win is not None:
        _flush_merge_row(session, trader, existing_win)

    side_cn = "多" if delta.side == "LONG" else "空"
    if delta.action == EventAction.OPEN:
        title = f"{delta.symbol} {side_cn} · 开仓"
        summary = f"0 -> {d_str(delta.qty_after)} · 均价 {d_str(delta.entry_price_after or delta.price)}"
    elif delta.action == EventAction.CLOSE:
        title = f"{delta.symbol} {side_cn} · 平仓"
        pnl_txt = d_str(delta.unrealized_pnl, 2) or "0"
        summary = f"{d_str(delta.qty_before)} -> 0 · 参考价 {d_str(delta.price)} · 参考盈亏 {pnl_txt} USDT"
    else:
        prev_cn = "多" if delta.prev_side == "LONG" else "空"
        title = f"{delta.symbol} {prev_cn}转{side_cn} · 反手"
        summary = f"{d_str(delta.qty_before)} {prev_cn} -> {d_str(delta.qty_after)} {side_cn} · 均价 {d_str(delta.price)}"

    publish_event_in_tx(
        session,
        trader=trader,
        event_id=f"evt:pos:{trader.portfolio_id}:{delta.symbol}:{delta.side}:{delta.action.value}:{at_ms}:{uuid.uuid4().hex[:6]}",
        primary_topic=Topic.POSITION.value,
        matched_topics=[Topic.POSITION.value],
        action=delta.action.value,
        symbol=delta.symbol,
        position_side=delta.side,
        title=title,
        summary=summary,
        occurred_at_ms=at_ms,
        payload={
            **metrics,
            "symbol": delta.symbol,
            "position_side": delta.side,
            "prev_side": delta.prev_side,
            "qty_before": d_str(delta.qty_before) or "0",
            "qty_after": d_str(delta.qty_after) or "0",
            "avg_price": d_str(delta.entry_price_after or delta.price) or "0",
            "leverage": d_str(delta.leverage) or "1",
            "behavior_tag": delta.behavior_tag,
            "unrealized_pnl": d_str(delta.unrealized_pnl, 2) or "0",
            "is_estimated": delta.is_estimated,
        },
        evidence={"source": "estimated_position_history" if delta.is_estimated else "positions_snapshot"},
    )


def ingest_position_snapshot(
    session: Session,
    *,
    trader_id: str,
    items: list[PositionSnapshotItem],
    one_way_symbols: set[str] | None,
    at_ms: int,
    historical: bool = False,
    merge_window_seconds: int = 15,
    emit_events: bool = True,
    evaluate_risk: bool | None = None,
    untrusted_symbols: set[str] | None = None,
    replay_orders: list[dict[str, Any]] | None = None,
) -> list[PositionDelta]:
    """Reconcile positions, publish eligible changes and checkpoint the poll atomically."""
    normalized = normalize_positions(items)
    untrusted = {s.upper() for s in (untrusted_symbols or set())}
    all_estimated = bool(normalized) and all(p.is_estimated for p in normalized.values())
    do_risk = (not all_estimated) if evaluate_risk is None else evaluate_risk
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return []

        existing_rows = list(session.scalars(select(ActivePosition).where(ActivePosition.trader_id == trader_id)).all())
        prev_map: dict[tuple[str, str], ExistingPositionState] = {}
        row_map: dict[tuple[str, str], ActivePosition] = {}
        for row in existing_rows:
            k = (row.symbol, row.position_side)
            row_map[k] = row
            prev_map[k] = ExistingPositionState(
                symbol=row.symbol,
                side=row.position_side,
                lifecycle_id=row.lifecycle_id,
                quantity=to_decimal(row.quantity),
                entry_price=to_decimal(row.entry_price),
                mark_price=to_decimal(row.mark_price),
                leverage=to_decimal(row.leverage, Decimal("1")),
                unrealized_pnl=to_decimal(row.unrealized_pnl),
                unrealized_pnl_pct=to_decimal(row.unrealized_pnl_pct),
                mfe_pct=to_decimal(row.mfe_pct),
                mfe_pnl=to_decimal(row.mfe_pnl),
                mfe_at_ms=row.mfe_at_ms,
                mae_pct=to_decimal(row.mae_pct),
                mae_pnl=to_decimal(row.mae_pnl),
                mae_at_ms=row.mae_at_ms,
                is_estimated=row.is_estimated,
                opened_at_ms=row.opened_at_ms,
            )

        # Commit the replay cursor with the positions and outbox, so a retry cannot re-emit a fill.
        cursor = get_backfill_cursor(session, trader_id, "positions", "live") or {}
        hidden = replay_orders is not None
        switching = cursor.get("hidden", hidden) != hidden or any(
            p.is_estimated != hidden for p in prev_map.values()
        )
        historical = historical or switching
        progress: dict[str, Any] = {"hidden": hidden}
        if replay_orders is not None:
            last_id = cursor.get("order_id", 0)
            # Existing installations have a poll timestamp but no order cursor until the first upgrade.
            since = trader.sync_started_at_ms
            if "order_id" not in cursor:
                since = max(since, trader.last_position_poll_ms)
            progress["order_id"] = max((o["id"] for o in replay_orders), default=last_id)
            fills = [o for o in replay_orders if o["id"] > last_id and o["order_update_time_ms"] >= since]
            changes = [] if historical else replay_live_deltas(prev_map, normalized, fills, untrusted)
        else:
            changes = [
                (at_ms, d) for d in diff_positions(prev_map, normalized, one_way_symbols=one_way_symbols)
                if d.symbol not in untrusted
            ]
        deltas = [delta for _, delta in changes]
        do_risk = do_risk and not untrusted
        priced = do_risk and all(p.mark_price > ZERO for p in items if p.quantity != ZERO)
        progress["priced"] = priced
        if not historical and priced and cursor.get("priced", True):
            marks = {p.symbol: p.mark_price for p in normalized.values()}
            equity, references = equity_at_changes(trader, existing_rows, marks, deltas)
        else:
            equity = to_decimal(trader.margin_balance)
            references = [equity] * len(deltas)
        trader.estimated_balance = d_str(equity, 2) or "0"
        entry_pcts = {
            key: to_decimal(row.entry_notional_pct) if row.entry_notional_pct is not None else None
            for key, row in row_map.items()
        }
        change_metrics: list[dict[str, Any]] = []
        for delta, reference in zip(deltas, references, strict=True):
            key = (delta.symbol, delta.side)
            if historical:
                entry_pcts[key] = None
                continue
            amount = changed_notional(delta)
            pct = percentage(amount, reference) if amount is not None else None
            entry_pcts[key] = remaining_entry_pct(delta, entry_pcts.get(key), pct)
            merged = delta.action in (EventAction.ADD, EventAction.REDUCE)
            metrics: dict[str, Any] = {
                "account_equity": d_str(reference, 2),
                "change_notional": d_str(amount, None if merged else 2),
                "change_notional_pct": d_str(pct, None if merged else 2),
                "reference_price": not hidden and delta.action in (EventAction.CLOSE, EventAction.REDUCE),
            }
            if delta.action == EventAction.CLOSE:
                metrics["account_pnl_pct"] = d_str(percentage(delta.unrealized_pnl, reference), 2)
            else:
                # Intermediate fills may disappear before this poll ends.
                position = Exposure(delta.qty_after, delta.entry_price_after or ZERO, delta.price)
                metrics.update(risk_fields(
                    position, entry_pcts[key], reference, delta.unrealized_pnl, Liquidation("轮询内过渡仓位"),
                ))
            change_metrics.append(metrics)
        advance_sync_state(session, trader_id, "positions", "live", at_ms=at_ms, cursor=progress)
        trader.last_position_poll_ms = at_ms

        # Archive closed/reversed lifecycles and delete removed active positions
        for key, prev_row in row_map.items():
            if key not in normalized:
                if prev_row.symbol.upper() in untrusted:
                    # Keep last trusted row when reconstruction for this symbol is untrusted
                    continue
                if not historical and not prev_row.is_estimated:
                    realized = to_decimal(prev_row.unrealized_pnl)
                    mfe_pnl = to_decimal(prev_row.mfe_pnl)
                    cap = compute_mfe_capture_ratio(realized, mfe_pnl)
                    stmt = insert_or_ignore(
                        session,
                        ClosedPosition,
                        values={
                            "trader_id": trader_id,
                            "lifecycle_id": prev_row.lifecycle_id,
                            "symbol": prev_row.symbol,
                            "position_side": prev_row.position_side,
                            "leverage": prev_row.leverage,
                            "isolated": prev_row.isolated,
                            "avg_cost": prev_row.entry_price,
                            "avg_close_price": prev_row.mark_price,
                            "max_open_interest": prev_row.quantity,
                            "closed_volume": prev_row.quantity,
                            "realized_pnl": d_str(realized, 2) or "0",
                            "roi_pct": prev_row.unrealized_pnl_pct,
                            "opened_at_ms": prev_row.opened_at_ms,
                            "closed_at_ms": at_ms,
                            "mfe_pct": prev_row.mfe_pct,
                            "mfe_pnl": prev_row.mfe_pnl,
                            "mae_pct": prev_row.mae_pct,
                            "mae_pnl": prev_row.mae_pnl,
                            "mfe_capture_ratio": d_str(cap, 4),
                            "source": "snapshot_lifecycle",
                            "behavior_tags_json": prev_row.behavior_tags_json,
                        },
                        index_elements=["trader_id", "lifecycle_id"],
                    )
                    session.execute(stmt)
                session.delete(prev_row)
                # Auto-reset underwater_hold_hours risk state when a position closes
                if do_risk:
                    _evaluate_metric_in_tx(
                        session,
                        trader=trader,
                        metric="underwater_hold_hours",
                        scope_key=f"pos:{prev_row.symbol}:{prev_row.position_side}",
                        value=ZERO,
                        at_ms=at_ms,
                        historical=historical,
                        evidence={"symbol": prev_row.symbol, "side": prev_row.position_side, "reason": "closed"},
                    )

        # Upsert current positions with monotonic MFE/MAE
        delta_tags = {(d.symbol, d.side): d.behavior_tag for d in deltas if d.behavior_tag}
        opened_keys = {(d.symbol, d.side) for d in deltas if d.action in (EventAction.OPEN, EventAction.REVERSE)}
        for key, pos in normalized.items():
            existing_row = row_map.get(key)
            if existing_row is not None:
                # Detect same-side close + reopen between polls via verified newer opened_at_ms
                reopened = key in opened_keys or (
                    pos.opened_at_ms is not None and pos.opened_at_ms > existing_row.opened_at_ms + 60_000
                )
                if reopened:
                    if key not in opened_keys:
                        entry_pcts[key] = None
                    existing_row.lifecycle_id = f"lc:{trader.portfolio_id}:{pos.symbol}:{pos.side.value}:{at_ms}:{uuid.uuid4().hex[:6]}"
                    existing_row.opened_at_ms = pos.opened_at_ms or at_ms
                    mfe_pct = max(ZERO, pos.unrealized_pnl_pct)
                    mfe_pnl = max(ZERO, pos.unrealized_pnl)
                    mfe_at = at_ms
                    mae_pct = min(ZERO, pos.unrealized_pnl_pct)
                    mae_pnl = min(ZERO, pos.unrealized_pnl)
                    mae_at = at_ms
                    tags = ["估算仓位"] if pos.is_estimated else []
                    if do_risk:
                        _evaluate_metric_in_tx(
                            session,
                            trader=trader,
                            metric="underwater_hold_hours",
                            scope_key=f"pos:{pos.symbol}:{pos.side.value}",
                            value=ZERO,
                            at_ms=at_ms,
                            historical=historical,
                            evidence={"symbol": pos.symbol, "side": pos.side.value, "reason": "reopened"},
                        )
                else:
                    mfe_pct, mfe_pnl, mfe_at, mae_pct, mae_pnl, mae_at = update_mfe_mae(
                        prev_mfe_pct=to_decimal(existing_row.mfe_pct),
                        prev_mfe_pnl=to_decimal(existing_row.mfe_pnl),
                        prev_mfe_at_ms=existing_row.mfe_at_ms,
                        prev_mae_pct=to_decimal(existing_row.mae_pct),
                        prev_mae_pnl=to_decimal(existing_row.mae_pnl),
                        prev_mae_at_ms=existing_row.mae_at_ms,
                        cur_pnl=pos.unrealized_pnl,
                        cur_pnl_pct=pos.unrealized_pnl_pct,
                        at_ms=at_ms,
                    )
                    try:
                        tags = list(json.loads(existing_row.behavior_tags_json))
                    except ValueError:
                        tags = []
                    new_tag = delta_tags.get(key)
                    if new_tag and new_tag not in tags:
                        tags = (tags + [new_tag])[-3:]
                    if pos.is_estimated and "估算仓位" not in tags:
                        tags.append("估算仓位")
                existing_row.quantity = d_str(pos.quantity) or "0"
                existing_row.entry_price = d_str(pos.entry_price) or "0"
                existing_row.entry_notional_pct = d_str(entry_pcts.get(key))
                existing_row.mark_price = d_str(pos.mark_price) or "0"
                existing_row.leverage = d_str(pos.leverage) or "1"
                existing_row.isolated = pos.isolated
                existing_row.unrealized_pnl = d_str(pos.unrealized_pnl, 4) or "0"
                existing_row.unrealized_pnl_pct = d_str(pos.unrealized_pnl_pct, 2) or "0"
                existing_row.notional_value = d_str(pos.notional_value, 2) or "0"
                existing_row.is_estimated = pos.is_estimated
                existing_row.behavior_tags_json = json.dumps(tags, ensure_ascii=False)
                if pos.opened_at_ms is not None and pos.opened_at_ms < existing_row.opened_at_ms:
                    existing_row.opened_at_ms = pos.opened_at_ms
                existing_row.updated_at_ms = at_ms
                existing_row.mfe_pct = d_str(mfe_pct, 6) or "0"
                existing_row.mfe_pnl = d_str(mfe_pnl, 4) or "0"
                existing_row.mfe_at_ms = mfe_at
                existing_row.mae_pct = d_str(mae_pct, 6) or "0"
                existing_row.mae_pnl = d_str(mae_pnl, 4) or "0"
                existing_row.mae_at_ms = mae_at
            else:
                init_tags: list[str] = ["估算仓位"] if pos.is_estimated else []
                mfe_p = max(ZERO, pos.unrealized_pnl_pct)
                mfe_v = max(ZERO, pos.unrealized_pnl)
                mae_p = min(ZERO, pos.unrealized_pnl_pct)
                mae_v = min(ZERO, pos.unrealized_pnl)
                session.add(
                    ActivePosition(
                        trader_id=trader_id,
                        symbol=pos.symbol,
                        position_side=pos.side.value,
                        lifecycle_id=f"lc:{trader.portfolio_id}:{pos.symbol}:{pos.side.value}:{at_ms}:{uuid.uuid4().hex[:6]}",
                        quantity=d_str(pos.quantity) or "0",
                        entry_price=d_str(pos.entry_price) or "0",
                        entry_notional_pct=d_str(entry_pcts.get(key)),
                        mark_price=d_str(pos.mark_price) or "0",
                        leverage=d_str(pos.leverage) or "1",
                        isolated=pos.isolated,
                        unrealized_pnl=d_str(pos.unrealized_pnl, 4) or "0",
                        unrealized_pnl_pct=d_str(pos.unrealized_pnl_pct, 2) or "0",
                        notional_value=d_str(pos.notional_value, 2) or "0",
                        is_estimated=pos.is_estimated,
                        behavior_tags_json=json.dumps(init_tags, ensure_ascii=False),
                        opened_at_ms=pos.opened_at_ms or at_ms,
                        updated_at_ms=at_ms,
                        mfe_pct=d_str(mfe_p, 6) or "0",
                        mfe_pnl=d_str(mfe_v, 4) or "0",
                        mfe_at_ms=at_ms,
                        mae_pct=d_str(mae_p, 6) or "0",
                        mae_pnl=d_str(mae_v, 4) or "0",
                        mae_at_ms=at_ms,
                    )
                )

        trader.last_trusted_at_ms = at_ms
        trader.last_error = None
        if not trader.paused and trader.initial_sync_done:
            trader.sync_status = "healthy"

        if changes and not historical and emit_events:
            session.flush()
            _, valued = value_portfolio(session, trader)
            by_key = {(p.row.symbol, p.row.position_side): p for p in valued}
            for (event_ms, delta), metrics in zip(changes, change_metrics, strict=True):
                current = by_key.get((delta.symbol, delta.side))
                if current and current.exposure.quantity == delta.qty_after and current.exposure.entry == delta.entry_price_after:
                    metrics.update(current.fields)
                _emit_or_merge_delta(
                    session, trader, delta, at_ms=event_ms, merge_window_seconds=merge_window_seconds, metrics=metrics,
                )
                # Another fill in this poll can immediately switch or close a pending window.
                session.flush()

        # Hidden portfolios need a reconciled replay and fresh marks for risk evaluation.
        if do_risk:
            total_notional = sum((p.notional_value for p in normalized.values()), ZERO)
            total_upnl = sum((p.unrealized_pnl for p in normalized.values()), ZERO)
            open_loss_pct = max((-total_upnl / equity * HUNDRED) if equity > ZERO else ZERO, ZERO)
            _evaluate_metric_in_tx(
                session,
                trader=trader,
                metric="open_position_loss_pct",
                estimated=hidden,
                scope_key="portfolio",
                value=open_loss_pct,
                at_ms=at_ms,
                historical=historical,
                context={
                    "floating_pnl": d_str(total_upnl, 2) or "0",
                    "account_equity": d_str(equity, 2) or "0",
                },
                evidence={
                    "floating_pnl": d_str(total_upnl, 2),
                    "account_equity": d_str(equity, 2),
                    "position_count": len(normalized),
                },
            )
            if equity > ZERO:
                lev = total_notional / equity
                _evaluate_metric_in_tx(
                    session,
                    trader=trader,
                    metric="nominal_leverage",
                    estimated=hidden,
                    scope_key="portfolio",
                    value=lev,
                    at_ms=at_ms,
                    historical=historical,
                    evidence={"notional": d_str(total_notional, 2), "margin_balance": d_str(equity, 2)},
                )
            if total_notional > ZERO:
                # Aggregate LONG + SHORT notional per symbol
                sym_notional: dict[str, Decimal] = {}
                for p in normalized.values():
                    sym_notional[p.symbol] = sym_notional.get(p.symbol, ZERO) + p.notional_value
                max_conc = max((v / total_notional * Decimal(100) for v in sym_notional.values()), default=ZERO)
            else:
                max_conc = ZERO
            _evaluate_metric_in_tx(
                session,
                trader=trader,
                metric="concentration_pct",
                estimated=hidden,
                scope_key="portfolio",
                value=max_conc,
                at_ms=at_ms,
                historical=historical,
            )
            # Evaluate per-position underwater_hold_hours (resets to 0 immediately when profitable)
            for key, pos in normalized.items():
                sym, side = key
                active_row = row_map.get(key)
                opened_ms = active_row.opened_at_ms if active_row is not None else (pos.opened_at_ms or at_ms)
                if pos.unrealized_pnl < ZERO:
                    hold_hours = Decimal(max(0, at_ms - opened_ms)) / Decimal(3_600_000)
                else:
                    hold_hours = ZERO
                _evaluate_metric_in_tx(
                    session,
                    trader=trader,
                    metric="underwater_hold_hours",
                    estimated=hidden,
                    scope_key=f"pos:{sym}:{side}",
                    value=hold_hours,
                    at_ms=at_ms,
                    historical=historical,
                    evidence={
                        "symbol": sym,
                        "side": side,
                        "unrealized_pnl": d_str(pos.unrealized_pnl, 2),
                        "opened_at_ms": opened_ms,
                    },
                )
    return deltas


def ingest_transfers(
    session: Session,
    *,
    trader_id: str,
    facts: list[TransferFact],
    historical: bool = False,
    equity_before_override: Decimal | None = None,
    floating_pnl_override: Decimal | None = None,
    in_position_override: bool | None = None,
) -> int:
    """Persist ALL transfers into transfer_records; emit funds (and optional risk) events when realtime."""
    inserted_count = 0
    ordered = sorted(facts, key=lambda f: f.occurred_at_ms)
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return 0
        rules = get_effective_risk_rules(session, trader_id)
        uw_rule = rules.get("underwater_deposit_pct")
        pos_state = get_sync_state(session, trader_id, "positions", "live")
        cursor = get_backfill_cursor(session, trader_id, "positions", "live") or {}
        fresh_replay = (
            pos_state is not None
            and not pos_state.failure_count
            and cursor.get("hidden")
            and cursor.get("priced")
            and now_ms() - (pos_state.last_success_ms or 0) <= 60_000
        )

        active_positions = list(session.scalars(select(ActivePosition).where(ActivePosition.trader_id == trader_id)).all())
        cur_in_pos = len(active_positions) > 0 if in_position_override is None else in_position_override
        cur_fpnl = (
            sum((to_decimal(p.unrealized_pnl) for p in active_positions), ZERO)
            if floating_pnl_override is None
            else floating_pnl_override
        )
        cur_margin = snapshot_equity(trader) if equity_before_override is None else equity_before_override

        for fact in ordered:
            is_new = _record_observation(
                session,
                trader_id=trader_id,
                stream="transfer",
                source_id=fact.source_id,
                source_at_ms=fact.occurred_at_ms,
                historical=historical,
                payload={
                    "direction": fact.direction,
                    "trans_type": fact.trans_type,
                    "coin": fact.coin,
                    "amount": d_str(fact.amount),
                },
            )
            if not is_new:
                continue
            inserted_count += 1
            is_hist = historical or (fact.occurred_at_ms < trader.sync_started_at_ms)
            # Determine if historical transfer fell inside an active closed position window
            in_pos = cur_in_pos
            fpnl: Decimal | None = cur_fpnl
            eq_before: Decimal | None = cur_margin if cur_margin > ZERO else None
            mins_since_close: int | None = None
            estimated_pnl = False

            if is_hist:
                overlapping_closed = session.scalar(
                    select(ClosedPosition.id)
                    .where(
                        ClosedPosition.trader_id == trader_id,
                        ClosedPosition.source != "snapshot_lifecycle",
                        ClosedPosition.opened_at_ms <= fact.occurred_at_ms,
                        ClosedPosition.closed_at_ms > fact.occurred_at_ms,
                    )
                    .limit(1)
                )
                overlapping_active = session.scalar(
                    select(ActivePosition.id)
                    .where(
                        ActivePosition.trader_id == trader_id,
                        ActivePosition.opened_at_ms <= fact.occurred_at_ms,
                    )
                    .limit(1)
                )
                in_pos = (overlapping_closed is not None) or (overlapping_active is not None)
                fpnl = None
                eq_before = None
                prev_close = session.scalar(
                    select(ClosedPosition.closed_at_ms)
                    .where(
                        ClosedPosition.trader_id == trader_id,
                        ClosedPosition.source != "snapshot_lifecycle",
                        ClosedPosition.closed_at_ms <= fact.occurred_at_ms,
                    )
                    .order_by(ClosedPosition.closed_at_ms.desc())
                    .limit(1)
                )
                if prev_close is not None:
                    mins_since_close = (fact.occurred_at_ms - prev_close) // 60_000
            else:
                if in_position_override is None:
                    # Event-time overlap check so a transfer before a position opened isn't misattributed to it
                    ov_closed = session.scalar(
                        select(ClosedPosition.id)
                        .where(
                            ClosedPosition.trader_id == trader_id,
                            ClosedPosition.source != "snapshot_lifecycle",
                            ClosedPosition.opened_at_ms <= fact.occurred_at_ms,
                            ClosedPosition.closed_at_ms > fact.occurred_at_ms,
                        )
                        .limit(1)
                    )
                    ov_active = [
                        p for p in active_positions if p.opened_at_ms <= fact.occurred_at_ms
                    ]
                    in_pos = (ov_closed is not None) or bool(ov_active)
                    if floating_pnl_override is None:
                        if ov_closed is not None:
                            fpnl = None  # Let backfill_transfer_context compute historical price at event time
                        elif ov_active:
                            fpnl = sum((to_decimal(p.unrealized_pnl) for p in ov_active), ZERO)
                            estimated_pnl = any(p.is_estimated for p in ov_active)
                            if (estimated_pnl or not trader.position_show) and not fresh_replay:
                                fpnl = None
                                estimated_pnl = False
                        else:
                            fpnl = ZERO
                prev_close = session.scalar(
                    select(ClosedPosition.closed_at_ms)
                    .where(
                        ClosedPosition.trader_id == trader_id,
                        ClosedPosition.source != "snapshot_lifecycle",
                        ClosedPosition.closed_at_ms <= fact.occurred_at_ms,
                    )
                    .order_by(ClosedPosition.closed_at_ms.desc())
                    .limit(1)
                )
                if prev_close is not None:
                    mins_since_close = (fact.occurred_at_ms - prev_close) // 60_000

            ev_eval = evaluate_transfer_context(
                direction=fact.direction,
                trans_type=fact.trans_type,
                amount=fact.amount,
                equity_before=eq_before,
                floating_pnl=fpnl,
                in_position=in_pos,
                minutes_since_last_close=mins_since_close,
                underwater_deposit_rule=uw_rule,
            )

            feed_event_id: str | None = None
            if not is_hist:
                # Only newly confirmed cash flows after the balance snapshot move projected equity.
                if (
                    equity_before_override is None and trader.last_detail_poll_ms > 0
                    and fact.occurred_at_ms > trader.last_detail_poll_ms and fact.coin == "USDT"
                ):
                    cur_margin += fact.amount if fact.direction == "DEPOSIT" else -fact.amount
                    trader.estimated_balance = d_str(cur_margin, 2) or "0"
                feed_event_id = f"evt:tr:{trader.portfolio_id}:{fact.source_id}"
                verb = "转入" if fact.direction == "DEPOSIT" else "转出"
                ratio_txt = f"占划转前权益 {d_str(ev_eval.equity_ratio_pct, 1)}%" if ev_eval.equity_ratio_pct is not None else "已确认流水"
                pnl_label = "推算持仓浮盈亏" if estimated_pnl else "当时持仓浮盈亏"
                fpnl_txt = f" · {pnl_label} {d_str(fpnl, 2)} USDT" if fpnl is not None else ""
                has_risk = Topic.RISK.value in ev_eval.matched_topics
                reason = ev_eval.risk_reason
                if reason and estimated_pnl:
                    reason = f"【推算】{reason}"
                publish_event_in_tx(
                    session,
                    trader=trader,
                    event_id=feed_event_id,
                    primary_topic=Topic.FUNDS.value,
                    matched_topics=ev_eval.matched_topics,
                    action=fact.direction,
                    title=f"{verb} {d_str(fact.amount, 2)} {fact.coin}",
                    summary=f"{ratio_txt}{fpnl_txt}",
                    occurred_at_ms=fact.occurred_at_ms,
                    has_risk=has_risk,
                    risk_reason=reason,
                    rule_version=ev_eval.rule_version,
                    payload={
                        "direction": fact.direction,
                        "trans_type": fact.trans_type,
                        "amount": d_str(fact.amount, 4),
                        "coin": fact.coin,
                        "equity_before": d_str(eq_before, 2),
                        "equity_ratio_pct": d_str(ev_eval.equity_ratio_pct, 1),
                        "floating_pnl": d_str(fpnl, 2),
                        "floating_pnl_estimated": estimated_pnl,
                        "in_position": in_pos,
                        "context_tags": ev_eval.context_tags,
                    },
                    evidence={
                        "source_id": fact.source_id,
                        "from": fact.from_account,
                        "to": fact.to_account,
                        "rule_version": ev_eval.rule_version,
                    },
                )
                if has_risk and uw_rule is not None:
                    session.add(
                        RiskHistory(
                            trader_id=trader_id,
                            rule_id=uw_rule.rule_id,
                            rule_name=uw_rule.name,
                            metric=uw_rule.metric,
                            scope_key=f"transfer:{fact.source_id}",
                            transition="TRIGGERED",
                            observed_value=d_str(ev_eval.equity_ratio_pct, 1) or "0",
                            threshold_value=d_str(uw_rule.trigger_value, 1) or "0",
                            unit="%",
                            rule_version=uw_rule.version,
                            feed_event_id=feed_event_id,
                            occurred_at_ms=fact.occurred_at_ms,
                        )
                    )

            tags = list(ev_eval.context_tags)
            if ev_eval.rule_version is not None:
                tags.append(f"规则 v{ev_eval.rule_version}")

            session.execute(
                insert_or_ignore(
                    session,
                    TransferRecord,
                    values={
                        "trader_id": trader_id,
                        "source_id": fact.source_id,
                        "occurred_at_ms": fact.occurred_at_ms,
                        "direction": fact.direction,
                        "trans_type": fact.trans_type,
                        "coin": fact.coin,
                        "amount": d_str(fact.amount, 8) or "0",
                        "from_account": fact.from_account,
                        "to_account": fact.to_account,
                        "equity_before": d_str(eq_before, 2),
                        "equity_ratio_pct": d_str(ev_eval.equity_ratio_pct, 2),
                        "floating_pnl_at_time": d_str(fpnl, 2),
                        "in_position_flag": in_pos,
                        "context_tags_json": json.dumps(tags, ensure_ascii=False),
                        "rule_version": ev_eval.rule_version,
                        "feed_event_id": feed_event_id,
                    },
                    index_elements=["trader_id", "source_id"],
                )
            )
    return inserted_count


def _evaluate_metric_in_tx(
    session: Session,
    *,
    trader: Trader,
    metric: str,
    scope_key: str,
    value: Decimal,
    at_ms: int,
    historical: bool = False,
    estimated: bool = False,
    context: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
) -> str | None:
    rules = get_effective_risk_rules(session, trader.id)
    rule = rules.get(metric)
    if rule is None or not rule.enabled:
        return None

    state = session.scalar(
        select(RiskState).where(
            RiskState.trader_id == trader.id,
            RiskState.rule_id == rule.rule_id,
            RiskState.scope_key == scope_key,
        )
    )
    currently_triggered = state.triggered if state is not None else False
    res = evaluate_hysteresis(rule, currently_triggered, value)

    if state is None:
        state = RiskState(
            trader_id=trader.id,
            rule_id=rule.rule_id,
            scope_key=scope_key,
            triggered=res.new_triggered,
            last_value=d_str(value, 2) or "0",
            last_transition_at_ms=at_ms,
            rule_version=rule.version,
        )
        session.add(state)
    else:
        state.last_value = d_str(value, 2) or "0"
        if res.transition is not None:
            state.triggered = res.new_triggered
            state.last_transition_at_ms = at_ms
            state.rule_version = rule.version

    if res.transition is None:
        return None

    feed_id: str | None = None
    if res.transition == "TRIGGERED" and not historical:
        val_txt = d_str(value, 2) or "0"
        trig_txt = d_str(rule.trigger_value, 2) or "0"
        rec_txt = d_str(rule.recover_value, 2) or "0"
        scope_prefix = ""
        ev_symbol: str | None = None
        ev_side: str | None = None
        if scope_key.startswith("pos:"):
            parts = scope_key.split(":")
            if len(parts) == 3:
                ev_symbol = parts[1]
                ev_side = parts[2]
                scope_prefix = f" · {ev_symbol} {'多' if ev_side == 'LONG' else '空'}"
        feed_id = f"evt:risk:{trader.portfolio_id}:{rule.metric}:{scope_key}:{at_ms}"
        summary_tail = (
            "（翻红或平仓后自动复位）"
            if rule.metric == "underwater_hold_hours"
            else f"（恢复线 {rec_txt}{rule.unit}）"
        )
        context_tail = ""
        if rule.metric == "open_position_loss_pct" and context:
            context_tail = (
                f" · 当前持仓合计浮盈亏 {context.get('floating_pnl', '0')} USDT"
                f" · 账户权益 {context.get('account_equity', '0')} USDT"
            )
        publish_event_in_tx(
            session,
            trader=trader,
            event_id=feed_id,
            primary_topic=Topic.RISK.value,
            matched_topics=[Topic.RISK.value],
            action=EventAction.RISK_BREACH.value,
            symbol=ev_symbol,
            position_side=ev_side,
            title=f"{rule.name}{scope_prefix} {val_txt}{rule.unit}",
            summary=f"当前持仓浮亏占账户 {val_txt}{rule.unit}，已越过触发线 {trig_txt}{rule.unit}{summary_tail}{context_tail}",
            occurred_at_ms=at_ms,
            has_risk=True,
            risk_reason=f"{rule.name}{scope_prefix} {val_txt}{rule.unit} ≥ {trig_txt}{rule.unit}{context_tail} · 规则 v{rule.version}",
            rule_version=rule.version,
            payload={
                "metric": rule.metric,
                "is_estimated": estimated,
                "value": val_txt,
                "trigger": trig_txt,
                "recover": rec_txt,
                "unit": rule.unit,
                "scope_key": scope_key,
                **(context or {}),
            },
            evidence=evidence or {},
        )

    session.add(
        RiskHistory(
            trader_id=trader.id,
            rule_id=rule.rule_id,
            rule_name=rule.name,
            metric=rule.metric,
            scope_key=scope_key,
            transition=res.transition,
            observed_value=d_str(value, 2) or "0",
            threshold_value=d_str(rule.trigger_value if res.transition == "TRIGGERED" else rule.recover_value, 2) or "0",
            unit=rule.unit,
            rule_version=rule.version,
            feed_event_id=feed_id,
            occurred_at_ms=at_ms,
        )
    )
    return res.transition


def evaluate_risk_metric(
    session: Session,
    *,
    trader_id: str,
    metric: str,
    value: Decimal,
    at_ms: int,
    scope_key: str = "portfolio",
    historical: bool = False,
) -> str | None:
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return None
        return _evaluate_metric_in_tx(
            session, trader=trader, metric=metric, scope_key=scope_key, value=value, at_ms=at_ms, historical=historical
        )


def ingest_copyist_snapshot(
    session: Session,
    *,
    trader_id: str,
    captured_at_ms: int,
    rows: list[dict[str, Any]],
    is_complete: bool,
) -> bool:
    """Persist copyist snapshot and diff lifecycle ONLY when snapshot pagination is complete."""
    if not is_complete:
        return False
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return False
        if trader.copier_observation_start_ms is None:
            trader.copier_observation_start_ms = captured_at_ms

        seen_ids: set[str] = set()
        for r in rows:
            cpid = str(r.get("copyPortfolioId") or "").strip()
            if not cpid or cpid in seen_ids:
                continue
            seen_ids.add(cpid)
            nick = str(r.get("nickname") or "匿名")
            bal = d_str(to_decimal(r.get("marginBalance")), 2) or "0"
            pnl = d_str(to_decimal(r.get("totalPnl")), 2) or "0"
            roi = d_str(to_decimal(r.get("totalRoi")), 2) or "0"
            entry_ms = int(r.get("createTime") or captured_at_ms)

            session.execute(
                insert_or_ignore(
                    session,
                    CopyistSnapshot,
                    values={
                        "trader_id": trader_id,
                        "captured_at_ms": captured_at_ms,
                        "copy_portfolio_id": cpid,
                        "nickname": nick,
                        "margin_balance": bal,
                        "total_pnl": pnl,
                        "total_roi_pct": roi,
                        "entry_time_ms": entry_ms,
                    },
                    index_elements=["trader_id", "captured_at_ms", "copy_portfolio_id"],
                )
            )

            life = session.scalar(
                select(CopyistLifecycle).where(
                    CopyistLifecycle.trader_id == trader_id,
                    CopyistLifecycle.copy_portfolio_id == cpid,
                )
            )
            if life is None:
                session.add(
                    CopyistLifecycle(
                        trader_id=trader_id,
                        copy_portfolio_id=cpid,
                        nickname=nick,
                        status="active",
                        entry_time_ms=entry_ms,
                        first_seen_at_ms=captured_at_ms,
                        last_seen_at_ms=captured_at_ms,
                        margin_balance=bal,
                        total_pnl=pnl,
                        total_roi_pct=roi,
                    )
                )
            else:
                life.nickname = nick
                life.status = "active"
                life.exited_at_ms = None
                life.last_seen_at_ms = captured_at_ms
                life.margin_balance = bal
                life.total_pnl = pnl
                life.total_roi_pct = roi

        # Mark previously active copiers absent from this COMPLETE snapshot as exited (including empty snapshots)
        active_rows = list(
            session.scalars(
                select(CopyistLifecycle).where(
                    CopyistLifecycle.trader_id == trader_id,
                    CopyistLifecycle.status == "active",
                )
            ).all()
        )
        for life in active_rows:
            if life.copy_portfolio_id not in seen_ids:
                life.status = "exited"
                life.exited_at_ms = captured_at_ms

        # Keep snapshots bounded: prune snapshots older than 14 days
        cutoff = captured_at_ms - 14 * 86_400_000
        session.execute(
            delete(CopyistSnapshot).where(
                CopyistSnapshot.trader_id == trader_id,
                CopyistSnapshot.captured_at_ms < cutoff,
            )
        )
    return True
