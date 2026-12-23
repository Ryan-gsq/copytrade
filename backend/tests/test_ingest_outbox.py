from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.feed import _live_portfolio_payload
from app.config import Settings
from app.db import now_ms
from app.domain.formatter import format_telegram_message, format_webpush_payload
from app.domain.types import PositionSnapshotItem, TransferFact
from app.models import (
    FeedEvent,
    MaintenanceSchedule,
    NotificationTarget,
    OrderRecord,
    OutboxTask,
    Position,
    RiskHistory,
    RiskRule,
    RiskState,
    Trader,
    TransferRecord,
)
from app.ports.channel import DeliveryResult, PermanentDeliveryError, TransientDeliveryError
from app.queries.traders import get_transfers_with_context, list_trader_summaries
from app.services.ingest import ingest_position_snapshot, ingest_transfers
from app.services.outbox import OutboxDispatcher
from app.services.presenter import feed_event_to_out, portfolio_positions


class _FakeAdapter:
    def __init__(self, channel: str, mode: str = "ok") -> None:
        self.channel = channel
        self.mode = mode
        self.sent: list[str] = []

    async def send(self, **kwargs: object) -> DeliveryResult:
        if self.mode == "transient":
            raise TransientDeliveryError("temp error")
        if self.mode == "gone":
            raise PermanentDeliveryError("gone", disable_target=True)
        self.sent.append(str(kwargs["event_id"]))
        return DeliveryResult(receipt=f"{self.channel}:ok")


def _setup_trader_and_targets(sf: sessionmaker[Session]) -> str:
    tid = "binance:2001"
    with sf() as s:
        s.add(
            Trader(
                id=tid,
                portfolio_id="2001",
                nickname="林舟",
                margin_balance="10000",
                sync_started_at_ms=10_000,
                initial_sync_done=True,
                created_at_ms=10_000,
            )
        )
        s.add_all(
            [
                NotificationTarget(
                    id="tgt-tg",
                    channel="telegram",
                    label="Telegram 私聊",
                    destination="12345",
                    default_position=True,
                    default_funds=True,
                    default_risk=True,
                    created_at_ms=1000,
                ),
                NotificationTarget(
                    id="tgt-pwa",
                    channel="webpush",
                    label="iPhone PWA",
                    destination="https://push.example/sub1",
                    default_position=True,
                    default_funds=True,
                    default_risk=True,
                    created_at_ms=1000,
                ),
            ]
        )
        s.commit()
    return tid


def test_event_decimals_are_bounded_without_rounding_position_data(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    price = Decimal("148.6900722166666666666666666")
    with session_factory() as s:
        for ts, qty in enumerate(("0.12345678", "2.43215", "1.123454", "-1.567891", "0"), start=12_000):
            ingest_position_snapshot(
                s, trader_id=tid, one_way_symbols={"ANTUSDT"}, at_ms=ts,
                items=[PositionSnapshotItem("ANTUSDT", "BOTH", Decimal(qty), price, Decimal("149.87654321"))],
            )
        events = list(s.scalars(select(FeedEvent).order_by(FeedEvent.seq)))
        assert [ev.action for ev in events] == ["OPEN", "ADD", "REDUCE", "CLOSE", "OPEN", "CLOSE"]
        assert "均价 148.6901" in events[0].summary
        assert "2.4322" in events[1].summary
        assert "参考价 149.8765" in events[-1].summary
        for event in events:
            assert not re.search(r"\.\d{5,}", event.summary)
        assert json.loads(events[0].payload_json)["avg_price"] == str(price)

        # Old summaries and queued notifications predate display rounding.
        old = events[0]
        old.summary = "0 -> 0.12345678 · 均价 148.6900722166666666666 · 全仓预估强平 0.00001234"
        expected = "0 -> 0.1235 · 均价 148.6901 · 全仓预估强平 <0.0001"
        assert feed_event_to_out(old, []).summary == expected
        telegram = format_telegram_message(
            event_id=old.id,
            trader_name=old.trader_name,
            title=old.title,
            summary=old.summary,
            primary_topic="position",
            has_risk=False,
            risk_reason=None,
            payload={"symbol": old.symbol, "qty_before": "0", "qty_after": "0.12345678"},
        )
        assert expected in telegram and "0.12345678" not in telegram
        assert (
            json.loads(
                format_webpush_payload(
                    event_id=old.id,
                    trader_id=tid,
                    trader_name=old.trader_name,
                    title=old.title,
                    summary=old.summary,
                    primary_topic="position",
                    has_risk=False,
                    risk_reason=None,
                )
            )["body"]
            == expected
        )


def test_equity_and_open_notional_use_margin_balance_once(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        s.add(MaintenanceSchedule(
            symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=now_ms(),
        ))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=12_000,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(50000), Decimal(51000))],
        )
        trader = s.get(Trader, tid)
        assert trader is not None and trader.estimated_balance == "10000"
        event = s.scalar(select(FeedEvent).where(FeedEvent.action == "OPEN"))
        assert event is not None
        payload = json.loads(event.payload_json)
        assert payload["entry_notional_pct"] == "500"
        assert payload["account_pnl_pct"] == "10"
        assert "500%" in event.summary
        assert payload["liquidation_price"] == "41206.0301507538"
        assert payload["liquidation_distance_pct"] == "19.2"
        risk = s.scalar(select(FeedEvent).where(FeedEvent.action == "RISK_BREACH"))
        assert risk is not None
        assert "BTCUSDT" in risk.summary and "全仓预估强平" in risk.summary
        # Non-loss risk metrics (e.g. nominal_leverage) must NOT use the open-position loss prefix
        assert risk.summary.startswith("当前 5.1x，已越过触发线")
        assert "当前持仓浮亏占本金" not in risk.summary
        telegram = format_telegram_message(
            event_id=event.id,
            trader_name=event.trader_name,
            title=event.title,
            summary=event.summary,
            primary_topic=event.primary_topic,
            has_risk=False,
            risk_reason=None,
            payload=payload,
        )
        push = json.loads(
            format_webpush_payload(
                event_id=event.id,
                trader_id=tid,
                trader_name=event.trader_name,
                title=event.title,
                summary=event.summary,
                primary_topic=event.primary_topic,
                has_risk=False,
                risk_reason=None,
            )
        )
        for body in (telegram, push["body"]):
            assert "500%" in body and "19.2%" in body and "盈亏占本金 10%" in body
        portfolio, _, live = portfolio_positions(s, trader, {"BTCUSDT": "52000"})
        assert portfolio.estimated_balance == "11000"
        assert live[0].entry_notional_pct == "500"
        assert live[0].liquidation_price == payload["liquidation_price"]
        assert live[0].account_pnl_pct == "20"
        assert live[0].liquidation_distance_pct != payload["liquidation_distance_pct"]


