from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..db import immediate_transaction, now_ms
from ..domain.analytics import TransferSummaryRow
from ..domain.engine import (
    ExistingPositionState,
    PositionDelta,
    advance_underwater_state,
    diff_positions,
    evaluate_hysteresis,
    evaluate_transfer_context,
    normalize_positions,
    select_recipients,
    update_mfe_mae,
)
from ..domain.equity import parse_strict_decimal
from ..domain.formatter import format_event_numbers, risk_summary
from ..domain.position_risk import (
    CrossRisk,
    Portfolio,
    RoundCapital,
    changed_notional,
)
from ..domain.replay import replay_deltas, split_reversal
from ..domain.types import (
    ZERO,
    EventAction,
    HysteresisRule,
    NormalizedPosition,
    PositionSnapshotItem,
    Topic,
    TransferFact,
    d_str,
    to_decimal,
)
from ..domain.valuation import percentage, position_roe_pct
from ..models import (
    CopyistLifecycle,
    FeedEvent,
    Operation,
    OrderRecord,
    OutboxTask,
    Position,
    RiskHistory,
    RiskState,
    Trader,
    TransferRecord,
)
from ..storage.dialect import insert_or_ignore
from ..storage.progress import advance_sync_state, get_backfill_cursor, get_sync_state
from .equity import (
    recompute_wallet_balance,
    reconcile_partial_report_settlements,
    resolve_trader_equity_state,
    sync_estimated_balance,
)
from .ledger import (
    append_operation,
    close_position,
    operation_fields,
    order_facts,
    pending_close,
    position_metrics,
    rebuild_operations,
    reconcile_pending_reports,
    reconcile_report,
    record_extremes,
    record_snapshot,
)
from .policies import (
    get_effective_risk_rules,
    load_quiet_hours,
    load_target_subscriptions,
)
from .position_risk import (
    ValuedPosition,
    alert_metrics,
    begin_round,
    capital_for,
    end_round,
    equity_at_changes,
    initialize_round,
    load_round_transfers,
    load_schedules,
    refresh_transfer_principals,
    snapshot_equity,
    value_portfolio,
    value_positions,
)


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
    revise: bool = False,
    requeue_sent: bool = True,
) -> FeedEvent:
    """Insert a FeedEvent and deduplicated OutboxTasks inside the caller's transaction."""
    existing = session.scalar(select(FeedEvent).where(FeedEvent.id == event_id))
    if existing is not None and not revise:
        return existing

    ts = now_ms()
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
    if existing is None:
        session.add(ev)
    else:
        if existing.payload_json == ev.payload_json and existing.summary == ev.summary:
            return existing
        # The SSE cursor advances on edits while the public event id and outbox key stay stable.
        existing.seq = (session.scalar(select(func.max(FeedEvent.seq))) or 0) + 1
        existing.title, existing.summary = ev.title, ev.summary
        existing.payload_json, existing.evidence_json = ev.payload_json, ev.evidence_json
        existing.merge_count, existing.merge_window_seconds = merge_count, merge_window_seconds
        existing.occurred_at_ms = occurred_at_ms
        ev = existing
    session.flush()

    if (trader.last_event_at_ms or 0) < occurred_at_ms:
        trader.last_event_at_ms = occurred_at_ms

    if existing is not None and not requeue_sent:
        return ev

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
        if existing is not None and requeue_sent:
            session.execute(update(OutboxTask).where(
                OutboxTask.event_id == ev.id, OutboxTask.target_id == rec.target_id, OutboxTask.status == "sent",
            ).values(status="pending", attempts=0, next_attempt_at_ms=ts))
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


def _publish_operation(
    session: Session, trader: Trader, op: Operation, metrics: dict[str, Any], position: Position,
    *, requeue_sent: bool = True,
) -> None:
    op.event_id = op.event_id or f"evt:op:{trader.portfolio_id}:{op.id}"
    principal = to_decimal(metrics.get("round_principal"))
    payload = {**metrics, **operation_fields(op, principal)}
    if trader.equity_suspect and payload.get("equity_status") is None:
        payload["equity_status"] = "suspect"
    payload["reference_price"] = payload["source"] == "snapshot" and op.action in ("REDUCE", "CLOSE")
    payload["is_estimated"] = position.is_estimated or payload["source"] == "snapshot"
    amount = payload["quantity_pct"]
    qty = f"{op.qty_before} → {op.qty_after}"
    if amount is not None:
        qty += f"（{'+' if op.action == 'ADD' else '-'}{amount}%）"
    price_label = "成交均价"
    if payload["source"] == "snapshot":
        price_label = "参考价" if payload["reference_price"] else "推算均价"
    summary = f"{qty} · {price_label} {op.avg_price}"
    if op.entry_before and op.entry_after and op.entry_before != op.entry_after:
        summary += f" · 持仓均价 {op.entry_before} → {op.entry_after}"
    if op.action in ("REDUCE", "CLOSE") and op.realized_pnl is not None:
        pnl_label = "推算本次盈亏" if payload["source"] == "snapshot" else "本次盈亏"
        summary += f" · {pnl_label} {d_str(to_decimal(op.realized_pnl), 2)} U"
    if op.action == "CLOSE":
        payload.update(position_metrics(position))
        if position.report_id:
            payload["is_estimated"] = False
        if payload["lifetime_pnl"] is not None:
            payload["account_pnl_pct"] = d_str(percentage(to_decimal(payload["lifetime_pnl"]), principal), 2)
        summary += f" · 峰值 {position.max_open_interest} · 加 {position.add_count} 次 / 减 {position.reduce_count} 次"
        if position.fill_pnl is not None:
            summary += f" · 累计成交盈亏 {d_str(to_decimal(position.fill_pnl), 2)} U"
        if position.report_id:
            summary += f" · 交易所平仓 {d_str(to_decimal(position.realized_pnl), 2)} U"
            if payload["status"] == "DISCREPANCY":
                summary += f" · 待解释差额 {payload['difference']} U"
        else:
            summary += " · 待交易所核对"
    tag = payload["behavior_tag"]
    title = f"{op.symbol} · {payload['label']}" + (f" · {tag}" if tag else "")
    publish_event_in_tx(
        session, trader=trader, event_id=op.event_id, primary_topic=Topic.POSITION.value,
        matched_topics=[Topic.POSITION.value], action=op.action, symbol=op.symbol, position_side=op.position_side,
        title=title, summary=summary, occurred_at_ms=op.ended_at_ms, merge_count=payload["merge_count"],
        merge_window_seconds=payload["merge_window_seconds"], payload=payload,
        evidence={"source": payload["source"], "fills": json.loads(op.parts_json)},
        revise=True, requeue_sent=requeue_sent,
    )


