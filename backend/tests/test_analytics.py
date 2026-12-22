from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.domain.analytics import (
    ClosedPositionRow,
    CopierLifecycleRow,
    DailyPoint,
    TransferSummaryRow,
    aggregate_copyist_cohorts,
    aggregate_entry_hours,
    aggregate_mfe_mae,
    aggregate_symbol_pnl,
    apply_twr_drawdown,
    compute_drawdown_zones,
    compute_in_position_deposit_stats,
    compute_locked_denominator_roi,
)
from app.domain.replay import reconstruct_hidden_positions
from app.domain.types import TZ_UTC8
from app.domain.valuation import compute_excursion_from_klines
from app.models import CopyistLifecycle, Trader
from app.services.ingest import ingest_copyist_snapshot


def test_locked_denominator_and_in_position_deposit_ratio() -> None:
    locked = compute_locked_denominator_roi(
        pnl=Decimal("10000"),
        displayed_roi_pct=Decimal("1000"),
        current_balance=Decimal("5000"),
        peak_balance=Decimal("20000"),
        total_deposits=Decimal("25000"),
    )
    assert locked["implied_denominator"] == "1000"
    assert locked["roi_on_peak_pct"] == "50"
    assert locked["roi_on_deposits_pct"] == "40"

    stats = compute_in_position_deposit_stats(
        [
            TransferSummaryRow(1000, "DEPOSIT", "LEAD_INVEST", Decimal("1000"), None, False),
            TransferSummaryRow(2000, "DEPOSIT", "LEAD_DEPOSIT", Decimal("2000"), Decimal("-500"), True),
            TransferSummaryRow(3000, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1000"), Decimal("-700"), True),
            TransferSummaryRow(4000, "WITHDRAW", "LEAD_WITHDRAW", Decimal("500"), Decimal("0"), False),
        ]
    )
    assert stats["total_deposit"] == "4000"
    assert stats["underwater_deposit"] == "3000"
    assert stats["in_position_deposit_ratio_pct"] == "75"
    assert stats["averaging_rounds"] == 1


def test_arbitrary_symbols_and_utc8_histogram() -> None:
    open_22 = int(datetime(2026, 12, 18, 22, 30, tzinfo=TZ_UTC8).timestamp() * 1000)
    rows = [
        ClosedPositionRow("SOXLUSDT", "LONG", open_22, open_22 + 3600_000, Decimal("500"), Decimal("10"), Decimal("-2"), Decimal("0.5")),
        ClosedPositionRow("KORUUSDT", "SHORT", open_22, open_22 + 3600_000, Decimal("-120"), Decimal("2"), Decimal("-15"), Decimal("-0.6")),
        ClosedPositionRow("ANTHROPICUSDT", "LONG", open_22, open_22 + 3600_000, Decimal("300"), Decimal("8"), Decimal("-12"), Decimal("0.7")),
    ]
    sym_pnl = aggregate_symbol_pnl(rows)
    syms = {r["symbol"] for r in sym_pnl}
    assert syms == {"SOXLUSDT", "KORUUSDT", "ANTHROPICUSDT"}

    hist = aggregate_entry_hours(rows)
    hours = cast(list[dict[str, int]], hist["hours"])
    h22 = next(h for h in hours if h["hour"] == 22)
    assert h22["count"] == 3

    mfe = aggregate_mfe_mae(rows)
    assert mfe["sample_count"] == 3
    assert "K 线" in str(mfe["sampling_note"])

    # Timezone shift: UTC+8 22:30 -> UTC 14:30
    hist_utc = aggregate_entry_hours(rows, tz_name="UTC")
    assert hist_utc["timezone"] == "UTC"
    hours_utc = cast(list[dict[str, int]], hist_utc["hours"])
    h14 = next(h for h in hours_utc if h["hour"] == 14)
    assert h14["count"] == 3


def test_twr_drawdown_ignores_profit_withdrawals_and_spans_peak_to_trough() -> None:
    pts = apply_twr_drawdown(
        [
            DailyPoint("2026-12-01", Decimal("1000"), Decimal("10000"), Decimal("0"), Decimal("0"), Decimal("0")),
            # Made +5000 profit and withdrew 10000 -> drawdown MUST be 0%!
            DailyPoint("2026-12-02", Decimal("6000"), Decimal("5000"), Decimal("0"), Decimal("10000"), Decimal("0")),
            # Lost -2500 on 5000 balance (1-day drop of -50%) -> drawdown 50%
            DailyPoint("2026-12-03", Decimal("3500"), Decimal("2500"), Decimal("0"), Decimal("0"), Decimal("0")),
            # Recovered +3000 on 2500 balance -> back to new peak, drawdown 0%
            DailyPoint("2026-12-04", Decimal("6500"), Decimal("5500"), Decimal("0"), Decimal("0"), Decimal("0")),
        ]
    )
    assert pts[1].drawdown_from_peak_pct == Decimal("0")
    assert pts[2].drawdown_from_peak_pct == Decimal("50")
    assert pts[3].drawdown_from_peak_pct == Decimal("0")
    zones = compute_drawdown_zones(pts, threshold_pct=Decimal("15"))
    assert len(zones) == 1
    assert zones[0]["start_date"] == "2026-12-02"
    assert zones[0]["end_date"] == "2026-12-03"


def test_kline_excursion_computation() -> None:
    klines = [
        [1000, "100", "110", "95", "105"],
        [2000, "105", "108", "90", "102"],
    ]
    res = compute_excursion_from_klines(
        klines=klines, side="LONG", avg_cost=Decimal("100"), quantity=Decimal("10"), leverage=Decimal("5")
    )
    assert res is not None
    mfe_pct, mfe_pnl, mfe_ts, mae_pct, mae_pnl, mae_ts = res
    assert mfe_pct == Decimal("50")
    assert mfe_pnl == Decimal("100")
    assert mfe_ts == 1000
    assert mae_pct == Decimal("-50")
    assert mae_pnl == Decimal("-100")
    assert mae_ts == 2000


def test_copyist_partial_snapshot_skips_diff(session_factory: sessionmaker[Session]) -> None:
    tid = "binance:1001"
    with session_factory() as s:
        s.add(Trader(id=tid, portfolio_id="1001", nickname="T", sync_started_at_ms=100, created_at_ms=100))
        s.commit()
        assert ingest_copyist_snapshot(
            s,
            trader_id=tid,
            captured_at_ms=1000,
            rows=[
                {"copyPortfolioId": "c1", "nickname": "A", "totalPnl": "100", "totalRoi": "10", "createTime": 500},
                {"copyPortfolioId": "c2", "nickname": "B", "totalPnl": "-50", "totalRoi": "-5", "createTime": 600},
            ],
            is_complete=True,
        )
        # Incomplete snapshot missing c2 must NOT mark c2 as exited
        assert not ingest_copyist_snapshot(
            s,
            trader_id=tid,
            captured_at_ms=2000,
            rows=[{"copyPortfolioId": "c1", "nickname": "A", "totalPnl": "120", "totalRoi": "12", "createTime": 500}],
            is_complete=False,
        )
        c2 = s.scalar(select(CopyistLifecycle).where(CopyistLifecycle.copy_portfolio_id == "c2"))
        assert c2 is not None and c2.status == "active"

        # Complete snapshot missing c2 marks c2 exited
        assert ingest_copyist_snapshot(
            s,
            trader_id=tid,
            captured_at_ms=3000,
            rows=[{"copyPortfolioId": "c1", "nickname": "A", "totalPnl": "120", "totalRoi": "12", "createTime": 500}],
            is_complete=True,
        )
        c2 = s.scalar(select(CopyistLifecycle).where(CopyistLifecycle.copy_portfolio_id == "c2"))
        assert c2 is not None and c2.status == "exited"

        # Complete empty snapshot clears remaining active copiers (P1-17)
        assert ingest_copyist_snapshot(
            s,
            trader_id=tid,
            captured_at_ms=4000,
            rows=[],
            is_complete=True,
        )
        c1 = s.scalar(select(CopyistLifecycle).where(CopyistLifecycle.copy_portfolio_id == "c1"))
        assert c1 is not None and c1.status == "exited"

    coh = aggregate_copyist_cohorts(
        rows=[CopierLifecycleRow("c1", "active", 500, Decimal("120"), Decimal("12"))],
        end_ms=4000,
        days=7,
        observation_start_ms=1000,
    )
    assert "Top N" in str(coh["coverage_note"])
    assert coh["observation_start_at"] is not None


def test_reconstruct_hidden_positions_from_orders() -> None:
    # 1. Brand-new ANTUSDT with 0 sells (absent from position-history)
    # 2. Swung BTCUSDT (Partially Closed: maxOI=20, closedVol=8, net replay = +20, NOT 12)
    # 3. Truncated OLDUSDT whose first order equals oldest_order_ms and has no anchor -> ignored
    ph = [
        {
            "symbol": "BTCUSDT",
            "status": "Partially Closed",
            "side": "LONG",
            "opened": 2000,
            "avgCost": "44800",
            "maxOpenInterest": "20",
            "closedVolume": "8",
            "leverage": "20",
            "isolated": "cross",
        }
    ]
    orders = [
        {"id": 1, "symbol": "OLDUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "50", "avg_price": "10", "order_update_time_ms": 1000},
        {"id": 2, "symbol": "BTCUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "15", "avg_price": "44500", "order_update_time_ms": 2000},
        {"id": 3, "symbol": "BTCUSDT", "side": "SELL", "position_side": "BOTH", "executed_qty": "8", "avg_price": "45000", "order_update_time_ms": 2500},
        {"id": 4, "symbol": "BTCUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "13", "avg_price": "45100", "order_update_time_ms": 3000},
        {"id": 5, "symbol": "ANTUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "1000", "avg_price": "143.5", "order_update_time_ms": 5000},
        {"id": 6, "symbol": "ANTUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "100", "avg_price": "147.225", "order_update_time_ms": 6000},
    ]
    marks = {"BTCUSDT": Decimal("45500"), "ANTUSDT": Decimal("145"), "OLDUSDT": Decimal("12")}
    items, one_way = reconstruct_hidden_positions(ph, marks, orders=orders, oldest_order_ms=1000)
    by_sym = {i.symbol: i for i in items}

    assert "OLDUSDT" not in by_sym
    assert "ANTUSDT" in by_sym and "ANTUSDT" in one_way
    ant = by_sym["ANTUSDT"]
    assert ant.position_side == "LONG"
    assert ant.quantity == Decimal("1100")
    assert ant.leverage == Decimal("1")
    expected_avg = (Decimal("1000") * Decimal("143.5") + Decimal("100") * Decimal("147.225")) / Decimal("1100")
    assert ant.entry_price == expected_avg

    assert "BTCUSDT" in by_sym
    btc = by_sym["BTCUSDT"]
    assert btc.position_side == "LONG"
    assert btc.quantity == Decimal("20")
    # P0-1: Prefer replayed moving-avg entry ((7*44500 + 13*45100)/20 = 44890) over pc.avgCost (44800)
    assert btc.entry_price == Decimal("44890")
    assert btc.leverage == Decimal("20")

    # P0-1 fallback + P1-3: When orders are truncated before pc.opened and closedVol >= maxOI, do NOT fabricate 25%
    ph_trunc = [
        {
            "symbol": "ETHUSDT",
            "status": "Partially Closed",
            "side": "LONG",
            "opened": 500,
            "avgCost": "3000",
            "maxOpenInterest": "10",
            "closedVolume": "11",
            "leverage": "10",
        }
    ]
    untrusted: set[str] = set()
    t_items, _ = reconstruct_hidden_positions(ph_trunc, {"ETHUSDT": Decimal("3100")}, orders=[], oldest_order_ms=1000, untrusted_out=untrusted)
    assert t_items == []
    assert "ETHUSDT" in untrusted


@pytest.mark.parametrize("has_partial", [True, False])
def test_hidden_replay_stops_at_independent_soxl_cycle(has_partial: bool) -> None:
    symbol = "SOXLUSDT"
    history = [{"symbol": symbol, "status": "Partially Closed", "side": "SHORT", "opened": 5000}]
    # The first closed cycle is missing 1,000 buys. Its last order settled late,
    # before a separate, fully closed short and the current position.
    fills = [
        (1000, 1000, "SELL", "20965.1", "42"),
        (1900, 2100, "BUY", "19965.1", "43"),
        (3000, 3000, "SELL", "5000", "44"),
        (4000, 4000, "BUY", "5000", "43"),
        (5000, 5000, "SELL", "10000", "44.9"),
        (5100, 5100, "SELL", "10000", "44.947784"),
        (5200, 5200, "BUY", "4000", "44"),
    ]
    orders = [
        {
            "symbol": symbol, "position_side": "BOTH", "side": side, "executed_qty": qty,
            "avg_price": price, "order_time_ms": placed, "order_update_time_ms": updated,
        }
        for placed, updated, side, qty, price in fills
    ]
    untrusted: set[str] = set()
    items, one_way = reconstruct_hidden_positions(
        history if has_partial else [], {}, orders=orders, oldest_order_ms=1000,
        closed_windows_by_symbol={symbol: [(1000, 2000, "SHORT"), (3000, 4000, "SHORT")]},
        last_all_closed_by_symbol={symbol: 4000}, untrusted_out=untrusted,
    )
    (position,) = items
    assert position.quantity == Decimal("16000")
    assert position.position_side == "SHORT"
    assert position.entry_price == Decimal("44.923892")
    assert position.opened_at_ms == 5000
    assert one_way == {symbol}
    assert not untrusted


@pytest.mark.parametrize("has_partial", [True, False])
def test_hidden_replay_clears_residual_before_same_ms_reopen(has_partial: bool) -> None:
    symbol = "SOXLUSDT"
    history = [{"symbol": symbol, "status": "Partially Closed", "side": "SHORT", "opened": 2000}]
    orders = [
        {"symbol": symbol, "side": "SELL", "executed_qty": "2000", "avg_price": "42", "order_update_time_ms": 1000},
        {"symbol": symbol, "side": "SELL", "executed_qty": "16000", "avg_price": "45", "order_update_time_ms": 2000},
        {"symbol": symbol, "side": "BUY", "executed_qty": "1000", "avg_price": "41", "order_update_time_ms": 2000, "realized_pnl": "1000"},
    ]
    items, _ = reconstruct_hidden_positions(
        history if has_partial else [], {}, orders=orders,
        closed_windows_by_symbol={symbol: [(1000, 2000, "SHORT")]},
    )
    (position,) = items
    assert position.quantity == Decimal("16000")
    assert position.position_side == "SHORT"
    assert position.entry_price == Decimal("45")
    assert position.opened_at_ms == 2000


@pytest.mark.parametrize("has_partial", [True, False])
def test_hidden_replay_matches_opening_fill_one_ms_before_position_timestamp(has_partial: bool) -> None:
    symbol = "SOXLUSDT"
    history = [{"symbol": symbol, "status": "Partially Closed", "side": "LONG", "opened": 1000}]
    orders = [
        {"symbol": symbol, "side": "BUY", "executed_qty": "500", "avg_price": "39", "order_update_time_ms": 999},
        {"symbol": symbol, "side": "SELL", "executed_qty": "250", "avg_price": "40", "order_update_time_ms": 1500},
        {"symbol": symbol, "side": "SELL", "executed_qty": "250", "avg_price": "41", "order_update_time_ms": 2000},
    ]
    items, _ = reconstruct_hidden_positions(
        history if has_partial else [], {}, orders=orders[:2] if has_partial else orders,
        closed_windows_by_symbol={} if has_partial else {symbol: [(1000, 2000, "LONG")]},
    )
    if has_partial:
        (position,) = items
        assert position.position_side == "LONG"
        assert position.quantity == Decimal("250")
        assert position.entry_price == Decimal("39")
    else:
        assert items == []


def test_hidden_replay_excludes_previous_close_one_ms_before_open() -> None:
    symbol = "SOXLUSDT"
    items, _ = reconstruct_hidden_positions(
        [{"symbol": symbol, "status": "Partially Closed", "side": "LONG", "opened": 2001}], {},
        orders=[
            {"symbol": symbol, "side": "BUY", "executed_qty": "500", "avg_price": "39", "order_update_time_ms": 2000},
            {"symbol": symbol, "side": "BUY", "executed_qty": "100", "avg_price": "40", "order_update_time_ms": 2001},
        ],
        closed_windows_by_symbol={symbol: [(1000, 2000, "SHORT")]},
    )
    (position,) = items
    assert position.quantity == Decimal("100")


def test_hidden_replay_truncated_before_delayed_closing_fill() -> None:
    symbol = "SOXLUSDT"
    untrusted: set[str] = set()
    items, _ = reconstruct_hidden_positions(
        [], {}, oldest_order_ms=3000, untrusted_out=untrusted,
        orders=[{
            "symbol": symbol, "side": "SELL", "executed_qty": "6401.67", "avg_price": "41.88",
            "order_time_ms": 4000, "order_update_time_ms": 12074,
        }],
        closed_windows_by_symbol={symbol: [(1000, 5000, "LONG")]},
    )
    assert items == []
    assert untrusted == {symbol}


def test_hidden_replay_flip_one_ms_before_shared_boundary() -> None:
    symbol = "KORUUSDT"
    items, _ = reconstruct_hidden_positions(
        [], {},
        orders=[
            {"symbol": symbol, "side": "SELL", "executed_qty": "20000", "avg_price": "9", "order_update_time_ms": 1000},
            {"symbol": symbol, "side": "BUY", "executed_qty": "40000", "avg_price": "8", "order_update_time_ms": 1999, "realized_pnl": "20000"},
            {"symbol": symbol, "side": "SELL", "executed_qty": "20000", "avg_price": "9", "order_update_time_ms": 3000},
        ],
        closed_windows_by_symbol={symbol: [(1000, 2000, "SHORT"), (2000, 3000, "LONG")]},
    )
    assert items == []


def test_reconstruct_hidden_positions_one_way_flips() -> None:
    # P0-2 Case A (KORUUSDT): single SELL 20000 at exact closed_at_ms flips LONG 17853.77 -> SHORT 2146.23
    closed_wins = {"KORUUSDT": [(1000, 5000, "LONG")]}
    koru_orders = [
        {"id": 1, "symbol": "KORUUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "50000", "avg_price": "6.57", "order_time_ms": 1000, "order_update_time_ms": 1000},
        {"id": 2, "symbol": "KORUUSDT", "side": "SELL", "position_side": "BOTH", "executed_qty": "32146.23", "avg_price": "6.55", "order_time_ms": 3000, "order_update_time_ms": 3000},
        {"id": 3, "symbol": "KORUUSDT", "side": "SELL", "position_side": "BOTH", "executed_qty": "20000", "avg_price": "6.532", "order_time_ms": 4900, "order_update_time_ms": 5000},
    ]
    items, _ = reconstruct_hidden_positions([], {"KORUUSDT": Decimal("6.50")}, orders=koru_orders, closed_windows_by_symbol=closed_wins, last_all_closed_by_symbol={"KORUUSDT": 5000})
    assert len(items) == 1
    assert items[0].position_side == "SHORT"
    assert items[0].quantity == Decimal("2146.23")
    assert items[0].entry_price == Decimal("6.532")

    # After buying back 2146.23 -> flat (not bogus LONG 2146.23)
    koru_orders.append({"id": 4, "symbol": "KORUUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "2146.23", "avg_price": "6.53", "order_time_ms": 6000, "order_update_time_ms": 6000})
    items2, _ = reconstruct_hidden_positions([], {"KORUUSDT": Decimal("6.50")}, orders=koru_orders, closed_windows_by_symbol=closed_wins, last_all_closed_by_symbol={"KORUUSDT": 5000})
    assert items2 == []

    # P0-2 Case B (SOXLUSDT): flip SELL 6401.67 placed before closed_at_ms, updated 7074ms AFTER closed_at_ms
    soxl_wins = {"SOXLUSDT": [(1000, 5000, "LONG")]}
    soxl_orders = [
        {"id": 1, "symbol": "SOXLUSDT", "side": "BUY", "position_side": "BOTH", "executed_qty": "4000", "avg_price": "41.35", "order_time_ms": 1000, "order_update_time_ms": 1000},
        {"id": 2, "symbol": "SOXLUSDT", "side": "SELL", "position_side": "BOTH", "executed_qty": "2000", "avg_price": "41.68", "order_time_ms": 3000, "order_update_time_ms": 3000},
        {"id": 3, "symbol": "SOXLUSDT", "side": "SELL", "position_side": "BOTH", "executed_qty": "6401.67", "avg_price": "41.88", "order_time_ms": 4000, "order_update_time_ms": 12074},
    ]
    s_items, _ = reconstruct_hidden_positions([], {"SOXLUSDT": Decimal("41.80")}, orders=soxl_orders, closed_windows_by_symbol=soxl_wins, last_all_closed_by_symbol={"SOXLUSDT": 5000})
    assert len(s_items) == 1
    assert s_items[0].position_side == "SHORT"
    assert s_items[0].quantity == Decimal("4401.67")


def test_locked_roi_sign_mismatch_and_peak_consistency() -> None:
    locked = compute_locked_denominator_roi(
        pnl=Decimal("100"),
        displayed_roi_pct=Decimal("-50"),  # sign mismatch -> None
        current_balance=Decimal("200"),
        peak_balance=Decimal("100"),
        total_deposits=Decimal("200"),
    )
    assert locked["implied_denominator"] is None
    assert locked["peak_equity"] == "200"
    assert locked["roi_on_peak_pct"] == "50"


def test_twr_small_account_and_partial_round_backfill() -> None:
    # P1-7: small account (< 100 USDT) loss is NOT zeroed out
    pts = apply_twr_drawdown(
        [
            DailyPoint("2026-12-01", Decimal("0"), Decimal("99"), Decimal("0"), Decimal("0"), Decimal("0")),
            DailyPoint("2026-12-02", Decimal("-49.5"), Decimal("49.5"), Decimal("0"), Decimal("0"), Decimal("0")),
        ]
    )
    assert pts[1].drawdown_from_peak_pct == Decimal("50")

    # P2-3: resolving only 1 of 2 non-dust in-position deposits keeps fallback pos_rounds
    h = 3600_000
    partial = compute_in_position_deposit_stats(
        [
            TransferSummaryRow(1 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1000"), None, True),
            TransferSummaryRow(60 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1000"), Decimal("100"), True),
        ]
    )
    assert partial["averaging_rounds"] == 2


def test_in_position_deposit_rounds_with_unknown_and_underwater_fpnl() -> None:
    h = 3600_000
    # Unresolved floating_pnl -> falls back to in_position_rounds instead of 0
    unknown = compute_in_position_deposit_stats(
        [
            TransferSummaryRow(1 * h, "DEPOSIT", "LEAD_INVEST", Decimal("5000"), None, True),
            TransferSummaryRow(2 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("5"), None, True),  # dust ignored
            TransferSummaryRow(3 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1000"), None, True),
            TransferSummaryRow(10 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("2000"), None, True),
            TransferSummaryRow(70 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1500"), None, True),  # > 48h -> round 2
        ]
    )
    assert unknown["in_position_deposit_count"] == 4
    assert unknown["underwater_deposit_count"] == 0
    assert unknown["in_position_rounds"] == 2
    assert unknown["averaging_rounds"] == 2

    # Resolved floating_pnl -> counts underwater deposits/rounds cleanly
    resolved = compute_in_position_deposit_stats(
        [
            TransferSummaryRow(1 * h, "DEPOSIT", "LEAD_INVEST", Decimal("5000"), Decimal("0"), False),
            TransferSummaryRow(2 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("8"), Decimal("-200"), True),  # dust
            TransferSummaryRow(3 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("1000"), Decimal("-500"), True),
            TransferSummaryRow(10 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("500"), Decimal("300"), True),  # profit breaks round
            TransferSummaryRow(20 * h, "DEPOSIT", "LEAD_DEPOSIT", Decimal("2000"), Decimal("-900"), True),
        ]
    )
    assert resolved["underwater_deposit_count"] == 3
    assert resolved["in_position_deposit_count"] == 4
    assert resolved["averaging_rounds"] == 2


def test_kline_excursion_uses_inventory_at_each_candle() -> None:
    result = compute_excursion_from_klines(
        klines=[[1000, "100", "110", "95", "105"], [2000, "105", "112", "104", "106"]],
        side="LONG", avg_cost=Decimal(105), quantity=Decimal(10), leverage=Decimal(1),
        inventory=[(1000, Decimal(1), Decimal(100)), (2000, Decimal(10), Decimal(105))],
    )
    assert result is not None
    assert result[1:3] == (Decimal(70), 2000)
    assert result[4:] == (Decimal(-10), 2000)