def test_open_position_loss_alert_uses_current_unrealized_pnl(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id=tid,
            one_way_symbols=set(),
            at_ms=12_000,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(50000), Decimal(39000))],
        )
        breach = s.scalar(select(FeedEvent).where(FeedEvent.action == "RISK_BREACH"))
        assert breach is not None
        assert "当前持仓浮亏占本金 110%" in breach.summary
        assert "合计浮盈亏 -11000 U" in breach.summary
        assert breach.risk_reason is not None and "持仓浮亏占本金超限" in breach.risk_reason
        assert json.loads(breach.payload_json)["metric"] == "open_position_loss_pct"

        # Near-wipeout (equity <= 0 while still losing) must NOT emit a bogus RECOVERED
        trader = s.get(Trader, tid)
        assert trader is not None
        trader.margin_balance = "0"
        trader.estimated_balance = "0"
        s.commit()
        ingest_position_snapshot(
            s,
            trader_id=tid,
            one_way_symbols=set(),
            at_ms=12_500,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(50000), Decimal(39000))],
        )
        state_at_zero = s.scalar(
            select(RiskState).where(RiskState.trader_id == tid, RiskState.rule_id == "rule:open_position_loss_pct")
        )
        assert state_at_zero is not None and state_at_zero.triggered is True

        trader.margin_balance = "10000"
        trader.estimated_balance = "10000"
        s.commit()
        ingest_position_snapshot(
            s,
            trader_id=tid,
            one_way_symbols=set(),
            at_ms=13_000,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(50000), Decimal(49500))],
        )
        history = list(s.scalars(select(RiskHistory).order_by(RiskHistory.id)).all())
        assert history[-1].metric == "open_position_loss_pct"
        assert history[-1].transition == "RECOVERED"


