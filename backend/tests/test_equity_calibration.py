from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app.adapters.market_ws import MarkPriceCache
from app.config import Settings
from app.db import create_db_engine, immediate_transaction, now_ms
from app.domain.equity import (
    CalibrationObservation,
    SettlementRow,
    calibrate_wallet,
    is_isolated,
    obs_max_age_ms,
    wallet_settlement_adjustment,
)
from app.domain.replay import reconstruct_hidden_positions
from app.domain.types import ZERO, EventAction, PositionSnapshotItem, TransferFact
from app.models import (
    AccountSnapshot,
    FeedEvent,
    MaintenanceSchedule,
    NotificationTarget,
    OrderRecord,
    OutboxTask,
    Position,
    PositionReport,
    RiskRule,
    RiskState,
    Trader,
    TradingRound,
    TransferRecord,
    WalletSettlement,
)
from app.ports.exchange import RateLimitError
from app.services.backfill import BackfillService
from app.services.collector import CollectorService
from app.services.equity import (
    _apply_order_back,
    apply_margin_balance_observation,
    build_window_inventory_segments,
    recompute_wallet_balance,
    record_wallet_settlement_for_report,
    resolve_trader_equity_state,
)
from app.services.ingest import (
    ingest_position_snapshot,
    ingest_transfers,
    publish_event_in_tx,
    replay_history,
    update_close_event,
)
from app.services.ledger import rebuild_operations, reconcile_pending_reports, reconcile_report
from app.services.position_risk import equity_at_changes
from app.services.presenter import portfolio_positions
from app.storage.base import Base
from app.storage.migrations import adopt_and_upgrade, make_alembic_config
from app.storage.progress import advance_sync_state, get_backfill_cursor, get_sync_state
from app.storage.projections import needs_rebuild


def _make_trader(
    session: Session,
    tid: str = "binance:8800000000000000001",
    *,
    pos_show: bool = True,
    margin: str = "10000",
    wallet_anchor: str | None = None,
    anchor_ms: int | None = None,
    equity_interval: int = 300,
) -> Trader:
    ts = now_ms()
    pid = tid.split(":", 1)[1]
    t = Trader(
        id=tid,
        exchange="binance",
        portfolio_id=pid,
        nickname=f"Eq-{pid[-4:]}",
        position_show=pos_show,
        margin_balance=margin,
        estimated_balance=margin,
        wallet_anchor=wallet_anchor,
        wallet_anchor_at_ms=anchor_ms,
        wallet_balance=wallet_anchor,
        sync_started_at_ms=ts - 60_000,
        initial_sync_done=True,
        equity_interval_seconds=equity_interval,
        created_at_ms=ts - 120_000,
    )
    session.add(t)
    session.flush()
    return t


class _EquityStubExchange:
    name = "binance"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.detail: dict[str, Any] = {"leadPortfolioId": "8800000000000000001", "nickname": "Eq", "marginBalance": "10000", "positionShow": True}
        self.mark_klines: dict[str, list[list[Any]] | None] = {}
        self.marks: dict[str, Decimal] = {}
        self.order_pages: list[tuple[list[dict[str, Any]], str | None]] = []
        self.order_cursors: list[str | None] = []
        self.order_active = 0
        self.order_max_active = 0
        self.order_delay_s = 0.0
        self.order_error: Exception | None = None
        self.transfer_pages: list[tuple[list[TransferFact], int]] = []
        self.transfer_seen_ids: list[dict[str, int] | None] = []

    def parse_portfolio(self, raw: str) -> Any:
        return None

    async def aclose(self) -> None:
        pass

    async def probe_latency(self, proxy_url: str | None = None) -> int:
        return 1

    async def query_list(self, **kw: Any) -> tuple[list[dict[str, Any]], int, int]:
        return [], 0, 1

    async def get_detail(self, pid: str, **kw: Any) -> tuple[dict[str, Any], int]:
        self.calls.append("detail")
        return dict(self.detail), 1

    async def get_maintenance_schedules(self, **kw: Any) -> tuple[dict[str, Any], int]:
        self.calls.append("schedules")
        return {}, 1

    async def get_performance(self, pid: str, **kw: Any) -> tuple[dict[str, Any], int]:
        self.calls.append(f"performance:{kw.get('time_range')}")
        period = kw["time_range"]
        return {"timeRange": period, "pnl": "100", "roi": "10", "mdd": "2"}, 1

    async def get_positions(self, pid: str, **kw: Any) -> tuple[list[PositionSnapshotItem], set[str], int]:
        self.calls.append("positions")
        return [], set(), 1

    async def get_order_history(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], str | None, int, int]:
        self.calls.append("orders")
        if self.order_error is not None:
            raise self.order_error
        self.order_active += 1
        self.order_max_active = max(self.order_max_active, self.order_active)
        try:
            if self.order_delay_s:
                await asyncio.sleep(self.order_delay_s)
            self.order_cursors.append(kw.get("index_value"))
            if not self.order_pages:
                return [], None, 0, 1
            rows, nxt = self.order_pages.pop(0)
            return rows, nxt, len(rows), 1
        finally:
            self.order_active -= 1

    async def get_position_history(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], int, int]:
        self.calls.append("position_history")
        return [], 0, 1

    async def get_transfers(self, pid: str, **kw: Any) -> tuple[list[TransferFact], int, int]:
        self.calls.append("transfers")
        self.transfer_seen_ids.append(kw.get("seen_counts"))
        if not self.transfer_pages:
            return [], 0, 1
        return self.transfer_pages.pop(0) + (1,)

    async def get_copy_traders_page(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], int, int]:
        return [], 0, 1

    async def get_chart_data(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], int]:
        self.calls.append("chart")
        return [{"dateTime": 1_700_000_000_000, "value": "100"}], 1

    async def get_klines(self, symbol: str, **kw: Any) -> list[list[Any]] | None:
        return []

    async def get_mark_price_klines(self, symbol: str, **kw: Any) -> list[list[Any]] | None:
        self.calls.append(f"mark_klines:{symbol}")
        return self.mark_klines.get(symbol)

    async def get_all_mark_prices(self, **kw: Any) -> dict[str, Decimal]:
        return dict(self.marks)

    async def get_mark_prices(self, symbols: list[str], **kw: Any) -> dict[str, Decimal]:
        self.calls.append(f"marks:{','.join(sorted(symbols))}")
        return {s: self.marks[s] for s in symbols if s in self.marks}


def test_0002_equity_upgrade_downgrade_and_metadata_sync(tmp_path: Path) -> None:
    db_file = tmp_path / "mig_0002.sqlite3"
    eng = create_db_engine(Settings(database_path=str(db_file), secret_key="k", auto_migrate=False))
    try:
        rep = adopt_and_upgrade(eng)
        assert rep.current_revision == rep.head_revision
        assert rep.table_count == 27
        insp = inspect(eng)
        trader_cols = {c["name"] for c in insp.get_columns("traders")}
        for expected in (
            "wallet_anchor",
            "wallet_anchor_at_ms",
            "wallet_lower",
            "wallet_upper",
            "wallet_balance",
            "margin_balance_changed_at_ms",
            "equity_discrepancy",
            "equity_suspect",
            "transfer_interval_seconds",
            "history_interval_seconds",
            "equity_interval_seconds",
        ):
            assert expected in trader_cols
        assert "equity_checked_at_ms" not in trader_cols
        assert "equity_recheck_ms" not in trader_cols
        assert "wallet_settlements" in insp.get_table_names()

        cfg = make_alembic_config()
        with eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
            assert diffs == []
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, "0001_initial")
            conn.commit()
        assert "wallet_settlements" not in inspect(eng).get_table_names()
        assert "wallet_anchor" not in {c["name"] for c in inspect(eng).get_columns("traders")}
        with eng.connect() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0002_equity")
            conn.commit()
        assert "wallet_settlements" in inspect(eng).get_table_names()
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_sync_transfers_reuses_seen_counts_and_does_not_nameerror(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ex = _EquityStubExchange()
    t0 = now_ms() - 5000
    f1 = TransferFact("id-1", t0, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("100"))
    f2 = TransferFact("id-2", t0 + 1, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("200"))
    ex.transfer_pages = [([f1], 2), ([f2], 2)]
    with session_factory() as s, immediate_transaction(s):
        tr = _make_trader(s)
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]
    await collector._sync_transfers(tr.id, tr.portfolio_id, max_pages=3, historical=False)
    assert len(ex.transfer_seen_ids) == 2
    assert ex.transfer_seen_ids[0] is not None
    assert ex.transfer_seen_ids[0] is ex.transfer_seen_ids[1]


