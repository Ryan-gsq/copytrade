from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.domain.engine import (
    ExistingPositionState,
    advance_underwater_state,
    compute_mfe_capture_ratio,
    diff_positions,
    evaluate_hysteresis,
    evaluate_transfer_context,
    normalize_positions,
    resolve_effective_topic,
    select_recipients,
    update_mfe_mae,
)
from app.domain.types import (
    TZ_UTC8,
    EventAction,
    HysteresisRule,
    PositionSnapshotItem,
    QuietHoursConfig,
    TargetSubscription,
)


def _existing(sym: str, side: str, qty: str, entry: str = "100") -> ExistingPositionState:
    return ExistingPositionState(
        symbol=sym,
        side=side,
        lifecycle_id=f"lc:{sym}:{side}",
        quantity=Decimal(qty),
        entry_price=Decimal(entry),
        mark_price=Decimal(entry),
        leverage=Decimal("5"),
        unrealized_pnl=Decimal("0"),
        unrealized_pnl_pct=Decimal("0"),
        mfe_pct=Decimal("0"),
        mfe_pnl=Decimal("0"),
        mfe_at_ms=1,
        mae_pct=Decimal("0"),
        mae_pnl=Decimal("0"),
        mae_at_ms=1,
        is_estimated=False,
        opened_at_ms=1,
    )


def test_bidirectional_hedge_does_not_reverse() -> None:
    prev = {("BTCUSDT", "LONG"): _existing("BTCUSDT", "LONG", "1")}
    curr = normalize_positions(
        [
            PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("90000"), Decimal("90500")),
            PositionSnapshotItem("BTCUSDT", "SHORT", Decimal("0.5"), Decimal("90500"), Decimal("90500")),
        ]
    )
    deltas = diff_positions(prev, curr)
    assert len(deltas) == 1
    assert deltas[0].action == EventAction.OPEN
    assert deltas[0].side == "SHORT"


def test_one_way_flip_emits_single_reverse() -> None:
    prev = {("ETHUSDT", "LONG"): _existing("ETHUSDT", "LONG", "2", "3000")}
    curr = normalize_positions(
        [PositionSnapshotItem("ETHUSDT", "BOTH", Decimal("-3"), Decimal("2950"), Decimal("2950"))]
    )
    deltas = diff_positions(prev, curr, one_way_symbols={"ETHUSDT"})
    assert len(deltas) == 1
    assert deltas[0].action == EventAction.REVERSE
    assert deltas[0].prev_side == "LONG"
    assert deltas[0].side == "SHORT"
    assert deltas[0].qty_after == Decimal("3")


def test_hysteresis_leverage_sequence() -> None:
    rule = HysteresisRule(
        rule_id="r1",
        name="名义杠杆超限",
        metric="nominal_leverage",
        unit="x",
        comparator="gte",
        trigger_value=Decimal("5.0"),
        recover_value=Decimal("4.0"),
        enabled=True,
        version=1,
    )
    seq = ["4.5", "5.1", "5.3", "4.8", "4.0", "5.2"]
    triggered = False
    triggers = []
    recoveries = []
    for raw in seq:
        res = evaluate_hysteresis(rule, triggered, Decimal(raw))
        triggered = res.new_triggered
        if res.transition == "TRIGGERED":
            triggers.append(raw)
        elif res.transition == "RECOVERED":
            recoveries.append(raw)
    assert triggers == ["5.1", "5.2"]
    assert recoveries == ["4.0"]