def test_hidden_ghost_position_reconciles_on_closing_fill_or_confirmed_close(
    session_factory: sessionmaker[Session],
) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        s.add(MaintenanceSchedule(
            symbol="BTCUSDT", tiers_json='[["0","10000000","0.005","0"]]', fetched_at_ms=now_ms(),
        ))
        s.commit()
        # Case 1: imprecise baseline (60 SOXL) + closing fill (SELL 80) -> full replay trusts 0
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[
                PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("60"), Decimal("40"), Decimal("40"), is_estimated=True, opened_at_ms=10_000),
                PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("50000"), is_estimated=True, opened_at_ms=10_000),
            ],
            one_way_symbols={"SOXLUSDT", "BTCUSDT"},
            at_ms=11_000,
            historical=True,
            replay_orders=[],
            evaluate_risk=True,
        )
        closing_fill = {
            "id": 10,
            "symbol": "SOXLUSDT",
            "side": "SELL",
            "position_side": "BOTH",
            "executed_qty": "80",
            "avg_price": "41",
            "realized_pnl": "80",
            "order_update_time_ms": 12_000,
        }
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("50000"), is_estimated=True, opened_at_ms=10_000)],
            one_way_symbols={"BTCUSDT"},
            at_ms=12_000,
            historical=False,
            replay_orders=[closing_fill],
            evaluate_risk=True,
        )
        # Ghost SOXLUSDT is deleted, BTCUSDT keeps liquidation price and risk stays enabled
        remaining = list(s.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == tid)).all())
        assert [p.symbol for p in remaining] == ["BTCUSDT"]
        trader = s.get(Trader, tid)
        assert trader is not None
        _, _, valued = portfolio_positions(s, trader)
        assert valued[0].liquidation_price is not None

        # Case 2: confirmed Position heals a missing active row even with no new fill
        s.add(
            Position(
                source="binance",
                trader_id=tid,
                lifecycle_id="bn:btc-closed:0",
                symbol="BTCUSDT",
                position_side="LONG",
                opened_at_ms=10_000,
                closed_at_ms=13_000,
            )
        )
        s.commit()
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[],
            one_way_symbols=set(),
            at_ms=13_500,
            historical=False,
            replay_orders=[closing_fill],
            evaluate_risk=True,
        )
        assert s.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == tid)).all() == []


def test_historical_entry_locks_estimated_principal(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=12_000, historical=True,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(50000), Decimal(51000))],
        )
        trader = s.get(Trader, tid)
        assert trader
        portfolio, _, positions = portfolio_positions(s, trader, {"BTCUSDT": "52000"})
        assert portfolio.principal_estimated and positions[0].entry_notional_pct == "555.56"
        assert positions[0].liquidation_price is None
        assert positions[0].liquidation_reason == "缺少维持保证金档位"


def test_capital_after_add_deposit_stop_withdraw_and_reopen(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)

    def poll(ts: int, qty: int, entry: int, mark: int) -> None:
        with session_factory() as session:
            ingest_position_snapshot(
                session, trader_id=tid, one_way_symbols=set(), at_ms=ts,
                items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(qty), Decimal(entry), Decimal(mark))],
            )

    poll(11_000, 1, 10000, 10000)
    poll(12_000, 2, 9000, 8000)
    with session_factory() as s:
        deposit = TransferFact("cash", 12_500, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(5000))
        assert ingest_transfers(s, trader_id=tid, facts=[deposit, deposit]) == 1
        transfer = get_transfers_with_context(s, tid).items[0]
        assert transfer.principal_before == "10000" and transfer.principal_ratio_pct == "50"
        funds = s.scalars(select(FeedEvent).where(FeedEvent.action == "DEPOSIT")).one()
        assert "占划转前本金 50%" in funds.summary and "本轮本金 15000 U" in funds.summary
    poll(13_000, 3, 8500, 7500)
    poll(14_000, 1, 8500, 7500)
    with session_factory() as s:
        withdraw = TransferFact("draw", 14_500, "WITHDRAW", "LEAD_WITHDRAW", "USDT", Decimal(2000))
        ingest_transfers(s, trader_id=tid, facts=[withdraw])
        first, added = s.scalars(select(FeedEvent).where(FeedEvent.action == "ADD").order_by(FeedEvent.seq))
        payload = json.loads(added.payload_json)
        assert first.merge_count == added.merge_count == 1
        assert json.loads(first.payload_json)["change_notional_pct"] == "80"
        assert payload["change_notional"] == "7500" and payload["change_notional_pct"] == "50"
        assert payload["entry_notional_pct"] == "170" and payload["floating_pnl_pct"] == "-20"
        assert payload["round_principal"] == "15000" and payload["round_withdrawals"] == "0"
        snapshot = list_trader_summaries(s)[0]
        assert snapshot.round_principal == "15000" and snapshot.round_withdrawals == "2000"
        assert snapshot.estimated_balance == "10000" and snapshot.floating_pnl == "-1000"
        assert snapshot.round_realized_pnl == "-2000" and snapshot.round_pnl_pct == "-20"
        assert snapshot.floating_pnl_pct == "-6.67"
        assert "本轮本金 15000 U" in added.summary and "占本金 50%" in added.summary
    live = _live_portfolio_payload(session_factory, tid, {"BTCUSDT": "7000"})
    assert live and live["round_principal"] == "15000"
    assert live["round_pnl"] == "-3500" and live["round_realized_pnl"] == "-2000"
    assert live["positions"][0]["entry_notional_pct"] == "56.67"
    assert live["floating_pnl_pct"] == live["positions"][0]["account_pnl_pct"] == "-10"
    poll(36_000, 0, 0, 0)
    with session_factory() as s:
        close = s.scalars(select(FeedEvent).where(FeedEvent.action == "CLOSE")).one()
        assert json.loads(close.payload_json)["round_pnl_pct"] == "-20"
        assert list_trader_summaries(s)[0].round_principal is None
    poll(37_000, 1, 7500, 7500)
    with session_factory() as s:
        reopened = list_trader_summaries(s)[0]
        assert reopened.round_initial == "10000" and reopened.round_deposits == "0"
        assert reopened.round_withdrawals == "0" and reopened.round_pnl == "0"