@pytest.mark.asyncio
async def test_sync_orders_lock_gap_decoupling_and_rate_limit_backoff(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ex = _EquityStubExchange()
    ex.order_delay_s = 0.05
    with session_factory() as s, immediate_transaction(s):
        tr = _make_trader(s)
        tid, pid = tr.id, tr.portfolio_id
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=now_ms())
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]
    await asyncio.gather(
        collector._sync_orders(tid, pid, max_pages=1, head_only=True),
        collector._sync_orders(tid, pid, max_pages=1, head_only=True),
    )
    assert ex.order_max_active == 1

    # Duplicate page with min_ut > covered_to keeps gap open and does NOT complete live cursor.
    ts = now_ms() - 10_000
    with session_factory() as s, immediate_transaction(s):
        s.add(OrderRecord(
            trader_id=tid, source_id="dup", symbol="BTCUSDT", side="BUY", position_side="BOTH",
            executed_qty="1", avg_price="100", quote_value="100", realized_pnl="0",
            order_time_ms=ts, order_update_time_ms=ts,
        ))
        advance_sync_state(s, tid, "orders", "live", covered_to_ms=ts - 5000, coverage="complete", at_ms=ts)
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=ts)
    dup_rows = [
        {"symbol": "BTCUSDT", "side": "BUY", "positionSide": "BOTH", "executedQty": "1",
         "avgPrice": "100", "totalPnl": "0", "orderTime": ts, "orderUpdateTime": ts}
        for _ in range(100)
    ]
    ex.order_delay_s = 0.0
    ex.order_pages = [(dup_rows, "opaque-cursor-1")]
    await collector._sync_orders(tid, pid, max_pages=1, head_only=True)
    with session_factory() as s:
        assert get_backfill_cursor(s, tid, "orders", "live") == "opaque-cursor-1"
    # Opaque non-numeric cursor was NOT incremented by +1
    assert ex.order_cursors[-1] is None

    # Rate limit sets next_due_ms backoff (5s on first failure)
    ex.order_error = RateLimitError("limited", code="11012005", per_portfolio=True)
    before = now_ms()
    await collector._sync_orders(tid, pid, max_pages=1, head_only=True)
    with session_factory() as s:
        st = get_sync_state(s, tid, "orders", "live")
        assert st is not None and st.next_due_ms is not None
        assert st.next_due_ms >= before + 4_500


def test_reconcile_pending_reports_and_no_requeue_on_historical_revision(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms() - 5000
    with session_factory() as s:
        t = _make_trader(s)
        tid = t.id
        s.add(NotificationTarget(
            id="tg-1", channel="telegram", label="TG", destination="123", enabled=True,
            default_position=True, default_funds=True, default_risk=True, created_at_ms=ts,
        ))
        s.add(OrderRecord(
            trader_id=tid, source_id="o1", symbol="BTCUSDT", side="BUY", position_side="BOTH",
            executed_qty="1", avg_price="100", quote_value="100", realized_pnl="0",
            order_time_ms=ts, order_update_time_ms=ts,
        ))
        s.add(OrderRecord(
            trader_id=tid, source_id="o2", symbol="BTCUSDT", side="SELL", position_side="BOTH",
            executed_qty="1", avg_price="120", quote_value="120", realized_pnl="20",
            order_time_ms=ts + 1000, order_update_time_ms=ts + 1000,
        ))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"BTCUSDT"}, at_ms=ts + 100,
            items=[PositionSnapshotItem("BTCUSDT", "BOTH", Decimal("1"), Decimal("100"), Decimal("100"))],
        )
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"BTCUSDT"}, at_ms=ts + 1500, items=[],
        )
        # Mark CLOSE outbox task already sent
        ev = s.scalar(select(FeedEvent).where(FeedEvent.action == "CLOSE"))
        assert ev is not None
        old_seq = ev.seq
        task = s.scalar(select(OutboxTask).where(OutboxTask.event_id == ev.id))
        assert task is not None
        task.status = "sent"
        # Insert an old unbound All Closed report with closed <= last_position_poll_ms
        s.add(PositionReport(
            trader_id=tid, source_id="bn:old-rep:0", observed_at_ms=ts + 1600,
            payload_json=json.dumps({
                "positionId": "old-rep", "symbol": "BTCUSDT", "side": "LONG", "status": "All Closed",
                "opened": ts, "closed": ts + 1000, "closingPnl": "18.5", "closedVolume": "1", "avgCost": "100",
            }),
        ))
        s.commit()

        # Verify ALL unbound reports <= last_position_poll_ms are healed
        revised = reconcile_pending_reports(s, t)
        assert len(revised) == 1
        replay_history(s, t, {"BTCUSDT"})
        update_close_event(s, t, revised[0])
        s.commit()

        s.refresh(ev)
        s.refresh(task)
        assert ev.seq > old_seq
        assert task.status == "sent"


def test_hidden_replay_isolated_and_latest_partial_report_and_settlements(
    session_factory: sessionmaker[Session],
) -> None:
    assert is_isolated(True) and is_isolated("true") and is_isolated("ISOLATED") and is_isolated("1")
    assert not is_isolated(False) and not is_isolated("cross")

    # Latest Partially Closed report wins; superseded report ignored
    items, _ = reconstruct_hidden_positions(
        [
            {"symbol": "BTCUSDT", "side": "LONG", "status": "Partially Closed", "opened": 1000,
             "updateTime": 2000, "maxOpenInterest": "2", "closedVolume": "1", "avgCost": "100", "isolated": True},
            {"symbol": "BTCUSDT", "side": "LONG", "status": "Partially Closed", "opened": 1000,
             "updateTime": 3000, "maxOpenInterest": "5", "closedVolume": "1", "avgCost": "100", "isolated": "true"},
        ],
        {"BTCUSDT": Decimal("110")},
    )
    assert len(items) == 1
    assert items[0].quantity == Decimal("4")
    assert items[0].isolated is True

    # Pure settlement delta R(a, t]
    s_rows = [
        SettlementRow(1, "lc:1", 1000, Decimal("100"), Decimal("95")),   # adj -5
        SettlementRow(2, "lc:1", 2000, Decimal("100"), Decimal("92")),   # funding -3 -> adj -8
        SettlementRow(3, "lc:2", 2500, Decimal("50"), Decimal("48")),    # adj -2
    ]
    assert wallet_settlement_adjustment(s_rows, anchor_ms=1000, through_ms=None) == Decimal("-5")
    assert wallet_settlement_adjustment(s_rows, anchor_ms=1500, through_ms=2200) == Decimal("-3")

    # Partially Closed records WalletSettlement WITHOUT setting Position.report_id
    ts = now_ms() - 5000
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts)
        tid = t.id
        s.add_all([
            OrderRecord(trader_id=tid, source_id="a1", symbol="ETHUSDT", side="BUY", position_side="BOTH",
                        executed_qty="2", avg_price="100", quote_value="200", realized_pnl="0",
                        order_time_ms=ts + 100, order_update_time_ms=ts + 100),
            OrderRecord(trader_id=tid, source_id="a2", symbol="ETHUSDT", side="SELL", position_side="BOTH",
                        executed_qty="1", avg_price="150", quote_value="150", realized_pnl="50",
                        order_time_ms=ts + 200, order_update_time_ms=ts + 200),
        ])
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"ETHUSDT"}, at_ms=ts + 300, emit_events=False,
            items=[PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("1"), Decimal("100"), Decimal("160"))],
        )
        rebuild_operations(s, t)
        pos = s.scalar(select(Position).where(Position.trader_id == tid, Position.symbol == "ETHUSDT"))
        assert pos is not None
        assert pos.report_id is None
        ws1 = record_wallet_settlement_for_report(s, tid, {
            "positionId": "p-eth", "symbol": "ETHUSDT", "side": "LONG", "status": "Partially Closed",
            "opened": ts + 100, "updateTime": ts + 250, "closedVolume": "1", "closingPnl": "48",
        })
        assert ws1 is not None
        # Zero-volume-change funding fee update creates a second revision row
        ws2 = record_wallet_settlement_for_report(s, tid, {
            "positionId": "p-eth", "symbol": "ETHUSDT", "side": "LONG", "status": "Partially Closed",
            "opened": ts + 100, "updateTime": ts + 400, "closedVolume": "1", "closingPnl": "45",
        })
        assert ws2 is not None
        s.refresh(pos)
        assert pos.report_id is None
        assert len(s.scalars(select(WalletSettlement).where(WalletSettlement.trader_id == tid)).all()) == 2
        # Wallet = 10000 anchor + 50 gross + (45 - 50) settlement = 10045
        assert recompute_wallet_balance(s, t) == Decimal("10045")
        # LEAD_INVEST IS included in wallet accounting
        ingest_transfers(s, trader_id=tid, facts=[
            TransferFact("lead-1", ts + 500, "DEPOSIT", "LEAD_INVEST", "USDT", Decimal("500")),
        ], historical=True)
        assert recompute_wallet_balance(s, t) == Decimal("10545")
        # All Closed report sets report_id
        reconcile_report(s, tid, {
            "positionId": "p-eth", "symbol": "ETHUSDT", "side": "LONG", "status": "All Closed",
            "opened": ts + 100, "closed": ts + 600, "closedVolume": "1", "closingPnl": "45",
        })
        assert pos.report_id is None  # still open until live close consumed