def replay_history(session: Session, trader: Trader, symbols: set[str] | None = None) -> None:
    for op, position in rebuild_operations(session, trader, symbols=symbols):
        event = session.scalar(select(FeedEvent).where(FeedEvent.id == op.event_id))
        if event:
            _publish_operation(session, trader, op, json.loads(event.payload_json), position, requeue_sent=False)


def update_close_event(session: Session, trader: Trader, position: Position) -> None:
    op = session.scalar(select(Operation).where(
        Operation.trader_id == trader.id, Operation.lifecycle_id == position.lifecycle_id,
        Operation.action == "CLOSE", Operation.event_id.is_not(None),
    ))
    if op and op.event_id:
        event = session.scalar(select(FeedEvent).where(FeedEvent.id == op.event_id))
        if event:
            _publish_operation(session, trader, op, json.loads(event.payload_json), position, requeue_sent=False)


def _collect_position_changes(
    session: Session,
    trader: Trader,
    prev_map: dict[tuple[str, str], ExistingPositionState],
    row_map: dict[tuple[str, str], Position],
    normalized: dict[tuple[str, str], NormalizedPosition],
    *,
    one_way_symbols: set[str] | None,
    at_ms: int,
    historical: bool,
    cursor: dict[str, Any],
    reconstruct_untrusted: set[str],
    replay_orders: list[dict[str, Any]] | None,
) -> tuple[
    list[tuple[int, PositionDelta]],
    dict[tuple[str, str], dict[str, Any]],
    set[str],
    set[str],
    dict[str, Any],
]:
    untrusted = set(reconstruct_untrusted)
    progress: dict[str, Any] = {"hidden": replay_orders is not None}
    filled_symbols: set[str] = set()
    late_symbols: set[str] = set()
    if replay_orders is not None:
        last_id = cursor.get("order_id", 0)
        progress["order_id"] = max(last_id, max((o["id"] for o in replay_orders), default=0))
        fills = [
            o for o in replay_orders
            if o["id"] > last_id and o["order_update_time_ms"] >= trader.sync_started_at_ms
        ]
        filled_symbols = {str(o["symbol"]).upper() for o in fills if o.get("symbol")}
        changes = [] if historical else replay_deltas(prev_map, normalized, fills, untrusted)
        late_symbols.update(filled_symbols & (untrusted - reconstruct_untrusted))
    else:
        last_id = cursor.get("order_id", 0)
        new_orders = list(session.scalars(select(OrderRecord).where(
            OrderRecord.trader_id == trader.id, OrderRecord.id > last_id,
            OrderRecord.order_update_time_ms >= trader.sync_started_at_ms,
        )))
        progress["order_id"] = max((o.id for o in new_orders), default=last_id)
        late_symbols = {o.symbol for o in new_orders if o.order_update_time_ms < trader.last_position_poll_ms}
        fresh = [o for o in new_orders if o.order_update_time_ms >= trader.last_position_poll_ms]
        rejected: set[str] = set()
        changes = replay_deltas(prev_map, normalized, order_facts(fresh), rejected) if fresh else []
        covered = {d.symbol for _, d in changes}
        fallback = [
            d for d in diff_positions(prev_map, normalized, one_way_symbols=one_way_symbols)
            if d.symbol not in untrusted and d.symbol not in covered
        ]
        changes.extend((at_ms, part) for d in fallback for part in split_reversal(d))
        # Orders can lead the public position endpoint. Reconcile once its quantity catches up.
        waiting = set(cursor.get("waiting", [])) | ({o.symbol for o in fresh} & rejected)
        changed_symbols = {d.symbol for _, d in changes}
        late_symbols.update(waiting & changed_symbols)
        progress["waiting"] = sorted(waiting - changed_symbols) if not historical else []

    # Heal stale ghost positions when full replay is trusted and closing evidence exists,
    # while still keeping missing positions that have neither new fills nor confirmed closure.
    reports = {
        key: report for key, row in row_map.items()
        if key not in normalized and (report := pending_close(session, row))
    }
    reconciled_closed_keys = set(reports)
    if replay_orders is not None and not historical:
        for key, prev_row in row_map.items():
            sym_u = prev_row.symbol.upper()
            if key in normalized or sym_u in reconstruct_untrusted or sym_u not in untrusted:
                continue
            has_evidence = sym_u in filled_symbols or (
                session.scalar(
                    select(Position.id)
                    .where(
                        Position.trader_id == trader.id,
                        Position.closed_at_ms > 0,
                        Position.symbol == prev_row.symbol,
                        Position.position_side == prev_row.position_side,
                        Position.closed_at_ms >= prev_row.opened_at_ms,
                    )
                    .limit(1)
                )
                is not None
            )
            if has_evidence:
                reconciled_closed_keys.add(key)

    for key, report in reports.items():
        if any((d.symbol, d.side) == key and d.action == EventAction.CLOSE for _, d in changes):
            continue
        (closing,) = diff_positions({key: prev_map[key]}, {})
        changes.append((int(report["closed"]), closing))
        if not any(k != key and k[0] == key[0] for k in row_map):
            reconstruct_untrusted.discard(key[0])
    changes.sort(key=lambda change: change[0])

    kept_untrusted = set(reconstruct_untrusted)
    for sym_u in untrusted - reconstruct_untrusted:
        if any(
            key[0].upper() == sym_u and key not in normalized and key not in reconciled_closed_keys
            for key in row_map
        ):
            kept_untrusted.add(sym_u)
    return changes, reports, kept_untrusted, late_symbols, progress


