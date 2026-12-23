from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.domain.types import PositionSnapshotItem, TransferFact
from app.models import AccountSnapshot, FeedEvent, Operation, OrderRecord, Position, Trader, TradingRound
from app.services.ingest import ingest_position_snapshot, ingest_transfers, replay_history, update_close_event
from app.services.ledger import position_status, rebuild_operations, reconcile_report

TID = "binance:723"
BASE = f"/api/traders/{TID}"


def trader_in(session: Session) -> Trader:
    trader = Trader(id=TID, portfolio_id="723", nickname="测试", margin_balance="10000",
                    sync_started_at_ms=1000, initial_sync_done=True, created_at_ms=1000)
    session.add(trader)
    session.commit()
    return trader


def fill(at: int, qty: int, price: int, pnl: str = "0", symbol: str = "BTCUSDT", kind: str = "LIMIT") -> OrderRecord:
    return OrderRecord(
        trader_id=TID, source_id=f"{symbol}-{at}", symbol=symbol, side="BUY" if qty > 0 else "SELL",
        order_type=kind, position_side="BOTH", executed_qty=str(abs(qty)), avg_price=str(price),
        realized_pnl=pnl, quote_value=str(abs(qty) * price), order_time_ms=at, order_update_time_ms=at,
    )


def poll(session: Session, at: int, qty: int, price: int = 100) -> None:
    session.commit()
    ingest_position_snapshot(
        session, trader_id=TID, at_ms=at, one_way_symbols={"BTCUSDT"},
        items=[PositionSnapshotItem("BTCUSDT", "BOTH", Decimal(qty), Decimal(price), Decimal(price))] if qty else [],
    )


def report() -> dict[str, Any]:
    return {"positionId": "abc", "opened": 2000, "closed": 3000, "symbol": "BTCUSDT", "side": "LONG",
            "closingPnl": "-21.5", "status": "All Closed", "closedVolume": "2", "avgCost": "100"}