def test_envelope_calibration_suspect_gating_and_dynamic_freshness(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms()
    # Flat-account exact calibration & repeated identical marginBalance no-op
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, equity_interval=1800)  # 30m
        tid = t.id
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=ts - 10_000)
        s.flush()
        status = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10000"), observed_at_ms=ts - 10_000,
            mark_series={}, current_marks={}, liquidation_buffer=None, segments=[], is_flat_window=True,
        )
        assert status == "verified"
        assert t.wallet_anchor == "10000" and t.wallet_lower == "10000" and t.wallet_upper == "10000"
        changed_at = t.margin_balance_changed_at_ms
        t.last_detail_poll_ms = ts - 10_000
        # Repeated identical marginBalance MUST NOT alter changed_at or equity sync_state
        res_dup = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10000"), observed_at_ms=ts - 5_000,
            mark_series={}, current_marks={}, liquidation_buffer=None, segments=[], is_flat_window=True,
        )
        assert res_dup is None
        assert t.margin_balance_changed_at_ms == changed_at

        # Incompatible observation sets suspect, keeps wallet_anchor & schedules backoff
        obs_bad = CalibrationObservation(ts, Decimal("12000"), [(Decimal("11990"), Decimal("12010"))], ts, Decimal("10000"))
        decision, mismatch = calibrate_wallet(
            current_anchor=Decimal("10000"), current_anchor_at_ms=ts - 10_000, current_wallet=Decimal("10000"),
            current_lower=Decimal("10000"), current_upper=Decimal("10000"),
            new_obs=obs_bad, recent_obs=[], delta_w_by_obs_as_of={},
            is_flat_window=False, streams_complete=True, total_notional=Decimal("10000"), liquidation_buffer=Decimal("5000"),
        )
        assert decision.equity_suspect and mismatch == 1
        assert decision.wallet_anchor == Decimal("10000")
        assert decision.equity_discrepancy == Decimal("-1990")

        # Two consecutive distinct mutually compatible new observations DO reanchor
        obs_bad2 = CalibrationObservation(ts + 60_000, Decimal("12000"), [(Decimal("11995"), Decimal("12005"))], ts + 60_000, Decimal("10000"))
        decision2, mismatch2 = calibrate_wallet(
            current_anchor=Decimal("10000"), current_anchor_at_ms=ts - 10_000, current_wallet=Decimal("10000"),
            current_lower=Decimal("10000"), current_upper=Decimal("10000"),
            new_obs=obs_bad2, recent_obs=[obs_bad], delta_w_by_obs_as_of={ts: Decimal("0")},
            is_flat_window=False, streams_complete=True, total_notional=Decimal("10000"), liquidation_buffer=Decimal("5000"),
            prev_mismatch_count=mismatch,
        )
        assert not decision2.equity_suspect and decision2.anchor_changed and mismatch2 == 0
        assert decision2.wallet_anchor == Decimal("12000")

        # Suspect keeps liquidation price visible & freezes equity-dependent risk transitions
        t.equity_suspect = True
        t.equity_discrepancy = "-1990"
        t.last_detail_poll_ms = ts - 25 * 60_000  # 25m old (> old 15m hardcoded limit, < 90m dynamic limit!)
        t.last_position_poll_ms = ts - 1000
        s.add(MaintenanceSchedule(symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=ts))
        s.add(Position(
            trader_id=tid, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:sus",
            quantity="1", entry_price="50000", mark_price="50000", leverage="10",
            unrealized_pnl="0", opened_at_ms=ts - 10_000, updated_at_ms=ts - 1000,
        ))
        s.flush()
        eq_state = resolve_trader_equity_state(s, t, has_positions=True, at_ms=ts)
        assert eq_state.status == "suspect"
        assert eq_state.detail_fresh is True

    # sync_live_peaks respects 30m equity_interval_seconds (last_detail_poll_ms is 25m ago)
    with session_factory() as s:
        t = s.get(Trader, tid)
        assert t is not None
        p_out, r_out, pos_outs = portfolio_positions(s, t)
        assert p_out.equity_status == "suspect"
        assert pos_outs[0].liquidation_price is not None
        assert r_out.margin_ratio_pct is not None
        # Ensure suspect freezes nominal_leverage transition
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=ts,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("2"), Decimal("50000"), Decimal("50000"))],
        )
        lev_rule = s.get(RiskRule, "rule:nominal_leverage")
        assert lev_rule is not None
        assert s.scalar(select(RiskState).where(RiskState.trader_id == tid, RiskState.rule_id == lev_rule.id)) is None

    market = MarkPriceCache()
    market.bulk_update({"BTCUSDT": Decimal("49000")})
    with session_factory() as s, immediate_transaction(s):
        t = s.get(Trader, tid)
        assert t is not None
        t.equity_suspect = False
        t.sync_status = "healthy"
        advance_sync_state(s, tid, "positions", "live", cursor={"priced": True}, at_ms=ts)
    bf = BackfillService(session_factory, _EquityStubExchange(), market, "test")  # type: ignore[arg-type]
    assert bf.sync_live_peaks() >= 0  # must not crash or skip due to hardcoded 15m limit


def test_provisional_bounds_hold_when_straddling_threshold(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms()
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts - 10_000)
        tid = t.id
        # Bounds straddle 5x leverage for notional 50000:
        # wallet_lower=9000 -> 5.56x (> 5x breach), wallet_upper=11000 -> 4.55x (< 5x no breach)
        t.wallet_lower = "9000"
        t.wallet_upper = "11000"
        t.last_detail_poll_ms = ts - 1000
        t.last_position_poll_ms = ts - 1000
        s.add(MaintenanceSchedule(symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=ts))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=ts,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("50000"))],
        )
        lev_rule = s.get(RiskRule, "rule:nominal_leverage")
        assert lev_rule is not None
        assert s.scalar(select(RiskState).where(RiskState.trader_id == tid, RiskState.rule_id == lev_rule.id)) is None