def _apply_position_changes(
    session: Session,
    trader: Trader,
    row_map: dict[tuple[str, str], Position],
    changes: list[tuple[int, PositionDelta]],
    references: list[Decimal],
    reports: dict[tuple[str, str], dict[str, Any]],
    existing_rows: list[Position],
    *,
    hidden: bool,
    priced: bool,
) -> tuple[dict[str, tuple[Operation, dict[str, Any], Position]], int | None, RoundCapital | None]:
    if not changes:
        return {}, None, None
    prior_portfolio, prior_risk, _ = value_portfolio(session, trader)
    schedules = load_schedules(session, {p.symbol for p in existing_rows} | {d.symbol for _, d in changes})
    trade_marks: dict[str, Decimal] = {}
    pending: dict[str, tuple[Operation, dict[str, Any], Position]] = {}
    transfers = load_round_transfers(session, trader)
    flows = capital_for(trader, transfers)
    closed_round: int | None = None
    closing_capital: RoundCapital | None = None

    for (event_ms, delta), reference in zip(changes, references, strict=True):
        key = (delta.symbol, delta.side)
        if delta.action == EventAction.OPEN:
            if not row_map:
                begin_round(session, trader, event_ms, reference)
                transfers = load_round_transfers(session, trader)
                flows = capital_for(trader, transfers)
                assert trader.current_round is not None
                trader.current_round.opening_balance = d_str(reference - flows.deposits + flows.withdrawals)
                if transfers:
                    refresh_transfer_principals(session, trader)
            row_map[key] = Position(
                trader_id=trader.id, symbol=delta.symbol, position_side=delta.side,
                lifecycle_id=f"lc:{delta.symbol}:{delta.side}:{event_ms}:{delta.order_id or 0}",
                entry_price=d_str(delta.entry_price_after) or "0", opened_at_ms=event_ms,
                leverage=d_str(delta.leverage), is_estimated=hidden, updated_at_ms=event_ms,
                mfe_at_ms=event_ms, mae_at_ms=event_ms,
                round_start_ms=trader.current_round.started_at_ms if trader.current_round else None,
            )
            session.add(row_map[key])
            session.flush()
        row = row_map[key]
        capital = capital_for(trader, transfers, through=event_ms)
        reference -= (flows.deposits - capital.deposits) - (flows.withdrawals - capital.withdrawals)
        previous = session.scalar(select(Operation).where(
            Operation.trader_id == trader.id, Operation.lifecycle_id == row.lifecycle_id,
        ).order_by(Operation.ended_at_ms.desc(), Operation.started_at_ms.desc()).limit(1))
        cutoff = max((t.occurred_at_ms for t in transfers if t.occurred_at_ms <= event_ms), default=0)
        op = append_operation(row, delta, event_ms, previous, cutoff)
        session.add(op)
        qty = abs(delta.qty_after - delta.qty_before)
        changed_amt = changed_notional(delta)
        if delta.order_id is not None or changed_amt is None:
            trade_price = delta.price
            amount = trade_price * qty
        else:
            amount = changed_amt
            trade_price = amount / qty
        trade_marks[delta.symbol] = trade_price
        if delta.entry_price_after:
            row.entry_price = d_str(delta.entry_price_after) or "0"
        row.quantity = d_str(delta.qty_after) or "0"
        row.mark_price = d_str(delta.price) or "0"
        metrics: dict[str, Any] = {
            "unrealized_pnl": d_str(delta.unrealized_pnl, 2),
            "before_leverage": d_str(prior_portfolio.leverage, 2),
            "before_down_pct": d_str(prior_risk.down_pct, 2),
            "before_up_pct": d_str(prior_risk.up_pct, 2),
        }
        saved = pending[op.id][1] if op.id in pending else None
        if not saved and op.event_id:
            prev_event = session.scalar(select(FeedEvent).where(FeedEvent.id == op.event_id))
            if prev_event:
                saved = json.loads(prev_event.payload_json)
        if saved:
            for field in ("before_leverage", "before_down_pct", "before_up_pct"):
                metrics[field] = saved.get(field)
        if delta.action == EventAction.CLOSE:
            close_position(row, event_ms)
            if key in reports:
                session.flush()
                reconcile_report(session, trader.id, reports.pop(key))
            del row_map[key]
            metrics["account_pnl_pct"] = d_str(percentage(delta.unrealized_pnl, capital.principal), 2)
            if not row_map:
                closed_round = row.round_start_ms
                closing_capital = capital
                end_round(session, trader, event_ms, reference)
        prior_portfolio, prior_risk, interim = value_positions(
            trader, list(row_map.values()), trade_marks, reference, capital, schedules, priced=priced,
        )
        metrics.update(prior_portfolio.fields())
        metrics.update(prior_risk.fields(reference))
        if reference > ZERO:
            if delta.qty_after > delta.qty_before:
                metrics["leverage_increase"] = d_str(amount / reference, 8)
            else:
                metrics["leverage_decrease"] = d_str(-amount / reference, 8)
        for leg in interim:
            if leg.row == row:
                metrics.update(leg.fields)
                metrics["unrealized_pnl"] = d_str(leg.pnl, 2)
        if delta.order_id is not None:
            record_snapshot(
                session, trader, event_ms, op.action, f"{op.id}:{delta.order_id}",
                {**metrics, **operation_fields(op, to_decimal(metrics["round_principal"]))},
                round_start=op.round_start_ms,
            )
        pending[op.id] = (op, metrics, row)
        session.flush()
    return pending, closed_round, closing_capital