def test_order_only_replay_and_filtered_pages(authed_client: TestClient, session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader = trader_in(s)
        s.add_all([
            fill(2000, 1, 100), fill(3000, 1, 110), fill(3500, 2, 50, symbol="ETHUSDT"),
            fill(302999, 3, 90, kind="MARKET"), fill(303000, 1, 80), fill(305000, 1, 70),
            fill(306000, -7, 80, "-70"), fill(307000, -2, 60, "20", symbol="ETHUSDT"),
            fill(500, -2, 70, "-123", symbol="XRPUSDT"),
        ])
        s.commit()
        ingest_transfers(s, trader_id=TID, historical=True, facts=[
            TransferFact("deposit", 304000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(30)),
        ])
        rebuild_operations(s, trader)
        s.commit()
        assert s.scalar(select(func.count(Position.id))) == 2
        assert s.scalar(select(func.count(TradingRound.started_at_ms))) == 1
        assert s.scalar(select(func.count(FeedEvent.seq))) == 0
    page = authed_client.get(BASE + "/ledger?timeline=false&symbol=btcusdt&side=BUY&page_size=1&page=3").json()
    assert page["total"] == 4 and page["unmatched"] == 0
    trade = page["items"][0]["trade"]
    assert trade["avg_price"] == "95" and trade["quote_value"] == "380"
    assert trade["qty_before"] == "1" and trade["qty_after"] == "5"
    assert [o["order_type"] for o in page["items"][0]["fills"]] == ["LIMIT", "MARKET"]
    assert authed_client.get(BASE + "/ledger?timeline=false").json()["unmatched"] == 1
    unmatched = authed_client.get(BASE + "/orders?unmatched=true").json()
    assert unmatched["total"] == 1 and not unmatched["items"][0]["matched"]
    assert unmatched["items"][0]["symbol"] == "XRPUSDT"
    cycles = authed_client.get(BASE + "/rounds").json()
    assert cycles[0]["positions"] == 2 and cycles[0]["pnl_pct"] is None
    assert cycles[0]["round_deposits"] == "30" and cycles[0]["round_principal"] is None
    assert authed_client.get(BASE + "/ledger?cycle=2000").json()["total"] == 8
    assert authed_client.get(BASE + "/closed-positions?cycle=2000&page_size=1").json()["total"] == 2
    assert authed_client.get(BASE + "/closed-positions?cycle=3000").json()["total"] == 0
    assert authed_client.get(BASE + "/ledger?page=0").status_code == 422
    authed_client.cookies.clear()
    for endpoint in ("/ledger", "/rounds", "/snapshots?cycle=2000", "/closed-positions"):
        assert authed_client.get(BASE + endpoint).status_code == 401


def test_flip_conserves_fills_and_delayed_report_revises_close(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader = trader_in(s)
        s.add(fill(2000, 2, 100))
        poll(s, 2100, 2)
        original = s.scalars(select(Position)).one()
        identity = original.lifecycle_id
        assert position_status(original) == "OPEN"
        flip = fill(3000, -5, 90, "-20")
        s.add(flip)
        poll(s, 3100, -3, 90)
        assert position_status(original) == "CLOSED"
        close = s.scalars(select(FeedEvent).where(FeedEvent.action == "CLOSE")).one()
        seq = close.seq
        prior_id = close.id
        row, changed = reconcile_report(s, TID, report())
        assert changed and row is original and row.lifecycle_id == identity
        replay_history(s, trader)
        update_close_event(s, trader, row)
        assert close.seq > seq and close.id == prior_id
        assert json.loads(close.payload_json)["difference"] == "-1.5"
        assert position_status(row) == "DISCREPANCY"
        assert reconcile_report(s, TID, report()) == (row, False)
        assert reconcile_report(s, TID, {**report(), "closingPnl": "-20"}) == (row, True)
        assert position_status(row) == "CONFIRMED"
        for _ in range(2):
            rebuild_operations(s, trader)
            parts = [part for op in s.scalars(select(Operation)) for part in json.loads(op.parts_json)
                     if part["id"] == flip.id]
            assert sorted((part["quantity"], part["pnl"]) for part in parts) == [("2", "-20"), ("3", "0")]
            assert s.scalar(select(func.count(Position.id))) == 2
            assert s.scalar(select(func.count(Operation.id))) == 3
            assert s.scalar(select(func.count(TradingRound.started_at_ms))) == 2
            assert trader.current_round and trader.current_round.started_at_ms == 3000


def test_late_order_replaces_snapshot_and_preserves_event(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader_in(s)
        poll(s, 2500, 2)
        event = s.scalars(select(FeedEvent).where(FeedEvent.action == "OPEN")).one()
        seq, event_id = event.seq, event.id
        assert json.loads(event.payload_json)["source"] == "snapshot"
        s.add(fill(2000, 2, 100))
        poll(s, 2700, 2)
        updated = s.scalars(select(FeedEvent).where(FeedEvent.action == "OPEN")).one()
        assert event_id == updated.id and updated.seq > seq
        assert json.loads(updated.payload_json)["source"] == "orders"
        assert s.scalars(select(Position)).one().fill_pnl == "0"
        assert s.scalars(select(Operation)).one().event_id == event_id
        assert s.scalars(select(TradingRound.started_at_ms)).one() == 2000
        assert s.scalars(select(Position.round_start_ms)).one() == 2000
        assert set(s.scalars(select(AccountSnapshot.round_start_ms))) == {2000}
        assert reconcile_report(s, TID, report()) == (None, True)
        s.add(fill(3000, -2, 90, "-20"))
        poll(s, 3200, 0)
        assert position_status(s.scalars(select(Position)).one()) == "DISCREPANCY"


def test_intermediate_marks_and_snapshot_history(authed_client: TestClient, session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader_in(s)
        s.add_all([fill(2000, 1, 100), fill(3000, 2, 100), fill(4000, 1, 100), fill(5000, -1, 100)])
        poll(s, 5500, 3)
        samples = list(s.scalars(select(AccountSnapshot).where(
            AccountSnapshot.reason.in_(["OPEN", "ADD", "REDUCE"]),
        ).order_by(AccountSnapshot.as_of_ms)))
        assert [json.loads(v.data_json)["total_notional"] for v in samples] == ["100", "300", "400", "300"]
        events = list(s.scalars(select(FeedEvent).where(FeedEvent.primary_topic == "position").order_by(FeedEvent.seq)))
        assert [json.loads(e.payload_json)["nominal_leverage"] for e in events] == ["0.01", "0.04", "0.03"]
        assert json.loads(events[1].payload_json)["before_leverage"] == "0.01"
        assert events[1].merge_count == 2
    out = authed_client.get(BASE + "/snapshots?cycle=2000&page_size=2").json()
    assert out["total"] == 5 and len(out["items"]) == 2
    impact = out["impact"]
    assert impact["first"] == "0.01" and impact["latest"] == "0.03"
    assert impact["increase"] == "0.03" and impact["decrease"] == "-0.01"
    assert impact["market_and_other"] == "0"


def test_fresh_marks_drive_extremes_and_risk_recovery(session_factory: sessionmaker[Session]) -> None:
    from unittest.mock import Mock

    from app.adapters.market_ws import MarkPriceCache
    from app.db import now_ms
    from app.services.backfill import BackfillService

    at = now_ms() - 1000
    with session_factory() as s:
        t = trader_in(s)
        t.last_detail_poll_ms = at - 100
        t.estimated_balance = t.margin_balance
        s.add(fill(at - 50, 100, 100))
        poll(s, at, 100)
    market = MarkPriceCache()
    service = BackfillService(session_factory, Mock(), market, "test")
    assert service.sync_live_peaks() == 0
    market.bulk_update({"BTCUSDT": Decimal(70)})
    assert service.sync_live_peaks() == 1
    assert service.sync_live_peaks() == 0
    market.bulk_update({"BTCUSDT": Decimal(99)})
    service.sync_live_peaks()
    with session_factory() as s:
        alerts = s.scalars(select(FeedEvent).where(FeedEvent.primary_topic == "risk").order_by(FeedEvent.seq)).all()
        assert [a.action for a in alerts] == ["RISK_BREACH", "RISK_RECOVERED"]
        payload = json.loads(alerts[0].payload_json)
        assert payload["floating_pnl_pct"] == "-30" and payload["estimated_balance"] == "7000"
        assert not alerts[-1].has_risk
        assert s.scalars(select(Position.mae_pnl)).one() == "-3000"
        shots = s.scalars(select(AccountSnapshot).where(AccountSnapshot.reason.in_(["TRIGGERED", "RECOVERED"]))).all()
        assert len(shots) == 2 and all(snap.round_start_ms == at - 50 for snap in shots)


def test_late_transfer_splits_window_without_double_count(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader = trader_in(s)
        s.add_all([fill(2000, 1, 100), fill(3000, 1, 100), fill(4000, 1, 100)])
        poll(s, 4050, 3)
        before = s.scalars(select(FeedEvent).where(FeedEvent.action == "ADD")).one()
        assert before.merge_count == 2
        transfer = TransferFact("late", 3500, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(500))
        assert ingest_transfers(s, trader_id=TID, facts=[transfer]) == 1
        assert ingest_transfers(s, trader_id=TID, facts=[transfer]) == 0
        replay_history(s, trader)
        assert s.scalars(select(Position.add_count)).one() == 2
        assert before.merge_count == 1 and json.loads(before.payload_json)["qty_after"] == "2"
        assert [o.qty_after for o in s.scalars(select(Operation).order_by(Operation.started_at_ms))] == ["1", "2", "3"]


def test_cash_already_in_exchange_balance_has_sequential_context(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader = trader_in(s)
        s.add(fill(2000, 10, 100))
        poll(s, 2100, 10)
        trader.margin_balance = trader.estimated_balance = "10300"
        trader.last_detail_poll_ms = 4000
        s.commit()
        ingest_transfers(s, trader_id=TID, facts=[
            TransferFact("one", 3000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal(500)),
            TransferFact("two", 3500, "WITHDRAW", "LEAD_WITHDRAW", "USDT", Decimal(200)),
        ])
        data = [json.loads(e.payload_json) for e in s.scalars(
            select(FeedEvent).where(FeedEvent.primary_topic == "funds").order_by(FeedEvent.seq)
        )]
        assert all("equity_before" not in d for d in data)
        assert [d["principal_before"] for d in data] == ["10000", "10500"]
        assert [d["estimated_balance"] for d in data] == ["10500", "10300"]
        assert [d["round_principal"] for d in data] == ["10500", "10500"]
        assert trader.estimated_balance == "10300"


def test_order_leading_public_snapshot_does_not_leave_estimated_trade(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s:
        trader_in(s)
        s.add(fill(2000, 2, 100))
        poll(s, 2100, 0)
        assert s.scalar(select(func.count(FeedEvent.seq))) == 0
        poll(s, 2400, 2)
        poll(s, 2500, 2)
        event = s.scalars(select(FeedEvent)).one()
        assert json.loads(event.payload_json)["source"] == "orders"
        assert s.scalars(select(Operation.started_at_ms)).one() == 2000
        assert s.scalars(select(TradingRound.started_at_ms)).one() == 2000


def test_ledger_edge_cases_reopen_rounding_lag_and_order(session_factory: sessionmaker[Session]) -> None:
    from app.domain.valuation import compute_excursion_from_klines
    from app.models import PositionReport
    from app.queries.ledger import ledger_page
    from app.services.ledger import pending_close
    from app.services.position_risk import initialize_round

    with session_factory() as s:
        trader_in(s)
        t0 = 1_700_000_000_000
        # 1. Same-side close + reopen starts a fresh non-overlapping round
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols=set(), at_ms=t0 + 2000, emit_events=False,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.1"), Decimal("10000"), Decimal("20000"), opened_at_ms=t0)],
        )
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols=set(), at_ms=t0 + 7_201_000, emit_events=False,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.1"), Decimal("20000"), Decimal("19900"), opened_at_ms=t0 + 7_200_000)],
        )
        rounds = list(s.scalars(select(TradingRound).order_by(TradingRound.started_at_ms)))
        assert len(rounds) == 2 and rounds[0].closed_at_ms == t0 + 7_200_000
        assert rounds[1].started_at_ms == t0 + 7_200_000 and rounds[1].closed_at_ms == 0

        # 2. Snapshot ADD with rounded entry price falls back to mark/delta price instead of 0
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols=set(), at_ms=t0 + 7_202_000, emit_events=False,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("100"), Decimal("100.00"), Decimal("99.00"))],
        )
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols=set(), at_ms=t0 + 7_203_000, emit_events=False,
            items=[PositionSnapshotItem("ETHUSDT", "LONG", Decimal("100.001"), Decimal("99.99"), Decimal("99.00"))],
        )
        eth_add = s.scalars(select(Operation).where(Operation.symbol == "ETHUSDT", Operation.action == "ADD")).one()
        assert Decimal(eth_add.avg_price) == Decimal("99") and Decimal(eth_add.quote_value) > 0

        # 3. Pre-round transfer snapshot does not attach to a later round
        ingest_transfers(s, trader_id=TID, facts=[
            TransferFact("pre-round", t0 + 5_000_000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("500")),
        ])
        snap = s.scalars(select(AccountSnapshot).where(AccountSnapshot.reference == "pre-round")).one()
        assert snap.round_start_ms is None

        # 4. pending_close ignores already-bound PositionReport
        s.add(PositionReport(
            trader_id=TID, source_id="bn:used:0", observed_at_ms=2001,
            payload_json=json.dumps({"symbol": "SOLUSDT", "side": "LONG", "status": "All Closed",
                                     "opened": 2000, "closed": 2001, "closingPnl": "5"}),
        ))
        s.add(Position(
            trader_id=TID, symbol="SOLUSDT", position_side="LONG", lifecycle_id="bn:used:0",
            report_id="bn:used:0", opened_at_ms=2000, closed_at_ms=2001, updated_at_ms=2001,
        ))
        sol_new = Position(
            trader_id=TID, symbol="SOLUSDT", position_side="LONG", lifecycle_id="lc:sol-new",
            quantity="1", entry_price="100", mark_price="100",
            opened_at_ms=2001, closed_at_ms=0, updated_at_ms=2001,
        )
        s.add(sol_new)
        s.flush()
        assert pending_close(s, sol_new) is None
        s.delete(sol_new)
        s.flush()

        # 5. Same-ms OPEN + ADD across 1->2 digit order IDs preserves ascending quantity chart order
        for i in range(1, 9):
            s.add(fill(100 + i, 1, 1, symbol="XRPUSDT"))
        o_open = fill(t0 + 8_000_000, 2, 100, symbol="ADAUSDT")
        o_add = fill(t0 + 8_000_000, 3, 100, symbol="ADAUSDT")
        o_add.source_id = "ADAUSDT-same-ms-2"
        s.add_all([o_open, o_add])
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols={"ADAUSDT"}, at_ms=t0 + 8_000_100, emit_events=False,
            items=[
                PositionSnapshotItem("BTCUSDT", "LONG", Decimal("0.1"), Decimal("20000"), Decimal("19900")),
                PositionSnapshotItem("ETHUSDT", "LONG", Decimal("100.001"), Decimal("99.99"), Decimal("99.00")),
                PositionSnapshotItem("ADAUSDT", "BOTH", Decimal("5"), Decimal("100"), Decimal("100")),
            ],
        )
        ada = s.scalars(select(Position).where(Position.symbol == "ADAUSDT")).one()
        page = ledger_page(s, TID, timeline=True, lifecycle=ada.lifecycle_id, cycle=None, symbol=None, side=None, page=1, size=30)
        assert page["quantities"] == [[t0 + 8_000_000, "2"], [t0 + 8_000_000, "5"]]

        # 6. begin_round populates opening_balance when reopening a round with opening_balance=None
        trader2 = Trader(id="binance:724", portfolio_id="724", nickname="n2", margin_balance="10000",
                         estimated_balance="10000", sync_started_at_ms=1000, initial_sync_done=True, created_at_ms=1000)
        s.add(trader2)
        s.flush()
        s.add(TradingRound(trader_id=trader2.id, started_at_ms=5000, closed_at_ms=6000, opening_balance=None))
        s.add(Position(trader_id=trader2.id, symbol="BTCUSDT", position_side="LONG", lifecycle_id="c724",
                       opened_at_ms=5000, closed_at_ms=6000, updated_at_ms=6000))
        open_p = Position(trader_id=trader2.id, symbol="ETHUSDT", position_side="LONG", lifecycle_id="o724",
                          opened_at_ms=5500, closed_at_ms=0, updated_at_ms=7000, quantity="1",
                          entry_price="100", mark_price="100", unrealized_pnl="0")
        s.add(open_p)
        s.flush()
        initialize_round(s, trader2, [open_p])
        assert trader2.current_round is not None and trader2.current_round.opening_balance == "10000"

    # 7. compute_excursion_from_klines includes opening candle even with 1ms fill lag
    exc = compute_excursion_from_klines(
        klines=[[0, "100", "150", "80", "105"], [60_000, "105", "106", "104", "105"]],
        side="LONG", avg_cost=Decimal(100), quantity=Decimal(10), leverage=Decimal(1),
        start_ms=2000, end_ms=65_000, interval_ms=60_000,
        inventory=[(2001, Decimal(10), Decimal(100)), (65_000, Decimal(0), Decimal(0))],
    )
    assert exc is not None and exc[1] == Decimal("500") and exc[4] == Decimal("-200")


