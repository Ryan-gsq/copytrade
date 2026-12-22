from decimal import Decimal

from app.domain.position_risk import Exposure, Tier, cross_liquidations


def test_liquidation_reprices_across_tiers_and_includes_other_maintenance() -> None:
    long = ("AAAUSDT", "LONG")
    short = ("BBBUSDT", "SHORT")
    tiers = [
        Tier(Decimal(0), Decimal(100), Decimal("0.01"), Decimal(0)),
        Tier(Decimal(100), Decimal(1000), Decimal("0.02"), Decimal(1)),
    ]
    schedules = {long[0]: tiers, short[0]: tiers}
    positions = {
        long: Exposure(Decimal(1), Decimal(110), Decimal(110)),
        short: Exposure(Decimal(1), Decimal(90), Decimal(90)),
    }
    result = cross_liquidations(positions, Decimal(30), schedules)
    assert result.positions[long].price == Decimal("80.9") / Decimal("0.99")
    assert result.positions[short].price == Decimal("119.8") / Decimal("1.02")
    # A loss on the short reduces shared equity and increases its maintenance.
    positions[short] = Exposure(Decimal(1), Decimal(90), Decimal(95))
    updated = cross_liquidations(positions, Decimal(25), schedules)
    assert updated.positions[long].price == Decimal("85.95") / Decimal("0.99")
    assert updated.positions[short].price == result.positions[short].price


def test_missing_or_incompatible_cross_inputs_do_not_create_a_price() -> None:
    key = ("AAAUSDT", "LONG")
    pos = Exposure(Decimal(1), Decimal(100), Decimal(100))
    tiers = {key[0]: [Tier(Decimal(0), Decimal(1000), Decimal("0.01"), Decimal(0))]}
    for balance in (0, 1, 105):
        assert cross_liquidations({key: pos}, Decimal(balance), tiers).positions[key].price is None
    other = ("BBBUSDT", "SHORT")
    assert cross_liquidations({key: pos, other: pos}, Decimal(10), tiers).positions[key].price is None
    isolated = Exposure(Decimal(1), Decimal(100), Decimal(100), isolated=True)
    assert cross_liquidations({key: pos, other: isolated}, Decimal(10), tiers).positions[key].reason == "含逐仓持仓"


def test_joint_shock_reprices_all_legs_across_tiers_and_uses_signed_notional() -> None:
    tiers = [
        Tier(Decimal(0), Decimal(100), Decimal("0.01"), Decimal(0)),
        Tier(Decimal(100), Decimal(1000), Decimal("0.02"), Decimal(1)),
    ]
    schedules = {"A": tiers, "B": tiers}
    pos = Exposure(Decimal(1), Decimal(120), Decimal(120))
    longs = {("A", "LONG"): pos, ("B", "LONG"): pos}
    # Both legs reach 90, losing 60 in total. Maintenance falls from 2.8 to 1.8.
    risk = cross_liquidations(longs, Decimal("61.8"), schedules)
    assert risk.maintenance == Decimal("2.8")
    assert risk.down_pct == 25 and risk.up_pct is None
    assert risk.fields(Decimal("61.8"))["liquidation_buffer"] == "59"
    hedged = cross_liquidations({("A", "LONG"): pos, ("B", "SHORT"): pos}, Decimal("7.6"), schedules)
    assert hedged.down_pct is None and hedged.up_pct == 100
    shorts = {("A", "SHORT"): pos, ("B", "SHORT"): pos}
    risk = cross_liquidations(shorts, Decimal("27.28"), schedules)
    assert risk.down_pct is None and risk.up_pct == 10
    risk = cross_liquidations(longs, Decimal("2.8"), schedules)
    assert risk.reason == "已达预估强平线" and risk.down_pct is None
    assert risk.fields(Decimal("2.8"))["margin_ratio_pct"] == "100"