def _reconcile_open_positions(
    session: Session,
    trader: Trader,
    row_map: dict[tuple[str, str], Position],
    normalized: dict[tuple[str, str], NormalizedPosition],
    deltas: list[PositionDelta],
    kept_untrusted: set[str],
    *,
    at_ms: int,
    equity: Decimal,
    progress: dict[str, Any],
) -> None:
    advance_sync_state(session, trader.id, "positions", "live", at_ms=at_ms, cursor=progress)
    trader.last_position_poll_ms = at_ms
    for key, old in list(row_map.items()):
        if old.symbol in kept_untrusted:
            continue
        new = normalized.get(key)
        if new is None or (new.opened_at_ms and new.opened_at_ms > old.opened_at_ms + 60_000):
            close_at = min(at_ms, new.opened_at_ms) if (new is not None and new.opened_at_ms) else at_ms
            close_position(old, close_at)
            del row_map[key]
            if not row_map and new and trader.current_round:
                end_round(session, trader, close_at, equity)
    session.flush()

    delta_tags = {(d.symbol, d.side): d.behavior_tag for d in deltas if d.behavior_tag}
    for key, pos in normalized.items():
        if pos.symbol in kept_untrusted:
            continue
        if key not in row_map:
            row = Position(
                trader_id=trader.id, symbol=pos.symbol, position_side=pos.side.value,
                lifecycle_id=f"lc:{pos.symbol}:{pos.side.value}:{pos.opened_at_ms or at_ms}:{at_ms}",
                opened_at_ms=pos.opened_at_ms or at_ms, updated_at_ms=at_ms,
                mfe_at_ms=at_ms, mae_at_ms=at_ms,
                round_start_ms=trader.current_round.started_at_ms if trader.current_round else None,
            )
            row_map[key] = row
            session.add(row)
        row = row_map[key]
        row.quantity = d_str(pos.quantity) or "0"
        row.max_open_interest = d_str(max(to_decimal(row.max_open_interest), pos.quantity)) or "0"
        row.entry_price = d_str(pos.entry_price) or "0"
        row.mark_price = d_str(pos.mark_price) or "0"
        row.leverage = d_str(pos.leverage) or "1"
        row.isolated, row.is_estimated = pos.isolated, pos.is_estimated
        row.unrealized_pnl = d_str(pos.unrealized_pnl, 4) or "0"
        row.unrealized_pnl_pct = d_str(pos.unrealized_pnl_pct, 2) or "0"
        row.notional_value = d_str(pos.notional_value, 2) or "0"
        row.updated_at_ms = at_ms
        if pos.opened_at_ms:
            row.opened_at_ms = min(row.opened_at_ms, pos.opened_at_ms)
        tags = json.loads(row.behavior_tags_json or "[]")
        for tag in ("估算仓位" if pos.is_estimated else None, delta_tags.get(key)):
            if tag and tag not in tags:
                tags.append(tag)
        row.behavior_tags_json = json.dumps(tags[-3:], ensure_ascii=False)
    session.flush()

    if not row_map and not kept_untrusted:
        end_round(session, trader, at_ms, equity)
    elif trader.current_round is None and not kept_untrusted:
        initialize_round(session, trader, list(row_map.values()))
    trader.last_trusted_at_ms = at_ms
    trader.last_error = None
    if not trader.paused and trader.initial_sync_done:
        trader.sync_status = "healthy"


def ingest_position_snapshot(
    session: Session,
    *,
    trader_id: str,
    items: list[PositionSnapshotItem],
    one_way_symbols: set[str] | None,
    at_ms: int,
    historical: bool = False,
    emit_events: bool = True,
    evaluate_risk: bool | None = None,
    untrusted_symbols: set[str] | None = None,
    replay_orders: list[dict[str, Any]] | None = None,
) -> list[PositionDelta]:
    """Reconcile positions, publish eligible changes and checkpoint the poll atomically."""
    normalized = normalize_positions(items)
    reconstruct_untrusted = {s.upper() for s in (untrusted_symbols or set())}
    all_estimated = bool(normalized) and all(p.is_estimated for p in normalized.values())
    do_risk = (not all_estimated) if evaluate_risk is None else evaluate_risk
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return []

        existing_rows = list(session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader_id)).all())
        prev_map: dict[tuple[str, str], ExistingPositionState] = {}
        row_map: dict[tuple[str, str], Position] = {}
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
        changes, reports, kept_untrusted, late_symbols, progress = _collect_position_changes(
            session, trader, prev_map, row_map, normalized,
            one_way_symbols=one_way_symbols, at_ms=at_ms, historical=historical,
            cursor=cursor, reconstruct_untrusted=reconstruct_untrusted, replay_orders=replay_orders,
        )
        deltas = [delta for _, delta in changes]
        do_risk = do_risk and not kept_untrusted
        priced = do_risk and all(p.mark_price > ZERO for p in items if p.quantity != ZERO)
        progress["priced"] = priced
        if not historical and priced and cursor.get("priced", True):
            marks = {p.symbol: p.mark_price for p in normalized.values()}
            equity, references = equity_at_changes(trader, existing_rows, marks, changes)
        else:
            equity = to_decimal(trader.margin_balance)
            references = [equity] * len(deltas)

        initialize_round(session, trader, existing_rows)
        pending, closed_round, closing_capital = (
            _apply_position_changes(
                session, trader, row_map, changes, references, reports, existing_rows,
                hidden=hidden, priced=priced,
            )
            if (not historical and changes) else ({}, None, None)
        )
        trader.estimated_balance = d_str(equity, 2) or "0"
        _reconcile_open_positions(
            session, trader, row_map, normalized, deltas, kept_untrusted,
            at_ms=at_ms, equity=equity, progress=progress,
        )
        revised = reconcile_pending_reports(session, trader) if trader.initial_sync_done else []
        late_symbols.update(position.symbol for position in revised)
        if historical and trader.initial_sync_done:
            rebuild_operations(session, trader)
        if trader.initial_sync_done:
            reconcile_partial_report_settlements(session, trader.id)
        if trader.wallet_anchor is not None:
            recompute_wallet_balance(session, trader)
            sync_estimated_balance(session, trader)

        portfolio, risk, valued = value_portfolio(session, trader, capital=closing_capital if not row_map else None)
        by_key = {(p.row.symbol, p.row.position_side): p for p in valued}
        if not valued and existing_rows:
            closed_round = closed_round or existing_rows[0].round_start_ms
        initial_keys = {
            key for key, row in row_map.items()
            if key not in prev_map or row.lifecycle_id != prev_map[key].lifecycle_id
        }
        if priced and (valued or pending or existing_rows):
            record_valuation(
                session, trader, at_ms, portfolio, risk, valued,
                closed_round=closed_round, initial_keys=initial_keys,
            )
        for op, metrics, row in pending.values():
            current = by_key.get((op.symbol, op.position_side))
            final_position = current is not None and current.row == row and current.row.last_trade_ms == op.ended_at_ms
            same_round = (
                trader.current_round is not None and trader.current_round.started_at_ms == op.round_start_ms
                and metrics["round_principal"] == d_str(portfolio.capital.principal, 2)
            )
            from_snapshot = operation_fields(op)["source"] == "snapshot"
            if from_snapshot and same_round and (final_position or op.action == "CLOSE"):
                metrics.update(portfolio.fields())
                metrics.update(risk.fields(portfolio.equity))
                if current and final_position:
                    metrics.update(current.fields)
                    metrics["unrealized_pnl"] = d_str(current.pnl, 2)
            if from_snapshot:
                record_snapshot(
                    session, trader, op.ended_at_ms, op.action, f"{op.id}:{op.ended_at_ms}",
                    {**metrics, **operation_fields(op, to_decimal(metrics["round_principal"]))},
                    round_start=op.round_start_ms,
                )
            if emit_events:
                _publish_operation(session, trader, op, metrics, row)
        if late_symbols and not historical:
            replay_history(session, trader, late_symbols)
            for position in revised:
                update_close_event(session, trader, position)
        if do_risk and (priced or not valued):
            removed = {
                key for key, old_state in prev_map.items()
                if key not in row_map or row_map[key].lifecycle_id != old_state.lifecycle_id
            }
            evaluate_risk_metrics(
                session, trader, at_ms, portfolio, risk, valued, historical=historical,
                removed=removed, closed_round=closed_round,
            )
    return deltas