def test_recover_overlapping_legs_and_late_cash_flow_history(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        s.add(Position(
            source="binance",
            trader_id=tid, lifecycle_id="closed", symbol="A", position_side="LONG",
            opened_at_ms=1000, closed_at_ms=4000, realized_pnl="-800",
        ))
        s.add(OrderRecord(
            trader_id=tid, source_id="sell", symbol="A", side="SELL",
            order_time_ms=3800, order_update_time_ms=4000, realized_pnl="-800",
        ))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=12_000, historical=True,
            items=[PositionSnapshotItem("B", "LONG", Decimal(1), Decimal(5000), Decimal(3800), opened_at_ms=3000)],
        )
        ingest_transfers(s, trader_id=tid, historical=True, facts=[
            TransferFact("rescue", 2000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(3000)),
            TransferFact("cashout", 6000, "WITHDRAW", "LEAD_WITHDRAW", "USDT", Decimal(1000)),
            TransferFact("initial", 500, "DEPOSIT", "LEAD_INVEST", "USDT", Decimal(10000)),
        ])
        snapshot = list_trader_summaries(s)[0]
        assert snapshot.principal_estimated and snapshot.round_initial == "10000"
        assert snapshot.round_principal == "13000" and snapshot.round_realized_pnl == "-800"
        assert snapshot.round_pnl == "-2000" and snapshot.round_pnl_pct == "-15.38"
        transfers = {tr.source_id: tr for tr in get_transfers_with_context(s, tid).items}
        assert transfers["rescue"].principal_before == "10000"
        assert transfers["cashout"].principal_before == "13000"
        assert transfers["initial"].principal_before is None
        assert not list(s.scalars(select(FeedEvent)))