def test_prune_old_poll_snapshots_keeps_open_rounds_and_events(session_factory: sessionmaker[Session]) -> None:
    from app.services.ledger import POLL_SNAPSHOT_RETENTION_MS, prune_old_poll_snapshots

    cutoff = 10_000_000_000
    old_ts = cutoff - POLL_SNAPSHOT_RETENTION_MS - 1_000
    fresh_ts = cutoff + 1_000
    with session_factory() as s:
        trader_in(s)
        s.add_all([
            TradingRound(trader_id=TID, started_at_ms=old_ts, closed_at_ms=old_ts + 500),
            TradingRound(trader_id=TID, started_at_ms=old_ts + 600, closed_at_ms=0),
            # Closed round: old poll, balance & calibration pruned; recent poll, OPEN, extreme kept
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=old_ts, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="poll", reference="c-old-poll", estimated=True, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=old_ts + 1, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="balance", reference="c-old-bal", estimated=False, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=old_ts + 2, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="calibration", reference="c-old-cal", estimated=False, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=fresh_ts, collected_at_ms=fresh_ts, balance_at_ms=fresh_ts, reason="poll", reference="c-fresh-poll", estimated=True, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=old_ts, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="OPEN", reference="c-old-open", estimated=True, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts, as_of_ms=old_ts, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="extreme", reference="c-old-ext", estimated=True, data_json="{}"),
            # Open round: old poll, balance & calibration kept
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts + 600, as_of_ms=old_ts + 600, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="poll", reference="o-old-poll", estimated=True, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts + 600, as_of_ms=old_ts + 601, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="balance", reference="o-old-bal", estimated=False, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=old_ts + 600, as_of_ms=old_ts + 602, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="calibration", reference="o-old-cal", estimated=False, data_json="{}"),
            # Pre-round / flat: old balance pruned; old DEPOSIT kept
            AccountSnapshot(trader_id=TID, round_start_ms=None, as_of_ms=old_ts, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="balance", reference="flat-old-bal", estimated=False, data_json="{}"),
            AccountSnapshot(trader_id=TID, round_start_ms=None, as_of_ms=old_ts, collected_at_ms=old_ts, balance_at_ms=old_ts, reason="DEPOSIT", reference="flat-old-dep", estimated=True, data_json="{}"),
        ])
        s.commit()

        deleted = prune_old_poll_snapshots(s, TID, before_ms=cutoff)
        s.commit()
        assert deleted == 4
        kept = set(s.scalars(select(AccountSnapshot.reference)))
        assert kept == {"c-fresh-poll", "c-old-open", "c-old-ext", "o-old-poll", "o-old-bal", "o-old-cal", "flat-old-dep"}