def record_valuation(
    session: Session, trader: Trader, at_ms: int, portfolio: Portfolio, risk: CrossRisk,
    valued: list[ValuedPosition], *, live: bool = False, closed_round: int | None = None,
    initial_keys: set[tuple[str, str]] | None = None,
) -> int:
    changed = 0
    for item in valued:
        row = item.row
        pct = position_roe_pct(item.pnl, item.exposure.quantity, item.exposure.mark, to_decimal(row.leverage))
        if not live:
            pct = to_decimal(row.unrealized_pnl_pct)
        mfe, peak, peak_at, mae, trough, trough_at = update_mfe_mae(
            prev_mfe_pct=to_decimal(row.mfe_pct), prev_mfe_pnl=to_decimal(row.mfe_pnl),
            prev_mfe_at_ms=row.mfe_at_ms, prev_mae_pct=to_decimal(row.mae_pct),
            prev_mae_pnl=to_decimal(row.mae_pnl), prev_mae_at_ms=row.mae_at_ms,
            cur_pnl=item.pnl.quantize(Decimal("0.0001")), cur_pnl_pct=pct.quantize(Decimal("0.000001")), at_ms=at_ms,
        )
        extreme = peak != to_decimal(row.mfe_pnl) or trough != to_decimal(row.mae_pnl)
        row.mfe_pnl, row.mae_pnl = d_str(peak) or "0", d_str(trough) or "0"
        row.mfe_pct, row.mae_pct = d_str(mfe) or "0", d_str(mae) or "0"
        row.mfe_at_ms, row.mae_at_ms = peak_at, trough_at
        distance = item.fields["liquidation_distance_pct"]
        lev_val = None if trader.equity_suspect else portfolio.leverage
        dist_val = (
            None if trader.equity_suspect
            else (to_decimal(distance) if distance is not None else None)
        )
        if record_extremes(
            row,
            at_ms,
            item.pnl,
            item.exposure.mark * item.exposure.quantity,
            lev_val,
            dist_val,
            entry_notional=item.exposure.entry * item.exposure.quantity,
            initial=(row.symbol, row.position_side) in (initial_keys or ()),
        ) or extreme:
            changed += 1
    if live and not changed:
        return 0
    snapshot: dict[str, Any] = {**portfolio.fields(), **risk.fields(portfolio.equity)}
    snapshot["positions"] = [
        {"lifecycle_id": p.row.lifecycle_id, "symbol": p.row.symbol, "side": p.row.position_side,
         "quantity": p.row.quantity, "entry": p.row.entry_price, "mark": d_str(p.exposure.mark),
         "floating": d_str(p.pnl, 4), **p.fields} for p in valued
    ]
    cycle = trader.current_round.started_at_ms if trader.current_round else closed_round
    reference = str(at_ms) if changed or not valued else f"{cycle}:{at_ms // 600_000}"
    record_snapshot(session, trader, at_ms, "extreme" if changed else "poll", reference, snapshot, round_start=cycle)
    return changed


def _evaluate_bounded_metric_in_tx(
    session: Session,
    *,
    trader: Trader,
    rules: dict[str, HysteresisRule],
    metric: str,
    low_value: Decimal | None,
    high_value: Decimal | None,
    point_value: Decimal,
    at_ms: int,
    historical: bool,
    estimated: bool,
    context: dict[str, Any],
    round_start: int | None = None,
) -> str | None:
    """Gate provisional equity-dependent metrics: trigger only if both bounds breach, recover only if both recover."""
    rule = rules.get(metric)
    if rule is None or not rule.enabled:
        return None
    if low_value is None or high_value is None or low_value == high_value:
        return _evaluate_metric_in_tx(
            session, trader=trader, rules=rules, metric=metric, estimated=estimated,
            scope_key="portfolio", value=point_value, at_ms=at_ms, historical=historical,
            context=context, evidence=context, round_start=round_start,
        )
    state = session.scalar(
        select(RiskState).where(
            RiskState.trader_id == trader.id,
            RiskState.rule_id == rule.rule_id,
            RiskState.scope_key == "portfolio",
        )
    )
    currently_triggered = state.triggered if state is not None else False
    res_low = evaluate_hysteresis(rule, currently_triggered, low_value)
    res_high = evaluate_hysteresis(rule, currently_triggered, high_value)
    # Only transition when both interval endpoints agree on the transition.
    if res_low.transition is None or res_low.transition != res_high.transition:
        return None
    return _evaluate_metric_in_tx(
        session, trader=trader, rules=rules, metric=metric, estimated=estimated,
        scope_key="portfolio", value=point_value, at_ms=at_ms, historical=historical,
        context=context, evidence=context, round_start=round_start,
    )