@pytest.mark.asyncio
async def test_detail_split_and_four_intervals_api(
    session_factory: sessionmaker[Session], tmp_settings: Settings, authed_client: TestClient,
) -> None:
    ex = _EquityStubExchange()
    with session_factory() as s, immediate_transaction(s):
        tr = _make_trader(s)
        tid, pid = tr.id, tr.portfolio_id
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=now_ms())
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]
    pos_show, ok = await collector._sync_detail(tid, pid)
    assert pos_show and ok
    assert ex.calls == ["detail"]

    ok_perf = await collector._sync_performance_and_chart(tid, pid)
    assert ok_perf
    with session_factory() as s:
        assert needs_rebuild(s, tid, "daily_equity", algorithm_version=1)

    # PATCH 4 independent polling intervals & read back equity metadata
    resp = authed_client.patch(
        f"/api/traders/{tid}",
        json={
            "poll_interval_seconds": 10,
            "transfer_interval_seconds": 15,
            "history_interval_seconds": 120,
            "equity_interval_seconds": 600,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["poll_interval_seconds"] == 10
    assert body["transfer_interval_seconds"] == 15
    assert body["history_interval_seconds"] == 120
    assert body["equity_interval_seconds"] == 600
    assert body["equity_status"] == "verified"

    # Detail endpoint exposes liquidation bounds & equity fields
    detail = authed_client.get(f"/api/traders/{tid}").json()
    assert "liquidation_down_pct_low" in detail
    assert "liquidation_down_pct_high" in detail
    assert "equity_checked_at" in detail
    assert "margin_balance_changed_at" in detail


# ---------------------------------------------------------------------------
# Stage 5 Acceptance Regression Tests (B1-B8, N1-N5)
# ---------------------------------------------------------------------------


def test_b1_no_double_count_realized_pnl_and_snapshot_close_continuity(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms() - 60_000
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts)
        tid = t.id
        t.last_detail_poll_ms = ts
        s.add(MaintenanceSchedule(symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=ts))
        s.commit()

        # Baseline open 1 LONG @ 100
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"BTCUSDT"}, at_ms=ts + 100, historical=True,
            items=[PositionSnapshotItem("BTCUSDT", "BOTH", Decimal("1"), Decimal("100"), Decimal("100"))],
        )
        # Order closes 1 LONG @ 150 (+50 realized_pnl), recompute_wallet_balance runs BEFORE _sync_positions
        with immediate_transaction(s):
            s.add(OrderRecord(
                trader_id=tid, source_id="ord-close", symbol="BTCUSDT", side="SELL", position_side="BOTH",
                executed_qty="1", avg_price="150", quote_value="150", realized_pnl="50",
                order_time_ms=ts + 200, order_update_time_ms=ts + 200,
            ))
            s.flush()
            assert recompute_wallet_balance(s, t) == Decimal("10050")
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"BTCUSDT"}, at_ms=ts + 300, items=[],
        )
        rnd = s.scalar(select(TradingRound).where(TradingRound.trader_id == tid))
        assert rnd is not None and Decimal(rnd.closing_equity or "0") == Decimal("10050")
        close_ev = s.scalar(select(FeedEvent).where(FeedEvent.trader_id == tid, FeedEvent.action == "CLOSE"))
        assert close_ev is not None
        assert Decimal(json.loads(close_ev.payload_json)["estimated_balance"]) == Decimal("10050")

        # Snapshot-fallback close (no order_id, fill_pnl=None): equity stays continuous (10050 + 30 = 10080)
        from app.domain.engine import PositionDelta

        pos_row = Position(
            trader_id=tid, symbol="ETHUSDT", position_side="LONG", lifecycle_id="lc:snap",
            quantity="1", entry_price="100", mark_price="130", leverage="5",
            unrealized_pnl="30", opened_at_ms=ts + 400, updated_at_ms=ts + 400,
        )
        snap_delta = PositionDelta(
            action=EventAction.CLOSE, symbol="ETHUSDT", side="LONG", prev_side="LONG",
            qty_before=Decimal("1"), qty_after=ZERO, price=Decimal("130"),
            entry_price_before=Decimal("100"), entry_price_after=None, leverage=Decimal("5"),
            behavior_tag="全平", unrealized_pnl=Decimal("30"), is_estimated=False, fill_pnl=None, order_id=None,
        )
        eq, refs = equity_at_changes(t, [pos_row], {}, [(ts + 500, snap_delta)])
        assert eq == Decimal("10080")
        assert refs == [Decimal("10080")]


@pytest.mark.asyncio
async def test_b2_initial_backfill_calibrates_after_positions_synced(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ts = now_ms() - 60_000
    minute = (ts // 60_000) * 60_000

    class _OpenBackfillExchange(_EquityStubExchange):
        async def get_positions(self, pid: str, **kw: Any) -> tuple[list[PositionSnapshotItem], set[str], int]:
            self.calls.append("positions")
            return [
                PositionSnapshotItem(
                    "BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("600"),
                    unrealized_pnl=Decimal("500"), notional_value=Decimal("600"), opened_at_ms=ts,
                )
            ], set(), 1

        async def get_mark_price_klines(self, symbol: str, **kw: Any) -> list[list[Any]] | None:
            self.calls.append(f"mark_klines:{symbol}")
            start = int(kw["start_ms"])
            end = int(kw["end_ms"])
            bars = []
            m = (start // 60_000) * 60_000
            while m <= end:
                bars.append([m, "600", "600", "600", "600", "0"])
                m += 60_000
            return bars

    ex = _OpenBackfillExchange()
    ex.detail = {
        "leadPortfolioId": "8800000000000000001",
        "nickname": "Backfill",
        "marginBalance": "10500",  # W=10000 + U=500
        "positionShow": True,
    }
    market = MarkPriceCache()
    market.bulk_update({"BTCUSDT": Decimal("600")})
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, margin="0")
        t.initial_sync_done = False
        tid, pid = t.id, t.portfolio_id
    collector = CollectorService(session_factory, tmp_settings, ex, market)  # type: ignore[arg-type]
    await collector._initial_backfill(tid, pid)

    with session_factory() as s:
        t = s.get(Trader, tid)
        assert t is not None and t.initial_sync_done is True
        assert Decimal(t.wallet_anchor or "0") == Decimal("10000")
        assert Decimal(t.wallet_balance or "0") == Decimal("10000")
        assert Decimal(t.estimated_balance or "0") == Decimal("10500")
        assert ex.calls.count("detail") == 2
        assert minute > 0


def test_b3_segment_shift_uses_s_ms_and_apply_order_back_recovers_entry(
    session_factory: sessionmaker[Session],
) -> None:
    ts = (now_ms() // 60_000) * 60_000
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts - 120_000)
        tid = t.id
        t.last_detail_poll_ms = ts - 120_000
        t.margin_balance = "10000"
        t.margin_balance_changed_at_ms = ts - 120_000
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=ts - 120_000)
        # Deposit +500 at exact midpoint inside window AND another +100 at exact win_end_ms
        s.add(TransferRecord(
            trader_id=tid, source_id="dep-mid", occurred_at_ms=ts - 60_000,
            direction="DEPOSIT", trans_type="LEAD_DEPOSIT", coin="USDT", amount="500",
        ))
        s.add(TransferRecord(
            trader_id=tid, source_id="dep-end", occurred_at_ms=ts,
            direction="DEPOSIT", trans_type="LEAD_DEPOSIT", coin="USDT", amount="100",
        ))
        s.add(Position(
            trader_id=tid, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:b3",
            quantity="1", entry_price="100", mark_price="100", leverage="5",
            unrealized_pnl="0", opened_at_ms=ts - 180_000, updated_at_ms=ts,
        ))
        s.flush()
        segs, _syms, is_flat = build_window_inventory_segments(s, tid, ts - 120_000, ts)
        assert not is_flat
        # Final (t, t, inv) segment appended because dep-end occurred at exact win_end_ms
        assert segs[-1][0] == ts and segs[-1][1] == ts
        mark_series = {"BTCUSDT": [(ts - 120_000, Decimal("100"), Decimal("100")), (ts - 60_000, Decimal("100"), Decimal("100")), (ts, Decimal("100"), Decimal("100"))]}
        # Pre-deposit balance 10000 + 500 + 100 = 10600 (segment 0 shifted by s_ms gets +600!)
        status = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10600"), observed_at_ms=ts,
            mark_series=mark_series, current_marks={"BTCUSDT": Decimal("100")},
            liquidation_buffer=Decimal("5000"), segments=segs, is_flat_window=False,
        )
        assert status != "suspect"
        assert not t.equity_suspect

    # _apply_order_back recovers entry from realized_pnl on full close & flip
    o_long_close = OrderRecord(
        trader_id=tid, source_id="c1", symbol="BTCUSDT", side="SELL", position_side="BOTH",
        executed_qty="2", avg_price="150", quote_value="300", realized_pnl="100",
        order_time_ms=ts, order_update_time_ms=ts,
    )
    inv: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    _apply_order_back(inv, o_long_close)
    assert inv == {("BTCUSDT", "LONG"): (Decimal("2"), Decimal("100"))}

    o_hedge_short_close = OrderRecord(
        trader_id=tid, source_id="c2", symbol="ETHUSDT", side="BUY", position_side="SHORT",
        executed_qty="2", avg_price="80", quote_value="160", realized_pnl="40",
        order_time_ms=ts, order_update_time_ms=ts,
    )
    inv_h: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    _apply_order_back(inv_h, o_hedge_short_close)
    assert inv_h == {("ETHUSDT", "SHORT"): (Decimal("2"), Decimal("100"))}