def test_review_fixes_inventory_order_transfer_cash_leverage_and_dnd_merge(
    session_factory: sessionmaker[Session],
) -> None:
    from app.models import AppSetting, NotificationTarget, OutboxTask
    from app.queries.ledger import snapshot_history
    from app.services.backfill import _inventory
    from app.services.policies import QUIET_HOURS_KEY

    with session_factory() as s:
        trader = trader_in(s)
        t0 = 1_700_000_000_000
        # 1. _inventory keeps same-ms OPEN -> ADD order across 1->2 digit order IDs
        for i in range(1, 9):
            s.add(fill(100 + i, 1, 1, symbol="XRPUSDT"))
        o_open = fill(t0, 2, 100, symbol="ADAUSDT")
        o_add = fill(t0, 3, 100, symbol="ADAUSDT")
        o_add.source_id = "ADAUSDT-inv-2"
        s.add_all([o_open, o_add])
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols={"ADAUSDT"}, at_ms=t0 + 100, emit_events=False,
            items=[PositionSnapshotItem("ADAUSDT", "BOTH", Decimal("5"), Decimal("100"), Decimal("100"))],
        )
        ada = s.scalars(select(Position).where(Position.symbol == "ADAUSDT")).one()
        inv = _inventory(s, TID, [ada])
        assert [qty for _, qty, _ in inv[ada.lifecycle_id]] == [Decimal("2"), Decimal("5")]

        # 2. Transfer before a later-opened position omits misleading leverage_cash; aligned transfer records it
        s.add(fill(t0 + 2_000, 10, 100, symbol="ETHUSDT"))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols={"ADAUSDT", "ETHUSDT"}, at_ms=t0 + 2_100, emit_events=False,
            items=[
                PositionSnapshotItem("ADAUSDT", "BOTH", Decimal("5"), Decimal("100"), Decimal("100")),
                PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("10"), Decimal("100"), Decimal("100")),
            ],
        )
        trader.margin_balance = trader.estimated_balance = "10000"
        trader.last_detail_poll_ms = t0 + 2_100
        s.commit()
        ingest_transfers(s, trader_id=TID, facts=[
            TransferFact("between-legs", t0 + 1_000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("5000")),
            TransferFact("aligned-dep", t0 + 3_000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("5000")),
        ])
        s_between = s.scalars(select(AccountSnapshot).where(AccountSnapshot.reference == "between-legs")).one()
        s_aligned = s.scalars(select(AccountSnapshot).where(AccountSnapshot.reference == "aligned-dep")).one()
        assert "leverage_cash" not in json.loads(s_between.data_json)
        aligned_data = json.loads(s_aligned.data_json)
        assert aligned_data.get("leverage_cash") is not None and aligned_data.get("nominal_leverage") is not None
        impact = snapshot_history(s, TID, t0, 1, 30)["impact"]
        assert impact is not None and Decimal(impact["cash"]) < 0

        # 3. Fill 1 in DND + Fill 2 after DND ends creates an OutboxTask for the merged event
        s.add(NotificationTarget(
            id="tg-dnd", channel="telegram", label="TG", destination="123", enabled=True,
            default_position=True, default_funds=True, default_risk=True, created_at_ms=t0,
        ))
        setting = s.get(AppSetting, QUIET_HOURS_KEY)
        assert setting is not None
        setting.value_json = json.dumps({
            "global_mute": False, "dnd_enabled": True,
            "dnd_start_hhmm": "00:00", "dnd_end_hhmm": "23:59", "allow_risk_breakthrough": False,
        })
        s.add(fill(t0 + 5_000, 1, 100, symbol="ADAUSDT"))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols={"ADAUSDT", "ETHUSDT"}, at_ms=t0 + 5_100,
            items=[
                PositionSnapshotItem("ADAUSDT", "BOTH", Decimal("6"), Decimal("100"), Decimal("100")),
                PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("10"), Decimal("100"), Decimal("100")),
            ],
        )
        ev = s.scalars(select(FeedEvent).where(FeedEvent.symbol == "ADAUSDT", FeedEvent.action == "ADD")).one()
        assert s.scalar(select(func.count(OutboxTask.id)).where(OutboxTask.event_id == ev.id)) == 0

        setting.value_json = json.dumps({
            "global_mute": False, "dnd_enabled": False,
            "dnd_start_hhmm": "23:00", "dnd_end_hhmm": "08:00", "allow_risk_breakthrough": True,
        })
        s.add(fill(t0 + 6_000, 1, 100, symbol="ADAUSDT"))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, one_way_symbols={"ADAUSDT", "ETHUSDT"}, at_ms=t0 + 6_100,
            items=[
                PositionSnapshotItem("ADAUSDT", "BOTH", Decimal("7"), Decimal("100"), Decimal("100")),
                PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("10"), Decimal("100"), Decimal("100")),
            ],
        )
        assert ev.merge_count == 2
        assert s.scalar(select(func.count(OutboxTask.id)).where(OutboxTask.event_id == ev.id)) == 1