def test_margin_warning_uses_same_snapshot_as_live_and_push(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    ts = now_ms()
    with session_factory() as s:
        rule = s.get(RiskRule, "rule:margin_ratio_pct")
        assert rule and not rule.enabled
        rule.enabled = True
        s.add(MaintenanceSchedule(symbol="A", tiers_json='[["0","1000000","0.1","0"]]', fetched_at_ms=ts))
        s.commit()
        for offset in (0, 1):
            ingest_position_snapshot(
                s, trader_id=tid, one_way_symbols=set(), at_ms=ts + offset,
                items=[PositionSnapshotItem("A", "LONG", Decimal(1), Decimal(80000), Decimal(80000))],
            )
        events = list(s.scalars(select(FeedEvent).where(FeedEvent.title.contains("接近预估强平线"))))
        assert len(events) == 1
        event = events[0]
        feed = feed_event_to_out(event, [])
        live = _live_portfolio_payload(session_factory, tid, {"A": "80000"})
        assert live
        for key in ("margin_ratio_pct", "round_principal", "liquidation_down_pct", "liquidation_buffer"):
            assert live[key] == feed.payload[key]
        args: dict[str, Any] = {
            "event_id": event.id, "trader_name": event.trader_name, "title": event.title, "summary": event.summary,
            "primary_topic": event.primary_topic, "has_risk": True, "risk_reason": event.risk_reason,
        }
        push = json.loads(format_webpush_payload(trader_id=tid, **args))
        telegram = format_telegram_message(payload=feed.payload, **args)
        assert push["body"] == feed.summary and feed.summary in telegram
        assert "强平缓冲 2000 U" in feed.summary and "组合齐跌 2.78%" in feed.summary
        assert "本轮本金 10000 U" in feed.summary and "80%" in feed.summary


def test_equity_moves_once_for_fills_and_new_transfers(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        trader = s.get(Trader, tid)
        assert trader
        trader.last_detail_poll_ms = 11_000
        trader.estimated_balance = trader.margin_balance
        s.commit()
        ingest_position_snapshot(s, trader_id=tid, items=[], one_way_symbols=set(), at_ms=12_000)
        position = PositionSnapshotItem("BTCUSDT", "SHORT", Decimal(1), Decimal(50000), Decimal(51000))
        for ts in [13_000, 14_000]:
            ingest_position_snapshot(s, trader_id=tid, items=[position], one_way_symbols=set(), at_ms=ts)
            assert trader.estimated_balance == "9000"
        facts = [
            TransferFact("old", 10_500, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(200)),
            TransferFact("new", 14_500, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(500)),
        ]
        for _ in range(2):
            ingest_transfers(s, trader_id=tid, facts=facts)
            assert trader.estimated_balance == "9500"
        _, _, positions = portfolio_positions(s, trader)
        assert positions[0].entry_notional_pct == "476.19"
        assert positions[0].account_pnl_pct == "-9.52"


def test_changes_keep_event_time_exposure_after_merge_and_reversal(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)

    def poll(ts: int, qty: int, entry: int, mark: int) -> None:
        with session_factory() as s:
            ingest_position_snapshot(
                s, trader_id=tid, one_way_symbols={"BTCUSDT"}, at_ms=ts,
                items=[PositionSnapshotItem("BTCUSDT", "BOTH", Decimal(qty), Decimal(entry), Decimal(mark))],
            )

    poll(11_000, 1, 10000, 10000)
    poll(12_000, 2, 11000, 12000)
    poll(13_000, 3, 12000, 14000)
    poll(14_000, 1, 12000, 14000)
    poll(15_000, -2, 14000, 14000)
    with session_factory() as s:
        events = list(s.scalars(select(FeedEvent).where(FeedEvent.primary_topic == "position").order_by(FeedEvent.seq)))
        assert [e.action for e in events] == ["OPEN", "ADD", "REDUCE", "CLOSE", "OPEN"]
        added, reduced, closed, reversed_pos = [json.loads(e.payload_json) for e in events[1:]]
        assert closed["qty_after"] == "0" and reversed_pos["qty_before"] == "0"
        assert added["change_notional"] == "26000"
        assert added["change_notional_pct"] == "260"
        assert added["entry_notional_pct"] == "360"
        assert reduced["entry_notional_pct"] == "120"
        assert reversed_pos["entry_notional_pct"] == "175"
        assert reversed_pos["change_notional"] == "28000"
        assert "260%" in events[1].summary and "360%" in events[1].summary


def test_initial_sync_quiet_and_merge_window_then_close(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    # Initial sync (historical=True) with 1 open position -> 0 realtime alerts
    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("90000"), Decimal("90000"))],
            one_way_symbols=set(),
            at_ms=10_000,
            historical=True,
        )
        assert s.scalars(select(FeedEvent)).all() == []

    # 10 consecutive adds within 15s (across separate sessions simulating restart)
    for i in range(1, 11):
        with session_factory() as s:
            ingest_position_snapshot(
                s,
                trader_id=tid,
                items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(str(1 + i)), Decimal("90000"), Decimal("91000"), unrealized_pnl=Decimal(str(i * 100)))],
                one_way_symbols=set(),
                at_ms=11_000 + i * 1000,
                historical=False,
            )

    with session_factory() as s:
        assert s.scalars(select(FeedEvent)).one().merge_count == 10

    # Closing keeps the existing aggregated event.
    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[],
            one_way_symbols=set(),
            at_ms=22_000,
            historical=False,
        )
        events = list(s.scalars(select(FeedEvent).order_by(FeedEvent.seq.asc())).all())
        assert [e.action for e in events] == ["ADD", "CLOSE", "RISK_RECOVERED"]
        assert events[0].merge_count == 10
        # Archived to closed_positions with MFE preserved
        closed = list(s.scalars(select(Position).where(Position.closed_at_ms > 0)).all())
        assert len(closed) == 1
        assert closed[0].mfe_pnl is not None and Decimal(closed[0].mfe_pnl) == Decimal("1000")

    # Reopen BTCUSDT LONG -> fresh lifecycle & reset MFE/MAE
    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.5"), Decimal("92000"), Decimal("92000"))],
            one_way_symbols=set(),
            at_ms=30_000,
            historical=False,
        )
        pos = s.scalar(select(Position).where(Position.closed_at_ms == 0, Position.symbol == "BTCUSDT"))
        assert pos is not None and Decimal(pos.mfe_pnl) == Decimal("0")


def test_first_add_published_immediately(session_factory: sessionmaker[Session]) -> None:
    tid = _setup_trader_and_targets(session_factory)
    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOLUSDT", "LONG", Decimal("10"), Decimal("200"), Decimal("200"))],
            one_way_symbols=set(),
            at_ms=10_000,
            historical=True,
        )
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOLUSDT", "LONG", Decimal("15"), Decimal("200"), Decimal("205"))],
            one_way_symbols=set(),
            at_ms=12_000,
            historical=False,
        )
        evs = list(s.scalars(select(FeedEvent)).all())
        assert len(evs) == 1 and evs[0].action == "ADD"