def test_b4_suspect_recheck_advances_backoff_and_clears_on_delayed_transfer(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms() - 120_000
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts)
        tid = t.id
        t.margin_balance = "10000"
        t.last_detail_poll_ms = ts
        t.margin_balance_changed_at_ms = ts
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=ts)
        s.add(Position(
            trader_id=tid, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:b4",
            quantity="1", entry_price="100", mark_price="100", leverage="5",
            unrealized_pnl="0", opened_at_ms=ts - 10_000, updated_at_ms=ts,
        ))
        s.flush()
        segs_b4 = [(ts, ts + 1000, {("BTCUSDT", "LONG"): (Decimal("1"), Decimal("100"))})]
        m_b4 = {"BTCUSDT": [( (ts // 60_000) * 60_000, Decimal("100"), Decimal("100")), (((ts + 1000) // 60_000) * 60_000, Decimal("100"), Decimal("100"))]}
        # Observation jumps to 10500 without transfer (non-fallback!) -> suspect
        st1 = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10500"), observed_at_ms=ts + 1000,
            mark_series=m_b4, current_marks={"BTCUSDT": Decimal("100")},
            liquidation_buffer=Decimal("5000"), segments=segs_b4, is_flat_window=False,
        )
        assert st1 == "suspect" and t.equity_suspect
        t.last_detail_poll_ms = ts + 1000
        s.flush()
        changed_before = t.margin_balance_changed_at_ms
        snap_count_before = len(s.scalars(select(AccountSnapshot).where(AccountSnapshot.trader_id == tid)).all())
        eq_before = get_sync_state(s, tid, "equity", "live")
        assert eq_before is not None and eq_before.next_due_ms is not None
        # Recheck with SAME marginBalance while transfer still missing -> advances backoff (step 2 = 120s), no dup obs/snap
        st2 = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10500"), observed_at_ms=ts + 61_000,
            mark_series={}, current_marks={}, liquidation_buffer=None, segments=[], is_flat_window=False, recheck=True,
        )
        assert st2 == "suspect" and t.equity_suspect
        assert t.margin_balance_changed_at_ms == changed_before
        assert len(s.scalars(select(AccountSnapshot).where(AccountSnapshot.trader_id == tid)).all()) == snap_count_before
        eq_mid = get_sync_state(s, tid, "equity", "live")
        assert eq_mid is not None and eq_mid.next_due_ms == ts + 61_000 + 120_000
        assert json.loads(eq_mid.cursor_json or "{}")["mismatch_count"] == 1
        assert json.loads(eq_mid.cursor_json or "{}")["backoff_step"] == 2

        # Delayed deposit +500 arrives -> read-only recheck clears suspect
        s.add(TransferRecord(
            trader_id=tid, source_id="delayed-dep", occurred_at_ms=ts + 500,
            direction="DEPOSIT", trans_type="LEAD_DEPOSIT", coin="USDT", amount="500",
        ))
        s.flush()
        st3 = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10500"), observed_at_ms=ts + 181_000,
            mark_series={}, current_marks={}, liquidation_buffer=None, segments=[], is_flat_window=False, recheck=True,
        )
        assert st3 == "provisional"
        assert not t.equity_suspect and t.equity_discrepancy is None
        eq_after = get_sync_state(s, tid, "equity", "live")
        assert eq_after is not None
        cur_after = json.loads(eq_after.cursor_json or "{}")
        assert cur_after["backoff_step"] == 0 and cur_after["mismatch_count"] == 0
        assert eq_after.next_due_ms == ts + 181_000 + max(60, t.equity_interval_seconds) * 1000


def test_b5_settlement_effective_at_not_poll_time_and_honors_partial_updatetime(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms() - 5_000
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts)
        tid = t.id
        s.add_all([
            OrderRecord(trader_id=tid, source_id="s1", symbol="ETHUSDT", side="BUY", position_side="BOTH",
                        executed_qty="2", avg_price="100", quote_value="200", realized_pnl="0",
                        order_time_ms=ts + 100, order_update_time_ms=ts + 100),
            OrderRecord(trader_id=tid, source_id="s2", symbol="ETHUSDT", side="SELL", position_side="BOTH",
                        executed_qty="1", avg_price="150", quote_value="150", realized_pnl="50",
                        order_time_ms=ts + 200, order_update_time_ms=ts + 200),
        ])
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols={"ETHUSDT"}, at_ms=ts + 300, emit_events=False,
            items=[PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("1"), Decimal("100"), Decimal("160"))],
        )
        rebuild_operations(s, t)
        pos = s.scalar(select(Position).where(Position.trader_id == tid, Position.symbol == "ETHUSDT"))
        assert pos is not None
        # Simulate poll advancing position.updated_at_ms far into the future
        pos.updated_at_ms = ts + 500_000
        s.commit()
        ws1 = record_wallet_settlement_for_report(s, tid, {
            "positionId": "p-b5", "symbol": "ETHUSDT", "side": "LONG", "status": "Partially Closed",
            "opened": ts + 100, "updateTime": ts + 250, "closedVolume": "1", "closingPnl": "48",
        })
        assert ws1 is not None and ws1.effective_at_ms == ts + 250
        # Zero-volume funding fee update honors newer updateTime
        ws2 = record_wallet_settlement_for_report(s, tid, {
            "positionId": "p-b5", "symbol": "ETHUSDT", "side": "LONG", "status": "Partially Closed",
            "opened": ts + 100, "updateTime": ts + 40_000, "closedVolume": "1", "closingPnl": "45",
        })
        assert ws2 is not None and ws2.effective_at_ms == ts + 40_000


def test_b6_ingest_transfers_updates_wallet_before_valuation(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms() - 60_000
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="10000", anchor_ms=ts)
        tid = t.id
        t.sync_started_at_ms = ts - 10_000
        t.last_detail_poll_ms = ts
        t.last_position_poll_ms = ts
        s.add(MaintenanceSchedule(symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=ts))
        s.add(Position(
            trader_id=tid, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:b6",
            quantity="1", entry_price="50000", mark_price="50000", leverage="5",
            unrealized_pnl="0", notional_value="50000", opened_at_ms=ts - 1000, updated_at_ms=ts,
        ))
        s.commit()

        # Deposit +10000 AFTER anchor -> post-transfer equity=20000, leverage=2.50 (NOT 5.00!)
        ingest_transfers(
            s, trader_id=tid,
            facts=[TransferFact("b6-live", ts + 5000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("10000"))],
        )
        ev_live = s.scalar(select(FeedEvent).where(FeedEvent.id.like("%b6-live")))
        assert ev_live is not None
        p_live = json.loads(ev_live.payload_json)
        assert Decimal(p_live["estimated_balance"]) == Decimal("20000")
        assert Decimal(p_live["nominal_leverage"]) == Decimal("2.50")

        # Late transfer BEFORE anchor -> must NOT double-mutate cur_margin or emit leverage_cash
        ingest_transfers(
            s, trader_id=tid,
            facts=[TransferFact("b6-late", ts - 100, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("5000"))],
        )
        ev_late = s.scalar(select(FeedEvent).where(FeedEvent.id.like("%b6-late")))
        assert ev_late is not None
        p_late = json.loads(ev_late.payload_json)
        assert "leverage_cash" not in p_late