def evaluate_risk_metrics(
    session: Session, trader: Trader, at_ms: int, portfolio: Portfolio, risk: CrossRisk, valued: list[ValuedPosition],
    *, historical: bool = False, removed: set[tuple[str, str]] | None = None, closed_round: int | None = None,
) -> None:
    rules = get_effective_risk_rules(session, trader.id)
    estimated = any(item.row.is_estimated for item in valued)
    eq_state = resolve_trader_equity_state(session, trader, has_positions=bool(valued), at_ms=at_ms)
    context = alert_metrics(portfolio, risk, valued)
    if eq_state.status in ("provisional", "suspect", "unavailable"):
        context["equity_status"] = eq_state.status
    for symbol, side in sorted(removed or ()):
        _evaluate_metric_in_tx(
            session, trader=trader, rules=rules, metric="underwater_hold_hours",
            scope_key=f"pos:{symbol}:{side}", value=ZERO, at_ms=at_ms, historical=historical,
            context=context, evidence={"symbol": symbol, "side": side, "reason": "closed"},
            round_start=closed_round,
        )
    session.flush()
    exposure: dict[str, Decimal] = {}
    for item in valued:
        symbol = item.row.symbol
        exposure[symbol] = exposure.get(symbol, ZERO) + item.exposure.mark * item.exposure.quantity
    loss = portfolio.floating_pct
    open_loss_val = max(-loss, ZERO) if loss is not None else None
    if open_loss_val is not None or not valued:
        _evaluate_metric_in_tx(
            session, trader=trader, rules=rules, metric="open_position_loss_pct", estimated=estimated,
            scope_key="portfolio", value=open_loss_val or ZERO, at_ms=at_ms, historical=historical,
            context=context, evidence=context, round_start=closed_round if not valued else None,
        )

    # Gate equity-dependent metrics (nominal_leverage, margin_ratio_pct) strictly BEFORE evaluation.
    if eq_state.status in ("verified", "provisional"):
        eq_low = (
            eq_state.wallet_lower + portfolio.floating
            if eq_state.wallet_lower is not None else None
        )
        eq_high = (
            eq_state.wallet_upper + portfolio.floating
            if eq_state.wallet_upper is not None else None
        )
        if not valued:
            for eq_metric in ("margin_ratio_pct", "nominal_leverage"):
                _evaluate_metric_in_tx(
                    session, trader=trader, rules=rules, metric=eq_metric, estimated=estimated,
                    scope_key="portfolio", value=ZERO, at_ms=at_ms, historical=historical,
                    context=context, evidence=context, round_start=closed_round,
                )
        else:
            mr_point = risk.margin_ratio(portfolio.equity)
            if mr_point is not None:
                if eq_state.status == "provisional":
                    mr_low = (
                        risk.margin_ratio(eq_high)
                        if (eq_high is not None and eq_high > ZERO)
                        else (Decimal("Infinity") if (eq_high is not None and eq_high <= ZERO) else None)
                    )
                    mr_high = (
                        risk.margin_ratio(eq_low)
                        if (eq_low is not None and eq_low > ZERO)
                        else (Decimal("Infinity") if (eq_low is not None and eq_low <= ZERO) else None)
                    )
                    _evaluate_bounded_metric_in_tx(
                        session, trader=trader, rules=rules, metric="margin_ratio_pct",
                        low_value=mr_low, high_value=mr_high, point_value=mr_point,
                        at_ms=at_ms, historical=historical, estimated=estimated, context=context,
                    )
                else:
                    _evaluate_metric_in_tx(
                        session, trader=trader, rules=rules, metric="margin_ratio_pct", estimated=estimated,
                        scope_key="portfolio", value=mr_point, at_ms=at_ms, historical=historical,
                        context=context, evidence=context,
                    )
            lev_point = portfolio.leverage
            if lev_point is not None:
                if eq_state.status == "provisional":
                    lev_low = (
                        portfolio.notional / eq_high
                        if (eq_high is not None and eq_high > ZERO)
                        else (Decimal("Infinity") if (eq_high is not None and eq_high <= ZERO) else None)
                    )
                    lev_high = (
                        portfolio.notional / eq_low
                        if (eq_low is not None and eq_low > ZERO)
                        else (Decimal("Infinity") if (eq_low is not None and eq_low <= ZERO) else None)
                    )
                    _evaluate_bounded_metric_in_tx(
                        session, trader=trader, rules=rules, metric="nominal_leverage",
                        low_value=lev_low, high_value=lev_high, point_value=lev_point,
                        at_ms=at_ms, historical=historical, estimated=estimated, context=context,
                    )
                else:
                    _evaluate_metric_in_tx(
                        session, trader=trader, rules=rules, metric="nominal_leverage", estimated=estimated,
                        scope_key="portfolio", value=lev_point, at_ms=at_ms, historical=historical,
                        context=context, evidence=context,
                    )

    # Price-only metrics always run whenever positions + marks are fresh.
    conc_val = percentage(max(exposure.values(), default=ZERO), portfolio.notional)
    if conc_val is not None or not valued:
        _evaluate_metric_in_tx(
            session, trader=trader, rules=rules, metric="concentration_pct", estimated=estimated,
            scope_key="portfolio", value=conc_val or ZERO, at_ms=at_ms, historical=historical,
            context=context, evidence=context, round_start=closed_round if not valued else None,
        )
    for item in valued:
        row = item.row
        entry_notional = item.exposure.entry * item.exposure.quantity
        row.underwater_since_ms, row.profitable_since_ms, row.max_underwater_ms, recovered = (
            advance_underwater_state(
                underwater_since_ms=row.underwater_since_ms,
                profitable_since_ms=row.profitable_since_ms,
                max_underwater_ms=row.max_underwater_ms or 0,
                at_ms=at_ms,
                pnl=item.pnl,
                entry_notional=entry_notional,
                opened_at_ms=row.opened_at_ms,
            )
        )
        if item.pnl < ZERO:
            if row.underwater_since_ms is None:
                continue
            hours = Decimal(max(0, at_ms - row.underwater_since_ms)) / Decimal(3_600_000)
            if hours <= ZERO:
                continue
            _evaluate_metric_in_tx(
                session, trader=trader, rules=rules, metric="underwater_hold_hours", estimated=row.is_estimated,
                scope_key=f"pos:{row.symbol}:{row.position_side}", value=hours, at_ms=at_ms, historical=historical,
                context=alert_metrics(portfolio, risk, valued, row.symbol, row.position_side),
                evidence={"symbol": row.symbol, "side": row.position_side, "unrealized_pnl": d_str(item.pnl, 2),
                          "opened_at_ms": row.opened_at_ms, "underwater_since_ms": row.underwater_since_ms},
            )
        elif recovered:
            _evaluate_metric_in_tx(
                session, trader=trader, rules=rules, metric="underwater_hold_hours", estimated=row.is_estimated,
                scope_key=f"pos:{row.symbol}:{row.position_side}", value=ZERO, at_ms=at_ms, historical=historical,
                context=alert_metrics(portfolio, risk, valued, row.symbol, row.position_side),
                evidence={"symbol": row.symbol, "side": row.position_side, "unrealized_pnl": d_str(item.pnl, 2),
                          "opened_at_ms": row.opened_at_ms, "profitable_since_ms": row.profitable_since_ms},
            )