def test_operations_funds_overview_aggregation_and_query_budget(
    authed_client: TestClient, session_factory: sessionmaker[Session],
) -> None:
    from sqlalchemy import event

    from app.db import now_ms

    # 1. Empty trader (no rounds)
    with session_factory() as s:
        s.add(Trader(id="binance:empty-of", portfolio_id="empty-of", nickname="空账户", margin_balance="5000",
                     sync_started_at_ms=1000, initial_sync_done=True, created_at_ms=1000))
        s.commit()
    empty_res = authed_client.get("/api/traders/binance:empty-of/operations-funds")
    assert empty_res.status_code == 200
    assert empty_res.json() == {"round": None, "account_series": [], "transfers": [], "positions": []}

    # 2. Populate one round with: closed BTC lifecycle #1, open BTC lifecycle #2, open ETH lifecycle #3, and a deposit
    t0 = now_ms() - 600_000
    with session_factory() as s:
        trader = trader_in(s)
        trader.margin_balance = trader.estimated_balance = "10200"
        trader.wallet_balance = trader.wallet_anchor = "10050"
        trader.wallet_anchor_at_ms = t0
        trader.last_detail_poll_ms = t0 + 500_000
        # BTC lifecycle 1: OPEN 2 @ 100 -> ADD 2 @ 110 -> CLOSE 4 @ 120 (+60)
        s.add(fill(t0, 2, 100, symbol="BTCUSDT"))
        s.commit()
        poll(s, t0 + 100, 2, 100)
        # Advance past 5m merge window so ADD is its own Operation
        s.add(fill(t0 + 400_000, 2, 110, symbol="BTCUSDT"))
        s.commit()
        poll(s, t0 + 400_100, 4, 110)
        # Close lifecycle 1
        s.add(fill(t0 + 500_000, -4, 120, "60", symbol="BTCUSDT"))
        s.commit()
        poll(s, t0 + 500_100, 0, 120)

        # Keep BTC lifecycle 2 and ETH lifecycle 3 in the same round by anchoring round directly
        rnd = s.scalar(select(TradingRound).where(TradingRound.trader_id == TID).order_by(TradingRound.started_at_ms.desc()))
        assert rnd is not None
        rnd.opening_balance = "10000"
        rnd.estimated_at_ms = t0
        r_start = rnd.started_at_ms
        # Add open BTC lifecycle 2 + open ETH lifecycle 3 directly in same round with ops
        s.add_all([
            fill(t0 + 510_000, 1, 200, symbol="BTCUSDT"),
            fill(t0 + 520_000, 2, 50, symbol="ETHUSDT"),
            fill(t0 + 530_000, -1, 60, "10", symbol="ETHUSDT"),
        ])
        s.commit()
        ingest_position_snapshot(
            s, trader_id=TID, at_ms=t0 + 540_000, one_way_symbols={"BTCUSDT", "ETHUSDT"},
            items=[
                PositionSnapshotItem("BTCUSDT", "BOTH", Decimal("1"), Decimal("200"), Decimal("250"), unrealized_pnl=Decimal("50")),
                PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("1"), Decimal("50"), Decimal("60"), unrealized_pnl=Decimal("10")),
            ],
        )
        # Ensure all 3 positions share r_start for single-round multi-lifecycle testing
        for p in s.scalars(select(Position).where(Position.trader_id == TID)).all():
            p.round_start_ms = r_start
        for extra_r in s.scalars(select(TradingRound).where(TradingRound.trader_id == TID, TradingRound.started_at_ms != r_start)).all():
            s.delete(extra_r)
        s.flush()
        s.scalars(select(TradingRound).where(TradingRound.trader_id == TID, TradingRound.started_at_ms == r_start)).one().closed_at_ms = 0
        s.add(AccountSnapshot(
            trader_id=TID, round_start_ms=r_start, as_of_ms=t0 + 450_000, collected_at_ms=t0 + 450_000,
            balance_at_ms=t0 + 450_000, reason="poll", reference="mid-poll", estimated=True,
            data_json=json.dumps({"estimated_balance": "10120", "floating_pnl": "20", "positions": []}),
        ))
        s.commit()
        ingest_transfers(s, trader_id=TID, historical=True, facts=[
            TransferFact("dep-of", t0 + 420_000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("500")),
        ])
        # Attach transfer snapshot to round
        dep_snap = s.scalar(select(AccountSnapshot).where(AccountSnapshot.trader_id == TID, AccountSnapshot.reference == "dep-of"))
        if dep_snap is not None:
            dep_snap.round_start_ms = r_start
        else:
            s.add(AccountSnapshot(
                trader_id=TID, round_start_ms=r_start, as_of_ms=t0 + 420_000, collected_at_ms=t0 + 420_000,
                balance_at_ms=t0 + 420_000, reason="DEPOSIT", reference="dep-of", estimated=True,
                data_json=json.dumps({"estimated_balance": "10500", "wallet_balance": "10500", "floating_pnl": "0"}),
            ))
        s.commit()
        eng = s.get_bind()

    # 3. Verify bounded SQL query count (constant, <= 12 SELECTs)
    select_count = 0

    def _count_sql(_conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool) -> None:
        nonlocal select_count
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    event.listen(eng, "before_cursor_execute", _count_sql)
    try:
        res = authed_client.get(f"{BASE}/operations-funds")
    finally:
        event.remove(eng, "before_cursor_execute", _count_sql)
    assert res.status_code == 200
    assert select_count <= 12, f"Expected <= 12 SELECTs, got {select_count}"

    body = res.json()
    assert body["round"] is not None
    assert body["round"]["positions_count"] == 3
    assert len(body["transfers"]) == 1
    assert body["transfers"][0]["source_id"] == "dep-of"
    assert any(pt["reason"] == "DEPOSIT" and pt["change"] == "500" for pt in body["account_series"])
    # Legacy snapshot without wallet_balance derives wallet = equity - floating
    mid_pt = next(pt for pt in body["account_series"] if pt["time_ms"] == t0 + 450_000)
    assert mid_pt["wallet"] == "10100"

    # Open positions sorted first, then closed
    positions = body["positions"]
    assert len(positions) == 3
    assert positions[0]["is_open"] is True and positions[1]["is_open"] is True and positions[2]["is_open"] is False
    btc_closed = positions[2]
    assert btc_closed["symbol"] == "BTCUSDT"
    ops = btc_closed["operations"]
    assert [o["trade"]["action"] for o in ops] == ["OPEN", "ADD", "CLOSE"]
    assert ops[0]["trade"]["qty_change_pct"] is None
    assert ops[1]["trade"]["qty_change_pct"] == "100"
    assert ops[2]["trade"]["qty_change_pct"] == "-100"
    assert ops[2]["trade"]["realized_pnl_pct"] is not None
    assert Decimal(ops[2]["trade"]["realized_pnl_pct"]) > 0
    assert len(btc_closed["sparkline"]) >= 2

    # 4. Unauthenticated returns 401
    authed_client.cookies.clear()
    assert authed_client.get(f"{BASE}/operations-funds").status_code == 401