def test_b8_fallback_point_preserves_existing_state() -> None:
    ts = now_ms()
    obs_fb = CalibrationObservation(ts, Decimal("12000"), [(Decimal("12000"), Decimal("12000"))], ts, Decimal("50000"))
    dec, mismatch = calibrate_wallet(
        current_anchor=Decimal("10000"),
        current_anchor_at_ms=ts - 60_000,
        current_wallet=Decimal("10000"),
        current_lower=Decimal("9950"),
        current_upper=Decimal("10050"),
        new_obs=obs_fb,
        recent_obs=[],
        delta_w_by_obs_as_of={},
        is_flat_window=False,
        streams_complete=True,
        total_notional=Decimal("50000"),
        liquidation_buffer=Decimal("5000"),
        prev_backoff_step=1,
        prev_mismatch_count=1,
        fallback_point=True,
        prev_equity_suspect=False,
        prev_equity_discrepancy=Decimal("0"),
        prev_verified=True,
    )
    assert not dec.equity_suspect
    assert dec.verified is True
    assert dec.status == "verified"
    assert dec.wallet_anchor == Decimal("10000")
    assert dec.wallet_lower == Decimal("9950") and dec.wallet_upper == Decimal("10050")
    assert dec.next_backoff_step == 1
    assert mismatch == 1