def test_underwater_state_buffer_and_reset() -> None:
    t0 = 1_700_000_000_000
    minute = 60_000
    hour = 60 * minute
    entry_notional = Decimal("10000")

    # Initial underwater discovery anchors to opened_at_ms
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=None, profitable_since_ms=None, max_underwater_ms=0,
        at_ms=t0 + 10 * hour, pnl=Decimal("-50"), entry_notional=entry_notional,
        opened_at_ms=t0, initial=True,
    )
    assert (uw, prof, max_uw, rec) == (t0, None, 10 * hour, False)

    # Brief +0.01% tick above breakeven neither recovers nor resets underwater_since_ms
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t0 + 50 * hour, pnl=Decimal("1"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert (uw, prof, max_uw, rec) == (t0, t0 + 50 * hour, 10 * hour, False)

    # Dipping back negative clears profitable_since_ms and continues underwater timer
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t0 + 50 * hour + 10 * minute, pnl=Decimal("-2"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert (uw, prof, max_uw, rec) == (t0, None, 50 * hour + 10 * minute, False)

    # Staying +0.1% green for 30 continuous minutes recovers and clears underwater_since_ms
    t_green = t0 + 51 * hour
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t_green, pnl=Decimal("10"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert rec is False and uw == t0 and prof == t_green
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t_green + 30 * minute, pnl=Decimal("10"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert (uw, prof, max_uw, rec) == (None, t_green, 51 * hour, True)

    # Going underwater again after recovery restarts from at_ms (0h), not opened_at_ms
    t_red2 = t_green + hour
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t_red2, pnl=Decimal("-5"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert (uw, prof, max_uw, rec) == (t_red2, None, 51 * hour, False)

    # Reaching +0.5% profit vs entry recovers immediately
    uw, prof, max_uw, rec = advance_underwater_state(
        underwater_since_ms=uw, profitable_since_ms=prof, max_underwater_ms=max_uw,
        at_ms=t_red2 + 5 * minute, pnl=Decimal("50"), entry_notional=entry_notional,
        opened_at_ms=t0,
    )
    assert rec is True and uw is None


def test_multi_match_transfer_routing_dedup() -> None:
    rule = HysteresisRule(
        rule_id="r-uw",
        name="浮亏中大额转入",
        metric="underwater_deposit_pct",
        unit="%",
        comparator="gte",
        trigger_value=Decimal("10"),
        recover_value=Decimal("5"),
        enabled=True,
        version=2,
    )
    ev = evaluate_transfer_context(
        direction="DEPOSIT",
        trans_type="LEAD_DEPOSIT",
        amount=Decimal("2000"),
        principal_before=Decimal("10000"),
        floating_pnl=Decimal("-720"),
        in_position=True,
        minutes_since_last_close=None,
        underwater_deposit_rule=rule,
    )
    assert ev.matched_topics == ["funds", "risk"]
    assert ev.rule_version == 2

    targets = [
        TargetSubscription("tg-all", "telegram", "Telegram 私聊", True, True, True, True),
        TargetSubscription("pwa-all", "webpush", "iPhone PWA", True, True, True, True),
        TargetSubscription("pwa-risk", "webpush", "备用机", True, False, False, True),
        TargetSubscription("pwa-pos", "webpush", "仅仓位", True, True, False, False),
    ]
    recips = select_recipients(
        matched_topics=ev.matched_topics,
        targets=targets,
        trader_muted=False,
        quiet=QuietHoursConfig(),
        at_ms=1_700_000_000_000,
    )
    assert [r.target_id for r in recips] == ["tg-all", "pwa-all", "pwa-risk"]


def test_three_state_matrix_and_quiet_hours() -> None:
    target = TargetSubscription(
        "t1", "webpush", "iPhone", True, True, False, True, overrides={"position": "off", "funds": "on"}
    )
    assert resolve_effective_topic(target, "position") == (False, "override")
    assert resolve_effective_topic(target, "funds") == (True, "override")
    assert resolve_effective_topic(target, "risk") == (True, "global")

    late_night = int(datetime(2026, 12, 18, 23, 30, tzinfo=TZ_UTC8).timestamp() * 1000)
    quiet = QuietHoursConfig(global_mute=False, dnd_enabled=True, dnd_start_hhmm="23:00", dnd_end_hhmm="08:00", allow_risk_breakthrough=True)
    # Funds-only suppressed during DND
    assert select_recipients(matched_topics=["funds"], targets=[target], trader_muted=False, quiet=quiet, at_ms=late_night) == []
    # Risk breaks through DND because target has effective risk=True
    assert len(select_recipients(matched_topics=["risk"], targets=[target], trader_muted=False, quiet=quiet, at_ms=late_night)) == 1
    # Global mute overrides DND breakthrough
    muted = QuietHoursConfig(global_mute=True, dnd_enabled=True, allow_risk_breakthrough=True)
    assert select_recipients(matched_topics=["risk"], targets=[target], trader_muted=False, quiet=muted, at_ms=late_night) == []


def test_mfe_mae_monotonic_and_capture_ratio() -> None:
    mfe_p, mfe_v, mfe_t, mae_p, mae_v, mae_t = update_mfe_mae(
        prev_mfe_pct=Decimal("5"),
        prev_mfe_pnl=Decimal("500"),
        prev_mfe_at_ms=10,
        prev_mae_pct=Decimal("-2"),
        prev_mae_pnl=Decimal("-200"),
        prev_mae_at_ms=10,
        cur_pnl=Decimal("300"),
        cur_pnl_pct=Decimal("3"),
        at_ms=20,
    )
    assert (mfe_p, mfe_v, mfe_t) == (Decimal("5"), Decimal("500"), 10)
    assert (mae_p, mae_v, mae_t) == (Decimal("-2"), Decimal("-200"), 10)

    assert compute_mfe_capture_ratio(Decimal("250"), Decimal("500")) == Decimal("0.5")
    assert compute_mfe_capture_ratio(Decimal("-100"), Decimal("0")) is None