@pytest.mark.asyncio
async def test_transfer_dedup_and_partial_channel_failure(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    tid = _setup_trader_and_targets(session_factory)
    fact = TransferFact(
        source_id="tx-dup-1",
        occurred_at_ms=20_000,
        direction="DEPOSIT",
        trans_type="LEAD_DEPOSIT",
        coin="USDT",
        amount=Decimal("2000"),
    )
    # Historical transfer before sync_started_at_ms -> recorded in ledger, 0 events
    hist_fact = TransferFact(
        source_id="tx-old-1",
        occurred_at_ms=5_000,
        direction="DEPOSIT",
        trans_type="LEAD_INVEST",
        coin="USDT",
        amount=Decimal("10000"),
    )
    with session_factory() as s:
        ingest_transfers(s, trader_id=tid, facts=[hist_fact], historical=False)
        assert len(s.scalars(select(TransferRecord)).all()) == 1
        assert len(s.scalars(select(FeedEvent)).all()) == 0

        ingest_position_snapshot(
            s, trader_id=tid, at_ms=12_000, one_way_symbols=set(), emit_events=False,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal(1), Decimal(10000), Decimal(9280))],
        )
        # Realtime transfer replayed twice -> 1 transfer, 1 event, 2 outbox tasks (TG + PWA)
        ingest_transfers(s, trader_id=tid, facts=[fact, fact])
        ingest_transfers(s, trader_id=tid, facts=[fact])
        assert len(s.scalars(select(TransferRecord)).all()) == 2
        evs = list(s.scalars(select(FeedEvent)).all())
        assert len(evs) == 1
        assert evs[0].has_risk is True
        tasks = list(s.scalars(select(OutboxTask)).all())
        assert len(tasks) == 2

    tg = _FakeAdapter("telegram", mode="transient")
    pwa = _FakeAdapter("webpush", mode="ok")
    disp = OutboxDispatcher(session_factory, tmp_settings, {"telegram": tg, "webpush": pwa})
    assert await disp.dispatch_one()
    assert await disp.dispatch_one()

    with session_factory() as s:
        tg_task = s.scalar(select(OutboxTask).where(OutboxTask.channel == "telegram"))
        pwa_task = s.scalar(select(OutboxTask).where(OutboxTask.channel == "webpush"))
        assert tg_task is not None and tg_task.status == "pending" and tg_task.attempts == 1
        assert pwa_task is not None and pwa_task.status == "sent"


@pytest.mark.asyncio
async def test_webpush_gone_disables_device(session_factory: sessionmaker[Session], tmp_settings: Settings) -> None:
    tid = _setup_trader_and_targets(session_factory)
    fact = TransferFact("tx-gone", 25_000, "WITHDRAW", "LEAD_WITHDRAW", "USDT", Decimal("100"))
    with session_factory() as s:
        ingest_transfers(s, trader_id=tid, facts=[fact])
    disp = OutboxDispatcher(
        session_factory,
        tmp_settings,
        {"telegram": _FakeAdapter("telegram"), "webpush": _FakeAdapter("webpush", mode="gone")},
    )
    while await disp.dispatch_one():
        pass
    with session_factory() as s:
        pwa = s.get(NotificationTarget, "tgt-pwa")
        assert pwa is not None and pwa.enabled is False


