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
    assert result[long].price == Decimal("80.9") / Decimal("0.99")
    assert result[short].price == Decimal("119.8") / Decimal("1.02")
    # A loss on the short reduces shared equity and increases its maintenance.
    positions[short] = Exposure(Decimal(1), Decimal(90), Decimal(95))
    updated = cross_liquidations(positions, Decimal(25), schedules)
    assert updated[long].price == Decimal("85.95") / Decimal("0.99")
    assert updated[short].price == result[short].price


def test_missing_or_incompatible_cross_inputs_do_not_create_a_price() -> None:
    key = ("AAAUSDT", "LONG")
    pos = Exposure(Decimal(1), Decimal(100), Decimal(100))
    tiers = {key[0]: [Tier(Decimal(0), Decimal(1000), Decimal("0.01"), Decimal(0))]}
    for balance in (0, 1, 105):
        assert cross_liquidations({key: pos}, Decimal(balance), tiers)[key].price is None
    other = ("BBBUSDT", "SHORT")
    assert cross_liquidations({key: pos, other: pos}, Decimal(10), tiers)[key].price is None
    isolated = Exposure(Decimal(1), Decimal(100), Decimal(100), isolated=True)
    assert cross_liquidations({key: pos, other: isolated}, Decimal(10), tiers)[key].reason == "含逐仓持仓"