@pytest.mark.asyncio
async def test_n1_n2_n3_n4_n5_regressions(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ts = now_ms() - 120_000

    # N3: obs_max_age_ms scales for 3600s interval & flat exact calibration survives 60m+ check
    assert obs_max_age_ms(3600) == 2 * 3600 * 1000 + 15 * 60_000
    obs_flat = CalibrationObservation(ts - 90 * 60_000, Decimal("10000"), [(Decimal("10000"), Decimal("10000"))], ts - 90 * 60_000, ZERO)
    obs_open = CalibrationObservation(ts, Decimal("10100"), [(Decimal("9990"), Decimal("10010"))], ts, Decimal("10000"))
    dec_flat, _ = calibrate_wallet(
        current_anchor=Decimal("10000"), current_anchor_at_ms=ts - 90 * 60_000,
        current_wallet=Decimal("10000"), current_lower=Decimal("10000"), current_upper=Decimal("10000"),
        new_obs=obs_open, recent_obs=[obs_flat], delta_w_by_obs_as_of={},
        is_flat_window=False, streams_complete=True, total_notional=Decimal("10000"), liquidation_buffer=Decimal("5000"),
        prev_verified=True, now_ms_val=ts, max_obs_age_ms=obs_max_age_ms(300),
    )
    assert dec_flat.verified and dec_flat.status == "verified"

    # N3/B8 interaction: startup_fallback produces None bounds and 1 real observation stays provisional
    obs_startup_fb = CalibrationObservation(
        ts - 60_000, Decimal("10050"), [(Decimal("10050"), Decimal("10050"))], ts - 60_000, Decimal("10000"),
    )
    dec_startup, _ = calibrate_wallet(
        current_anchor=None, current_anchor_at_ms=None,
        current_wallet=None, current_lower=None, current_upper=None,
        new_obs=obs_startup_fb, recent_obs=[], delta_w_by_obs_as_of={},
        is_flat_window=False, streams_complete=True, total_notional=Decimal("10000"),
        liquidation_buffer=Decimal("5000"), fallback_point=True,
    )
    assert dec_startup.wallet_anchor == Decimal("10050")
    assert dec_startup.wallet_lower is None and dec_startup.wallet_upper is None
    assert dec_startup.verified is False and dec_startup.status == "provisional"
    assert dec_startup.reason == "startup_fallback"

    obs_real = CalibrationObservation(
        ts, Decimal("10000"), [(Decimal("9940"), Decimal("10060"))], ts, Decimal("10000"),
    )
    dec_after_fb, _ = calibrate_wallet(
        current_anchor=dec_startup.wallet_anchor, current_anchor_at_ms=dec_startup.wallet_anchor_at_ms,
        current_wallet=dec_startup.wallet_anchor, current_lower=dec_startup.wallet_lower,
        current_upper=dec_startup.wallet_upper,
        new_obs=obs_real, recent_obs=[], delta_w_by_obs_as_of={},
        is_flat_window=False, streams_complete=True, total_notional=Decimal("10000"),
        liquidation_buffer=Decimal("5000"), prev_verified=False,
    )
    assert dec_after_fb.verified is False and dec_after_fb.status == "provisional"
    assert dec_after_fb.wallet_lower == Decimal("9940") and dec_after_fb.wallet_upper == Decimal("10060")

    # N2: provisional lower equity <= 0 treats upper risk bound as +inf
    with session_factory() as s:
        t = _make_trader(s, wallet_anchor="1000", anchor_ms=ts - 10_000)
        tid = t.id
        t.wallet_lower = "-100"  # eq_low <= 0
        t.wallet_upper = "2000"  # lev_low = 12000 / 2000 = 6x (>= 5x trigger!)
        t.last_detail_poll_ms = ts - 1000
        t.last_position_poll_ms = ts - 1000
        s.add(MaintenanceSchedule(symbol="BTCUSDT", tiers_json='[["0","1000000","0.005","0"]]', fetched_at_ms=ts))
        s.commit()
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=ts,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("12000"), Decimal("12000"))],
        )
        lev_rule = s.get(RiskRule, "rule:nominal_leverage")
        assert lev_rule is not None
        rs = s.scalar(select(RiskState).where(RiskState.trader_id == tid, RiskState.rule_id == lev_rule.id))
        assert rs is not None and rs.triggered is True
        # Drop notional to 1000 (lev_low = 0.5x <= recover), still cannot recover while eq_low <= 0!
        ingest_position_snapshot(
            s, trader_id=tid, one_way_symbols=set(), at_ms=ts + 1000,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("1000"), Decimal("1000"))],
        )
        s.refresh(rs)
        assert rs.triggered is True

        # N5a: publish_event_in_tx with existing is not None and not requeue_sent skips new target OutboxTask
        ev = publish_event_in_tx(
            s, trader=t, event_id="evt:n5a", primary_topic="position", matched_topics=["position"],
            action="OPEN", title="t", summary="s1", occurred_at_ms=ts,
        )
        s.add(NotificationTarget(
            id="tg-late", channel="telegram", label="Late", destination="999", enabled=True,
            default_position=True, default_funds=True, default_risk=True, created_at_ms=ts,
        ))
        s.commit()
        publish_event_in_tx(
            s, trader=t, event_id=ev.id, primary_topic="position", matched_topics=["position"],
            action="OPEN", title="t", summary="s2", occurred_at_ms=ts, revise=True, requeue_sent=False,
        )
        s.commit()
        assert s.scalar(select(OutboxTask).where(OutboxTask.event_id == ev.id, OutboxTask.target_id == "tg-late")) is None

    # N1: historical order backfill deducts opening_balance only for ut <= wallet_anchor_at_ms
    ex = _EquityStubExchange()
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, tid="binance:8800000000000000002", wallet_anchor="10000", anchor_ms=ts + 500)
        tid2, pid2 = t.id, t.portfolio_id
        rnd = TradingRound(
            trader_id=tid2, started_at_ms=ts, opening_balance="10000", estimated_at_ms=ts + 1000,
        )
        s.add(rnd)
        t.current_round = rnd
        advance_sync_state(s, tid2, "orders", "live", next_due_ms=ts + 9_999_999, at_ms=ts)
    ex.order_pages = [(
        [
            {"symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "executedQty": "1",
             "avgPrice": "120", "totalPnl": "20", "orderTime": ts + 100, "orderUpdateTime": ts + 100},
            {"symbol": "BTCUSDT", "side": "SELL", "positionSide": "BOTH", "executedQty": "1",
             "avgPrice": "130", "totalPnl": "30", "orderTime": ts + 800, "orderUpdateTime": ts + 800},
        ],
        None,
    )]
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]
    # N5b: force=True clears stale future SyncState('orders', 'live').next_due_ms
    await collector._sync_orders(tid2, pid2, max_pages=1, head_only=True, force=True)
    with session_factory() as s:
        rnd_after = s.scalar(select(TradingRound).where(TradingRound.trader_id == tid2))
        assert rnd_after is not None and Decimal(rnd_after.opening_balance or "0") == Decimal("9980")
        ord_st = get_sync_state(s, tid2, "orders", "live")
        assert ord_st is not None and ord_st.next_due_ms is None

    # N4: total_notional across window segments uses max (not sum)
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, tid="binance:8800000000000000003", wallet_anchor="10000", anchor_ms=ts)
        tid3 = t.id
        t.margin_balance = "10000"
        advance_sync_state(s, tid3, "orders", "backfill", coverage="complete", at_ms=ts)
        segs = [
            (ts, ts + 30_000, {("BTCUSDT", "LONG"): (Decimal("2"), Decimal("100"))}),  # notional 200
            (ts + 30_000, ts + 60_000, {("BTCUSDT", "LONG"): (Decimal("1"), Decimal("100"))}),  # notional 100
        ]
        m_series = {
            "BTCUSDT": [
                ((ts // 60_000) * 60_000, Decimal("100"), Decimal("100")),
                (((ts + 60_000) // 60_000) * 60_000, Decimal("100"), Decimal("100")),
            ]
        }
        apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10000"), observed_at_ms=ts + 60_000,
            mark_series=m_series, current_marks={"BTCUSDT": Decimal("100")},
            liquidation_buffer=Decimal("5000"), segments=segs, is_flat_window=False,
        )
        s.flush()
        eq_st = get_sync_state(s, tid3, "equity", "live")
        assert eq_st is not None
        obs = json.loads(eq_st.cursor_json or "{}")["obs"]
        assert Decimal(obs[-1]["total_notional"]) == Decimal("200")


@pytest.mark.asyncio
async def test_b2_hidden_position_retry_does_not_anchor_margin_as_wallet(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ts = now_ms() - 30 * 60_000

    class _HiddenRetryExchange(_EquityStubExchange):
        def __init__(self) -> None:
            super().__init__()
            self.order_attempts = 0

        async def get_order_history(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], str | None, int, int]:
            self.calls.append("orders")
            self.order_attempts += 1
            if self.order_attempts == 1:
                raise RateLimitError("limited", code="11012005", per_portfolio=True)
            return [
                {
                    "symbol": "BTCUSDT", "side": "BUY", "positionSide": "BOTH",
                    "executedQty": "1", "avgPrice": "348030", "totalPnl": "0",
                    "orderTime": ts, "orderUpdateTime": ts,
                }
            ], None, 1, 1

        async def get_position_history(self, pid: str, **kw: Any) -> tuple[list[dict[str, Any]], int, int]:
            self.calls.append("position_history")
            return [
                {
                    "positionId": "hid-1", "symbol": "BTCUSDT", "side": "LONG",
                    "status": "Partially Closed", "opened": ts, "updateTime": ts + 1000,
                    "maxOpenInterest": "1", "closedVolume": "0", "avgCost": "348030",
                    "isolated": False,
                }
            ], 1, 1

        async def get_mark_price_klines(self, symbol: str, **kw: Any) -> list[list[Any]] | None:
            self.calls.append(f"mark_klines:{symbol}")
            start = int(kw["start_ms"])
            end = int(kw["end_ms"])
            bars = []
            m = (start // 60_000) * 60_000
            while m <= end:
                bars.append([m, "100000", "100000", "100000", "100000", "0"])
                m += 60_000
            return bars

    ex = _HiddenRetryExchange()
    ex.detail = {
        "leadPortfolioId": "8800000000000000009",
        "nickname": "HiddenRetry",
        "marginBalance": "98608.68",  # W=346638.68 + U=-248030
        "positionShow": False,
    }
    market = MarkPriceCache()
    market.bulk_update({"BTCUSDT": Decimal("100000")})
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, tid="binance:8800000000000000009", pos_show=False, margin="0")
        t.initial_sync_done = False
        tid, pid = t.id, t.portfolio_id

    collector = CollectorService(session_factory, tmp_settings, ex, market)  # type: ignore[arg-type]

    # Attempt 1: _sync_orders fails with 11012005 -> _sync_positions fails -> MUST NOT set wallet_anchor
    await collector._initial_backfill(tid, pid)
    with session_factory() as s:
        t = s.get(Trader, tid)
        assert t is not None
        assert t.initial_sync_done is False
        assert t.wallet_anchor is None

    # Clear backoff so attempt 2 runs immediately in test
    with session_factory() as s, immediate_transaction(s):
        st = get_sync_state(s, tid, "orders", "live")
        if st is not None:
            st.next_due_ms = None

    # Attempt 2: cached identical marginBalance, orders & hidden positions now succeed
    await collector._initial_backfill(tid, pid)
    with session_factory() as s:
        t = s.get(Trader, tid)
        assert t is not None
        assert t.initial_sync_done is True
        assert t.wallet_anchor is not None
        assert abs(Decimal(t.wallet_balance or "0") - Decimal("346638.68")) <= Decimal("1")
        assert abs(Decimal(t.estimated_balance or "0") - Decimal("98608.68")) <= Decimal("1")


@pytest.mark.asyncio
async def test_b4_recheck_network_failure_advances_backoff_and_handles_missing_state(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    from app.domain.equity import RECHECK_BACKOFF_MS
    from app.ports.exchange import SourceUnavailableError

    class _FailingDetailExchange(_EquityStubExchange):
        async def get_detail(self, pid: str, **kw: Any) -> tuple[dict[str, Any], int]:
            self.calls.append("detail")
            raise SourceUnavailableError("network down")

    ex = _FailingDetailExchange()
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, tid="binance:8800000000000000010", pos_show=True)
        tid, pid = t.id, t.portfolio_id
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]

    # Case 1: SyncState('equity', 'live') is absent -> no crash, returns (pos_show, False)
    pos_show, ok = await collector._sync_detail(tid, pid, recheck=True)
    assert pos_show is True and ok is False
    with session_factory() as s:
        assert get_sync_state(s, tid, "equity", "live") is None

    # Case 2: SyncState('equity', 'live') present with backoff_step=1, mismatch_count=1, obs=[...]
    obs_list = [{"as_of_ms": 1234, "raw_margin": "10000"}]
    with session_factory() as s, immediate_transaction(s):
        advance_sync_state(
            s, tid, "equity", "live",
            cursor={"backoff_step": 1, "mismatch_count": 1, "obs": obs_list},
            at_ms=now_ms(),
        )
    before = now_ms()
    pos_show2, ok2 = await collector._sync_detail(tid, pid, recheck=True)
    after = now_ms()
    assert pos_show2 is True and ok2 is False
    with session_factory() as s:
        st = get_sync_state(s, tid, "equity", "live")
        assert st is not None and st.next_due_ms is not None
        assert before + RECHECK_BACKOFF_MS[1] <= st.next_due_ms <= after + RECHECK_BACKOFF_MS[1]
        cur = json.loads(st.cursor_json or "{}")
        assert cur["backoff_step"] == 2
        assert cur["mismatch_count"] == 1
        assert cur["obs"] == obs_list


@pytest.mark.asyncio
async def test_mark_kline_cache_eviction_and_no_current_minute_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import equity as eq_mod

    minute_ms = 60_000
    t0 = 1_700_000_000_000 // minute_ms * minute_ms
    old_min = t0 - 3 * 3_600_000
    start_req = t0 - 15 * minute_ms
    now_ref = {"ms": t0 + 15_000}
    monkeypatch.setattr(eq_mod, "now_ms", lambda: now_ref["ms"])

    class _KlineSeqExchange(_EquityStubExchange):
        def __init__(self) -> None:
            super().__init__()
            self.fetch_calls = 0
            self.limits: list[int] = []

        async def get_mark_price_klines(self, symbol: str, **kw: Any) -> list[list[Any]] | None:
            self.fetch_calls += 1
            start_ms = int(kw["start_ms"])
            end_ms = int(kw["end_ms"])
            limit = int(kw["limit"])
            self.limits.append(limit)
            bars: list[list[Any]] = []
            m = (start_ms // minute_ms) * minute_ms
            while m <= end_ms:
                if self.fetch_calls == 1:
                    if m < t0:
                        bars.append([m, "100", "105", "95", "102", "0"])
                    elif m == t0:
                        bars.append([t0, "102", "103", "101", "102", "0"])  # partial current minute
                elif m == t0:
                    bars.append([t0, "102", "112", "90", "108", "0"])  # finalized complete bar once minute closed
                m += minute_ms
            return [b for b in bars if start_ms <= int(b[0]) <= end_ms][:limit]

    ex = _KlineSeqExchange()
    cache: dict[tuple[str, int], tuple[Decimal, Decimal]] = {
        ("BTCUSDT", old_min): (Decimal("50"), Decimal("60")),
        ("BTCUSDT", t0 - 60 * minute_ms): (Decimal("90"), Decimal("95")),
    }
    # Pre-populate an interior cached block (T-6..T-1) while requesting [T-15..T]
    for k in range(1, 7):
        cache[("BTCUSDT", t0 - k * minute_ms)] = (Decimal("95"), Decimal("105"))

    res1 = await eq_mod.fetch_mark_klines_for_window(
        {"BTCUSDT"}, start_req, t0 + 10_000, ex, MarkPriceCache(), cache,  # type: ignore[arg-type]
    )
    # (a) >2h old entry evicted, 1h old entry retained
    assert ("BTCUSDT", old_min) not in cache
    assert ("BTCUSDT", t0 - 60 * minute_ms) in cache
    # (b) interior cached gap still requests full span limit so neither T-15 nor T is truncated
    assert ex.limits[0] >= 16
    assert cache[("BTCUSDT", start_req)] == (Decimal("95"), Decimal("105"))
    assert ("BTCUSDT", t0) not in cache
    assert len(res1["BTCUSDT"]) == 16
    assert res1["BTCUSDT"][0] == (start_req, Decimal("95"), Decimal("105"))
    assert res1["BTCUSDT"][-1] == (t0, Decimal("101"), Decimal("103"))

    # (c) advance clock past minute close -> fetches finalized complete bar instead of partial bar
    now_ref["ms"] = t0 + minute_ms + 5_000
    res2 = await eq_mod.fetch_mark_klines_for_window(
        {"BTCUSDT"}, start_req, t0 + 10_000, ex, MarkPriceCache(), cache,  # type: ignore[arg-type]
    )
    assert ex.fetch_calls == 2
    assert cache[("BTCUSDT", t0)] == (Decimal("90"), Decimal("112"))
    assert len(res2["BTCUSDT"]) == 16
    assert res2["BTCUSDT"][0] == (start_req, Decimal("95"), Decimal("105"))
    assert res2["BTCUSDT"][-1] == (t0, Decimal("90"), Decimal("112"))


def test_partial_kline_failure_triggers_fallback_point(
    session_factory: sessionmaker[Session],
) -> None:
    ts = now_ms()
    segs: list[tuple[int, int, dict[tuple[str, str], tuple[Decimal, Decimal]]]] = [
        (ts - 60_000, ts - 30_000, {}),  # Segment 1 flat
        (ts - 30_000, ts, {("BTCUSDT", "LONG"): (Decimal("1"), Decimal("100"))}),  # Segment 2 open
    ]

    # Case 1: existing anchored trader preserves anchor/bounds and does NOT falsely set equity_suspect=True
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(
            s, tid="binance:8800000000000000021", wallet_anchor="10000", anchor_ms=ts - 120_000,
        )
        t.wallet_lower = "9980"
        t.wallet_upper = "10020"
        t.margin_balance = "10000"
        t.last_detail_poll_ms = ts - 60_000
        advance_sync_state(s, t.id, "orders", "backfill", coverage="complete", at_ms=ts - 60_000)
        advance_sync_state(s, t.id, "equity", "live", cursor={"verified": True, "bounds_at_ms": ts - 60_000}, at_ms=ts - 60_000)
        s.add(Position(
            trader_id=t.id, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:fb-anc",
            quantity="1", entry_price="100", mark_price="120", leverage="5",
            unrealized_pnl="20", opened_at_ms=ts - 30_000, updated_at_ms=ts,
        ))
        s.flush()
        status = apply_margin_balance_observation(
            s, t, raw_margin_balance=Decimal("10500"), observed_at_ms=ts,
            mark_series={}, current_marks={"BTCUSDT": Decimal("120")},
            liquidation_buffer=Decimal("5000"), segments=segs, is_flat_window=False,
        )
        assert status == "verified"
        assert not t.equity_suspect
        assert t.wallet_anchor == "10000"
        assert t.wallet_lower == "9980" and t.wallet_upper == "10020"

    # Case 2: startup trader (no prior anchor) falls back to startup_fallback with None bounds
    with session_factory() as s, immediate_transaction(s):
        t2 = _make_trader(s, tid="binance:8800000000000000022", wallet_anchor=None, anchor_ms=None)
        advance_sync_state(s, t2.id, "orders", "backfill", coverage="complete", at_ms=ts - 60_000)
        s.add(Position(
            trader_id=t2.id, symbol="BTCUSDT", position_side="LONG", lifecycle_id="lc:fb-start",
            quantity="1", entry_price="100", mark_price="120", leverage="5",
            unrealized_pnl="20", opened_at_ms=ts - 30_000, updated_at_ms=ts,
        ))
        s.flush()
        status2 = apply_margin_balance_observation(
            s, t2, raw_margin_balance=Decimal("10020"), observed_at_ms=ts,
            mark_series={}, current_marks={"BTCUSDT": Decimal("120")},
            liquidation_buffer=Decimal("5000"), segments=segs, is_flat_window=False,
        )
        assert status2 == "provisional"
        assert t2.wallet_anchor == "10000"
        assert t2.wallet_lower is None and t2.wallet_upper is None
        snap = s.scalar(
            select(AccountSnapshot).where(AccountSnapshot.trader_id == t2.id, AccountSnapshot.reason == "calibration")
        )
        assert snap is not None
        snap_data = json.loads(snap.data_json)
        assert snap_data["reason"] == "startup_fallback"
        assert snap_data["fallback_point"] is True


@pytest.mark.asyncio
async def test_force_refresh_clears_perf_next_due_after_poll_live(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    ex = _EquityStubExchange()
    ts = now_ms()
    with session_factory() as s, immediate_transaction(s):
        t = _make_trader(s, tid="binance:8800000000000000023")
        tid = t.id
        t.force_refresh_requested_at_ms = ts
        t.last_position_poll_ms = ts - 1000
        t.last_detail_poll_ms = ts - 1000
        t.last_order_poll_ms = ts - 1000
        t.last_transfer_poll_ms = ts - 1000
        t.last_copier_poll_ms = ts
        advance_sync_state(s, tid, "orders", "backfill", coverage="complete", at_ms=ts - 5000)
        advance_sync_state(
            s, tid, "performance", "backfill",
            next_due_ms=ts + 15 * 60_000, at_ms=ts - 5000,
        )
    collector = CollectorService(session_factory, tmp_settings, ex, MarkPriceCache())  # type: ignore[arg-type]
    await collector.poll_live(tid)
    with session_factory() as s:
        t = s.get(Trader, tid)
        assert t is not None and t.force_refresh_requested_at_ms is None
        perf_state = get_sync_state(s, tid, "performance", "backfill")
        assert perf_state is not None and perf_state.next_due_ms == 0

    ex.calls.clear()
    await collector.poll_backfill(tid)
    assert "chart" in ex.calls
    assert any(c.startswith("performance:") for c in ex.calls)