def test_operations_funds_discrepancy_endpoint_and_precalibration_fallback(
    authed_client: TestClient, session_factory: sessionmaker[Session],
) -> None:
    from app.db import now_ms

    t0 = now_ms() - 3_600_000
    poll_ts = t0 + 120_000
    with session_factory() as s:
        tid = "binance:disc-of"
        s.add(Trader(
            id=tid, portfolio_id="disc-of", nickname="差额账户",
            margin_balance="10500", estimated_balance="10500",
            wallet_balance=None, wallet_anchor=None,
            last_position_poll_ms=poll_ts, last_detail_poll_ms=poll_ts - 10_000,
            sync_started_at_ms=t0, initial_sync_done=True, created_at_ms=t0,
        ))
        s.add(TradingRound(trader_id=tid, started_at_ms=t0, opening_balance="10000", estimated_at_ms=t0))
        s.flush()
        # Closed DISCREPANCY position whose closed_at_ms == close op ended_at_ms
        close_ms = t0 + 60_000
        s.add(Position(
            trader_id=tid, round_start_ms=t0, lifecycle_id="lc:disc", symbol="BTCUSDT",
            position_side="LONG", quantity="0", entry_price="100", mark_price="110",
            avg_close_price="110", leverage="5", unrealized_pnl="0",
            realized_pnl="85", fill_pnl="100", report_id="rep:disc",
            opened_at_ms=t0, closed_at_ms=close_ms, updated_at_ms=close_ms,
        ))
        s.add(Operation(
            id="op:disc-close", trader_id=tid, round_start_ms=t0, lifecycle_id="lc:disc",
            symbol="BTCUSDT", position_side="LONG", side="SELL", action="CLOSE",
            started_at_ms=close_ms, ended_at_ms=close_ms, qty_before="10", qty_after="0",
            avg_price="110", quote_value="1100",
            entry_before="100", entry_after=None, realized_pnl="100",
            parts_json="[]",
        ))
        # Open position for pre-calibration wallet derivation (10500 - 200 = 10300)
        s.add(Position(
            trader_id=tid, round_start_ms=t0, lifecycle_id="lc:open", symbol="ETHUSDT",
            position_side="LONG", quantity="1", entry_price="1000", mark_price="1200",
            leverage="5", unrealized_pnl="200", opened_at_ms=t0 + 90_000, closed_at_ms=0,
            updated_at_ms=poll_ts,
        ))
        s.commit()

    res = authed_client.get("/api/traders/binance:disc-of/operations-funds")
    assert res.status_code == 200
    body = res.json()
    assert body["round"]["wallet_balance"] == "10300"
    live_pt = body["account_series"][-1]
    assert live_pt["reason"] == "live"
    assert live_pt["time_ms"] == poll_ts
    assert live_pt["wallet"] == "10300"

    disc_pos = next(p for p in body["positions"] if p["lifecycle_id"] == "lc:disc")
    assert disc_pos["status"] == "DISCREPANCY"
    assert disc_pos["realized_pnl"] == "85"
    assert disc_pos["difference"] == "-15"
    # CLOSE op retains gross 100 at close_ms; curve settles cleanly at 85 at close_ms + 1
    assert disc_pos["series"][0]["time_ms"] == close_ms
    assert disc_pos["series"][0]["total_pnl"] == "100"
    assert disc_pos["series"][-1]["time_ms"] == close_ms + 1
    assert disc_pos["series"][-1]["total_pnl"] == "85"