def ingest_transfers(
    session: Session,
    *,
    trader_id: str,
    facts: list[TransferFact],
    historical: bool = False,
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

        active_positions = list(session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader_id)).all())
        cur_margin = snapshot_equity(trader)
        initialize_round(session, trader, active_positions)
        transfers = load_round_transfers(session, trader)
        fact_ids = [f.source_id for f in ordered]
        seen_source_ids: set[str] = (
            set(
                session.scalars(
                    select(TransferRecord.source_id).where(
                        TransferRecord.trader_id == trader_id,
                        TransferRecord.source_id.in_(fact_ids),
                    )
                ).all()
            )
            if fact_ids
            else set()
        )

        pending = []
        for fact in ordered:
            if fact.source_id not in seen_source_ids:
                pending.append(fact)
                seen_source_ids.add(fact.source_id)
        # Include all backfilled cash flows when reversing the original snapshot.
        for fact in pending:
            transfers.append(TransferSummaryRow(
                fact.occurred_at_ms, fact.direction, fact.trans_type, fact.amount, None, True, fact.coin,
            ))
        # Detail and transfer polling can return the same flows in either order.
        if pending and not historical and trader.last_detail_poll_ms and trader.wallet_anchor is None:
            for fact in pending:
                if fact.coin == "USDT" and trader.sync_started_at_ms <= fact.occurred_at_ms <= trader.last_detail_poll_ms:
                    cur_margin += -fact.amount if fact.direction == "DEPOSIT" else fact.amount
            trader.estimated_balance = d_str(cur_margin, 2) or "0"
        capital = RoundCapital()
        previous_ms = None
        for fact in pending:
            inserted_count += 1
            is_hist = historical or fact.occurred_at_ms < trader.sync_started_at_ms
            closed = session.scalar(
                select(Position.id).where(
                    Position.trader_id == trader_id, Position.closed_at_ms > 0,
                    Position.opened_at_ms <= fact.occurred_at_ms,
                    Position.closed_at_ms > fact.occurred_at_ms,
                ).limit(1)
            )
            active = [p for p in active_positions if p.opened_at_ms <= fact.occurred_at_ms]
            in_pos = closed is not None or bool(active)
            estimated_pnl = any(p.is_estimated for p in active)
            fpnl: Decimal | None = sum((to_decimal(p.unrealized_pnl) for p in active), ZERO)
            if is_hist or closed is not None or (active and (estimated_pnl or not trader.position_show) and not fresh_replay):
                fpnl = None
                estimated_pnl = False
            prev_close = session.scalar(
                select(Position.closed_at_ms).where(
                    Position.trader_id == trader_id, Position.closed_at_ms > 0,
                    Position.closed_at_ms <= fact.occurred_at_ms,
                ).order_by(Position.closed_at_ms.desc()).limit(1)
            )
            mins_since_close = (fact.occurred_at_ms - prev_close) // 60_000 if prev_close is not None else None
            in_round = trader.current_round is not None and fact.occurred_at_ms >= trader.current_round.started_at_ms
            principal_before = None
            if in_round and fact.occurred_at_ms != previous_ms:
                capital = capital_for(trader, transfers, through=fact.occurred_at_ms - 1)
                previous_ms = fact.occurred_at_ms
            if in_round and fact.coin == "USDT" and fact.trans_type != "LEAD_INVEST":
                principal_before = capital.principal
                capital = capital.moved(fact.direction, fact.amount)
            ev_eval = evaluate_transfer_context(
                direction=fact.direction,
                trans_type=fact.trans_type,
                amount=fact.amount,
                principal_before=principal_before,
                floating_pnl=fpnl,
                in_position=in_pos,
                minutes_since_last_close=mins_since_close,
                underwater_deposit_rule=uw_rule,
            )

            feed_event_id: str | None = None
            if not is_hist:
                before, before_risk, _ = value_portfolio(session, trader)
                applied_cash = False
                cash_change = fact.amount if fact.direction == "DEPOSIT" else -fact.amount
                if (trader.last_detail_poll_ms or trader.last_position_poll_ms) and fact.coin == "USDT":
                    if trader.wallet_anchor is not None:
                        if trader.wallet_anchor_at_ms is not None and fact.occurred_at_ms > trader.wallet_anchor_at_ms:
                            cur_wallet = parse_strict_decimal(trader.wallet_balance)
                            if cur_wallet is None:
                                cur_wallet = to_decimal(trader.wallet_anchor)
                            trader.wallet_balance = d_str(cur_wallet + cash_change) or "0"
                            cur_margin += cash_change
                            trader.estimated_balance = d_str(cur_margin, 2) or "0"
                            applied_cash = True
                    else:
                        cur_margin += cash_change
                        trader.estimated_balance = d_str(cur_margin, 2) or "0"
                        applied_cash = True
                feed_event_id = f"evt:tr:{trader.portfolio_id}:{fact.source_id}"
                verb = "转入" if fact.direction == "DEPOSIT" else "转出"
                ratio_txt = (
                    f"占划转前本金 {d_str(ev_eval.principal_ratio_pct, 2)}%"
                    if ev_eval.principal_ratio_pct is not None else "已确认流水"
                )
                pnl_label = "推算持仓浮盈亏" if estimated_pnl else "当时持仓浮盈亏"
                fpnl_txt = f" · {pnl_label} {d_str(fpnl, 2)} USDT" if fpnl is not None else ""
                has_risk = Topic.RISK.value in ev_eval.matched_topics
                reason = ev_eval.risk_reason
                if reason and estimated_pnl:
                    reason = f"【推算】{reason}"
                context: dict[str, Any] = {}
                if in_round:
                    context.update(capital.fields())
                    if fpnl is not None and active and len(active) == len(active_positions):
                        context.update({
                            "before_leverage": d_str(before.leverage, 2),
                            "before_down_pct": d_str(before_risk.down_pct, 2),
                            "before_up_pct": d_str(before_risk.up_pct, 2),
                        })
                        prior_equity = cur_margin - cash_change
                        if applied_cash and prior_equity > ZERO and cur_margin > ZERO:
                            context["leverage_cash"] = d_str(before.notional / cur_margin - before.notional / prior_equity, 8)
                            context["before_leverage"] = d_str(before.notional / prior_equity, 2)
                        portfolio, risk, _ = value_portfolio(session, trader, capital=capital)
                        context.update(portfolio.fields())
                        context.update(risk.fields(portfolio.equity))
                        if portfolio.floating_pct is not None:
                            fpnl_txt = ""
                record_snapshot(
                    session, trader, fact.occurred_at_ms, fact.direction, fact.source_id,
                    {
                        **context, "estimated_balance": d_str(cur_margin),
                        "amount": d_str(fact.amount), "coin": fact.coin,
                    },
                    round_start=trader.current_round.started_at_ms if (in_round and trader.current_round) else None,
                )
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
                        "estimated_balance": d_str(cur_margin, 2),
                        **context,
                        "principal_before": d_str(principal_before, 2),
                        "principal_ratio_pct": d_str(ev_eval.principal_ratio_pct, 2),
                        "floating_pnl": d_str(fpnl, 2),
                        "floating_pnl_estimated": estimated_pnl,
                        "is_estimated": estimated_pnl,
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
                            observed_value=d_str(ev_eval.principal_ratio_pct, 2) or "0",
                            threshold_value=d_str(uw_rule.trigger_value, 2) or "0",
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
                        "amount": d_str(fact.amount) or "0",
                        "from_account": fact.from_account,
                        "to_account": fact.to_account,
                        "principal_before": d_str(principal_before),
                        "floating_pnl_at_time": d_str(fpnl, 2),
                        "in_position_flag": in_pos,
                        "context_tags_json": json.dumps(tags, ensure_ascii=False),
                        "rule_version": ev_eval.rule_version,
                        "feed_event_id": feed_event_id,
                    },
                    index_elements=["trader_id", "source_id"],
                )
            )
        if pending and trader.initial_sync_done:
            bounds = session.execute(select(Operation.symbol, Operation.started_at_ms, Operation.ended_at_ms).where(
                Operation.trader_id == trader_id, Operation.ended_at_ms >= pending[0].occurred_at_ms,
                Operation.started_at_ms < pending[-1].occurred_at_ms,
            ))
            split = {sym for sym, start, end in bounds if any(start < f.occurred_at_ms <= end for f in pending)}
            if split:
                replay_history(session, trader, split)
        if trader.current_round and any(f.occurred_at_ms <= (trader.current_round.estimated_at_ms or 0) for f in pending):
            refresh_transfer_principals(session, trader)
        if pending and trader.wallet_anchor is not None:
            recompute_wallet_balance(session, trader)
            sync_estimated_balance(session, trader)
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
    evidence: dict[str, Any] | None = None,
    rules: dict[str, HysteresisRule],
    context: dict[str, Any],
    round_start: int | None = None,
) -> str | None:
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
    if not historical:
        recovered = res.transition == "RECOVERED"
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
        snap_round = round_start if round_start is not None else (
            trader.current_round.started_at_ms if trader.current_round else None
        )
        record_snapshot(session, trader, at_ms, res.transition, feed_id, context, round_start=snap_round)
        if rule.metric == "underwater_hold_hours":
            title_text = (
                f"已恢复 · {rule.name}{scope_prefix}"
                if recovered
                else f"{rule.name}{scope_prefix} {val_txt}{rule.unit}"
            )
            if recovered:
                is_closed = bool(evidence and evidence.get("reason") == "closed")
                summary_text = (
                    "该仓已平仓，浮亏扛单告警已复位"
                    if is_closed
                    else "已摆脱浮亏，连续浮亏计时已清零复位"
                )
            else:
                summary_text = (
                    f"当前连续浮亏 {val_txt}{rule.unit}，已越过触发线 {trig_txt}{rule.unit}"
                    "（浮盈 ≥0.5%、持续翻红 30 分钟或平仓后复位）"
                )
        else:
            summary_prefix = "当前持仓浮亏占本金" if rule.metric == "open_position_loss_pct" else "当前"
            title_text = ("已恢复 · " if recovered else "") + f"{rule.name}{scope_prefix} {val_txt}{rule.unit}"
            summary_text = (
                f"{summary_prefix} {val_txt}{rule.unit}，已回到恢复线 {rec_txt}{rule.unit} 以内"
                if recovered
                else f"{summary_prefix} {val_txt}{rule.unit}，已越过触发线 {trig_txt}{rule.unit}（恢复线 {rec_txt}{rule.unit}）"
            )
        publish_event_in_tx(
            session,
            trader=trader,
            event_id=feed_id,
            primary_topic=Topic.RISK.value,
            matched_topics=[Topic.RISK.value],
            action="RISK_RECOVERED" if recovered else EventAction.RISK_BREACH.value,
            symbol=ev_symbol,
            position_side=ev_side,
            title=title_text,
            summary=summary_text,
            occurred_at_ms=at_ms,
            has_risk=not recovered,
            risk_reason=None if recovered else f"{rule.name}{scope_prefix} {val_txt}{rule.unit} ≥ {trig_txt}{rule.unit} · 规则 v{rule.version}",
            rule_version=rule.version,
            payload={
                "metric": rule.metric,
                "is_estimated": estimated,
                "value": val_txt,
                "trigger": trig_txt,
                "recover": rec_txt,
                "unit": rule.unit,
                "scope_key": scope_key,
                **context,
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


def ingest_copyist_snapshot(
    session: Session,
    *,
    trader_id: str,
    captured_at_ms: int,
    rows: list[dict[str, Any]],
    is_complete: bool,
) -> bool:
    """Diff copyist lifecycle ONLY when snapshot pagination is complete."""
    if not is_complete:
        return False
    with immediate_transaction(session):
        trader = session.get(Trader, trader_id)
        if trader is None:
            return False
        if trader.copier_observation_start_ms is None:
            trader.copier_observation_start_ms = captured_at_ms

        existing_by_cpid = {
            life.copy_portfolio_id: life
            for life in session.scalars(
                select(CopyistLifecycle).where(CopyistLifecycle.trader_id == trader_id)
            ).all()
        }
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

            life = existing_by_cpid.get(cpid)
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
        for cpid, life in existing_by_cpid.items():
            if life.status == "active" and cpid not in seen_ids:
                life.status = "exited"
                life.exited_at_ms = captured_at_ms
    return True