def test_underwater_hold_hours_and_reset(session_factory: sessionmaker[Session]) -> None:
    from app.models import Position, RiskHistory, RiskRule

    tid = _setup_trader_and_targets(session_factory)
    t0 = 1_700_000_000_000
    minute = 60_000
    hour = 3_600_000
    with session_factory() as s:
        rule = s.get(RiskRule, "rule:underwater_hold_hours")
        assert rule is not None
        rule.enabled = True
        rule.trigger_value = "24"
        s.commit()

        # Opened underwater for 10h -> no trigger
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("45"), unrealized_pnl=Decimal("-50"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 10 * hour,
            emit_events=False,
        )
        assert len(s.scalars(select(RiskHistory)).all()) == 0

        # Still underwater at 30h -> triggers once
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("44"), unrealized_pnl=Decimal("-60"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 30 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED"]

        # Chopping right around breakeven (+0.02% <-> -0.02%) must NOT flap RECOVERED / TRIGGERED
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("50.01"), unrealized_pnl=Decimal("0.1"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 30 * hour + 2 * minute,
            emit_events=False,
        )
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("49.99"), unrealized_pnl=Decimal("-0.1"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 30 * hour + 4 * minute,
            emit_events=False,
        )
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("50.02"), unrealized_pnl=Decimal("0.2"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 30 * hour + 6 * minute,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED"]

        # Clears profit buffer (+4% >= +0.5%) at 31h -> auto resets to RECOVERED and clears underwater_since_ms
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("52"), unrealized_pnl=Decimal("20"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 31 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED", "RECOVERED"]
        pos = s.scalars(select(Position).where(Position.trader_id == tid, Position.closed_at_ms == 0)).one()
        assert pos.underwater_since_ms is None

        # Dipping back underwater at 32h restarts timer from 0h (does NOT jump back to 32h total hold age)
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("49.5"), unrealized_pnl=Decimal("-5"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 32 * hour,
            emit_events=False,
        )
        # 23h into the new underwater episode (55h since open) -> still under 24h threshold
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("49"), unrealized_pnl=Decimal("-10"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 55 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED", "RECOVERED"]

        # 24h into the new underwater episode (56h since open) -> triggers cleanly again
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("SOXLUSDT", "LONG", Decimal("10"), Decimal("50"), Decimal("48.5"), unrealized_pnl=Decimal("-15"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 56 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED", "RECOVERED", "TRIGGERED"]
        assert hist[-1].observed_value == "24"

        # Closing the triggered position resets immediately with close summary
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[],
            one_way_symbols=set(),
            at_ms=t0 + 57 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED", "RECOVERED", "TRIGGERED", "RECOVERED"]
        close_ev = s.scalar(select(FeedEvent).where(FeedEvent.id == hist[-1].feed_event_id))
        assert close_ev is not None and "该仓已平仓" in close_ev.summary


def test_underwater_hold_sustained_green_and_green_open(session_factory: sessionmaker[Session]) -> None:
    from app.models import FeedEvent, RiskHistory, RiskRule

    tid = _setup_trader_and_targets(session_factory)
    t0 = 1_700_000_000_000
    minute = 60_000
    hour = 3_600_000
    with session_factory() as s:
        rule = s.get(RiskRule, "rule:underwater_hold_hours")
        assert rule is not None
        rule.enabled = True
        rule.trigger_value = "24"
        s.commit()

        # Position opened in profit, stays green for 30h, then goes underwater -> must NOT immediately trigger
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("2050"), unrealized_pnl=Decimal("50"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + hour,
            emit_events=False,
        )
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("1990"), unrealized_pnl=Decimal("-10"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 30 * hour,
            emit_events=False,
        )
        assert list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all()) == []

        # After 24h continuously underwater (t0 + 54h) -> triggers
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("1980"), unrealized_pnl=Decimal("-20"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 54 * hour,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED"]

        # Turns slightly green (+0.1%, below +0.5%) for 15m -> NOT recovered yet
        t_green = t0 + 55 * hour
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("2002"), unrealized_pnl=Decimal("2"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t_green,
            emit_events=False,
        )
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("2002"), unrealized_pnl=Decimal("2"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t_green + 15 * minute,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED"]

        # Holds +0.1% continuously for 30m -> recovers and resets underwater timer
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("1"), Decimal("2000"), Decimal("2002"), unrealized_pnl=Decimal("2"), opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t_green + 30 * minute,
            emit_events=False,
        )
        hist = list(s.scalars(select(RiskHistory).where(RiskHistory.metric == "underwater_hold_hours")).all())
        assert [h.transition for h in hist] == ["TRIGGERED", "RECOVERED"]
        ev = s.scalars(select(FeedEvent).where(FeedEvent.action == "RISK_RECOVERED")).one()
        assert "已摆脱浮亏" in ev.summary


def test_estimated_positions_skip_risk_and_same_side_reopen_resets(session_factory: sessionmaker[Session]) -> None:
    from app.models import RiskHistory, RiskRule, RiskState

    tid = _setup_trader_and_targets(session_factory)
    t0 = 1_700_000_000_000
    hour = 3_600_000
    with session_factory() as s:
        lev_rule = s.get(RiskRule, "rule:nominal_leverage")
        assert lev_rule is not None
        lev_rule.enabled = True
        lev_rule.trigger_value = "5"
        conc_rule = s.get(RiskRule, "rule:concentration_pct")
        assert conc_rule is not None
        conc_rule.enabled = True
        conc_rule.trigger_value = "80"
        conc_rule.recover_value = "50"
        s.commit()

        # P0-3: Estimated position (8x notional) must NOT fire confirmed risk alert
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("80000"), Decimal("80000"), is_estimated=True, opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 1000,
            emit_events=False,
        )
        assert s.scalars(select(RiskHistory)).all() == []

        # P1-5: Same-side close + reopen with newer opened_at_ms resets lifecycle & MFE/MAE
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.1"), Decimal("10000"), Decimal("20000"), is_estimated=False, opened_at_ms=t0)],
            one_way_symbols=set(),
            at_ms=t0 + 2000,
            emit_events=False,
        )
        pos1 = s.scalar(select(Position).where(Position.closed_at_ms == 0, Position.symbol == "BTCUSDT"))
        assert pos1 is not None and Decimal(pos1.mfe_pnl) == Decimal("1000")
        old_lc = pos1.lifecycle_id

        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.1"), Decimal("20000"), Decimal("19900"), is_estimated=False, opened_at_ms=t0 + 2 * hour)],
            one_way_symbols=set(),
            at_ms=t0 + 2 * hour + 1000,
            emit_events=False,
        )
        pos2 = s.scalar(select(Position).where(Position.closed_at_ms == 0, Position.symbol == "BTCUSDT"))
        assert pos2 is not None and pos2.lifecycle_id != old_lc and Decimal(pos2.mfe_pnl) == Decimal("0")

        # P2-9: Flat snapshot recovers concentration_pct risk state
        ingest_position_snapshot(
            s,
            trader_id=tid,
            items=[],
            one_way_symbols=set(),
            at_ms=t0 + 3 * hour,
            emit_events=False,
        )
        c_state = s.scalar(select(RiskState).where(RiskState.trader_id == tid, RiskState.rule_id == "rule:concentration_pct"))
        assert c_state is not None and c_state.triggered is False


@pytest.mark.asyncio
async def test_merge_revises_inflight_message_and_ignores_expired_lease(
    session_factory: sessionmaker[Session], tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from app.adapters.telegram import TelegramAdapter
    from app.api.feed import _fetch_feed_batch

    tid = _setup_trader_and_targets(session_factory)
    dispatcher = OutboxDispatcher(session_factory, tmp_settings, {"telegram": TelegramAdapter("test-token")})

    def change(qty: int, initial: bool = False) -> None:
        with session_factory() as s:
            ingest_position_snapshot(
                s, trader_id=tid, at_ms=11000 + qty * 1000, historical=initial, one_way_symbols=set(),
                items=[PositionSnapshotItem("SOLUSDT", "LONG", Decimal(qty), Decimal(200), Decimal(200))],
            )

    with session_factory() as s:
        s.delete(s.get_one(NotificationTarget, "tgt-pwa"))
        s.commit()
    change(1, initial=True)
    change(2)
    first = dispatcher.claim_next().task
    assert first
    with session_factory() as s:
        cursor = s.scalars(select(FeedEvent.seq)).one()
    change(3)
    edits = _fetch_feed_batch(session_factory, cursor)
    assert len(edits) == 1 and edits[0][0] > cursor
    event = json.loads(edits[0][1])
    assert event["id"] == first.event_id and event["merge_count"] == 2
    dispatcher._finish_success(first, "tg:msg:123")
    expired = dispatcher.claim_next().task
    assert expired and expired.config["edit_message_id"] == "123"
    current = dispatcher.claim_next(current_ms=expired.lease_expires_at_ms).task
    assert current
    dispatcher._finish_failure(expired, "superseded", permanent=True, disable_target=True)
    dispatcher._finish_success(expired, "tg:msg:456")
    with session_factory() as s:
        task = s.scalars(select(OutboxTask)).one()
        assert task.status == "leased" and task.receipt == "tg:msg:123"
        assert s.get_one(NotificationTarget, "tgt-tg").enabled
    dispatcher._finish_success(current, "tg:msg:123")
    change(4)
    sent = []

    async def post(client: httpx.AsyncClient, url: str, *, json: dict[str, Any]) -> httpx.Response:
        assert url.endswith("/editMessageText") and json["message_id"] == 123
        sent.append(json["text"])
        return httpx.Response(400, text="Bad Request: message is not modified")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await dispatcher.dispatch_one()
    assert len(sent) == 1 and "合并 3 笔" in sent[0]
    assert not await dispatcher.dispatch_one()
    with session_factory() as s:
        task = s.scalars(select(OutboxTask)).one()
        assert task.status == "sent" and task.receipt == "tg:msg:123"
        latest = s.scalars(select(FeedEvent)).one()
        push = json.loads(format_webpush_payload(
            event_id=latest.id, trader_id=tid, trader_name=latest.trader_name, title=latest.title,
            summary=latest.summary, primary_topic=latest.primary_topic, has_risk=False, risk_reason=None,
        ))
        assert push["tag"] == f"ct-{first.event_id}" and push["body"] == latest.summary

    # Telegram edit fallback when original message can no longer be edited (>48h or deleted)
    calls: list[str] = []

    async def post_fallback(client: httpx.AsyncClient, url: str, *, json: dict[str, Any]) -> httpx.Response:
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/editMessageText"):
            return httpx.Response(400, text="Bad Request: message can't be edited")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 789}})

    monkeypatch.setattr(httpx.AsyncClient, "post", post_fallback)
    res = await TelegramAdapter("test-token").send(
        destination="100", config={"edit_message_id": "123"}, event_id="e1", trader_id=tid,
        trader_name="n", title="t", summary="s", primary_topic="position", has_risk=False,
        risk_reason=None, payload={"merge_count": 2, "merge_window_seconds": None}, base_url="",
    )
    assert calls == ["editMessageText", "sendMessage"] and res.receipt == "tg:msg:789"
