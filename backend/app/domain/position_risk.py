from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
from typing import NamedTuple

from .analytics import TransferSummaryRow
from .engine import PositionDelta
from .types import HUNDRED, ZERO, EventAction, d_str
from .valuation import percentage

type PositionKey = tuple[str, str]


class Tier(NamedTuple):
    floor: Decimal
    cap: Decimal
    rate: Decimal
    deduction: Decimal


type Schedules = dict[str, list[Tier]]


@dataclass(frozen=True)
class Exposure:
    quantity: Decimal
    entry: Decimal
    mark: Decimal
    isolated: bool = False


def changed_notional(delta: PositionDelta) -> Decimal | None:
    """Use added cost, not the new blended entry times the quantity added."""
    before = delta.qty_before * (delta.entry_price_before or ZERO)
    after = delta.qty_after * (delta.entry_price_after or ZERO)
    if delta.action in (EventAction.OPEN, EventAction.REVERSE):
        amount = after
    elif delta.action == EventAction.ADD:
        amount = after - before if before > ZERO else ZERO
    else:
        amount = (delta.qty_before - delta.qty_after) * delta.price
    return amount if amount > ZERO else None


@dataclass(frozen=True)
class RoundCapital:
    initial: Decimal | None = None
    deposits: Decimal = ZERO
    withdrawals: Decimal = ZERO
    estimated: bool = False
    deposit_count: int = 0

    @property
    def principal(self) -> Decimal | None:
        if self.initial is None:
            return None
        return self.initial + self.deposits

    def moved(self, direction: str, amount: Decimal) -> RoundCapital:
        if direction == "DEPOSIT":
            return RoundCapital(self.initial, self.deposits + amount, self.withdrawals, self.estimated, self.deposit_count + 1)
        return RoundCapital(self.initial, self.deposits, self.withdrawals + amount, self.estimated, self.deposit_count)

    def profit(self, equity: Decimal | None) -> Decimal | None:
        if equity is None or self.principal is None:
            return None
        return equity + self.withdrawals - self.principal

    def fields(self) -> dict[str, str | bool | int | None]:
        return {
            "round_initial": d_str(self.initial, 2),
            "deposit_count": self.deposit_count,
            "net_transfer": d_str(self.deposits - self.withdrawals, 2),
            "deposit_multiple": d_str(self.deposits / self.initial, 2) if self.initial else None,
            "round_deposits": d_str(self.deposits, 2),
            "round_withdrawals": d_str(self.withdrawals, 2),
            "round_principal": d_str(self.principal, 2),
            "principal_estimated": self.estimated,
        }


def round_capital(
    start: int | None, balance: Decimal, estimated_at: int | None,
    transfers: list[TransferSummaryRow], *, through: int | None = None,
) -> RoundCapital:
    """A mid-round snapshot already includes cash flows through its timestamp."""
    if start is None:
        return RoundCapital()
    capital = RoundCapital()
    for row in transfers:
        if row.occurred_at_ms < start or row.coin != "USDT" or row.trans_type == "LEAD_INVEST":
            continue
        if estimated_at is not None and row.occurred_at_ms <= estimated_at:
            balance += -row.amount if row.direction == "DEPOSIT" else row.amount
        if through is not None and row.occurred_at_ms > through:
            continue
        capital = capital.moved(row.direction, row.amount)
    return RoundCapital(balance if balance > ZERO else None, capital.deposits, capital.withdrawals, estimated_at is not None, capital.deposit_count)


@dataclass(frozen=True)
class Liquidation:
    reason: str
    price: Decimal | None = None
    distance_pct: Decimal | None = None


@dataclass(frozen=True)
class CrossRisk:
    positions: dict[PositionKey, Liquidation]
    reason: str = ""
    maintenance: Decimal | None = None
    down_pct: Decimal | None = None
    up_pct: Decimal | None = None

    @classmethod
    def unavailable(cls, positions: dict[PositionKey, Exposure], reason: str) -> CrossRisk:
        return cls(dict.fromkeys(positions, Liquidation(reason)), reason)

    def margin_ratio(self, equity: Decimal) -> Decimal | None:
        return percentage(self.maintenance, equity) if self.maintenance is not None else None

    def fields(self, equity: Decimal) -> dict[str, str | None]:
        maintenance = self.maintenance
        return {
            "margin_ratio_pct": d_str(self.margin_ratio(equity), 2),
            "liquidation_buffer": d_str(equity - maintenance, 2) if maintenance is not None else None,
            "liquidation_down_pct": d_str(self.down_pct, 2),
            "liquidation_up_pct": d_str(self.up_pct, 2),
            "portfolio_liquidation_reason": self.reason or None,
        }


@dataclass(frozen=True)
class Portfolio:
    capital: RoundCapital
    equity: Decimal
    floating: Decimal
    notional: Decimal
    net: Decimal = ZERO

    @property
    def leverage(self) -> Decimal | None:
        return self.notional / self.equity if self.equity > ZERO else None

    @property
    def floating_pct(self) -> Decimal | None:
        return percentage(self.floating, self.capital.principal)

    def fields(self) -> dict[str, str | bool | int | None]:
        principal = self.capital.principal
        total = self.capital.profit(self.equity)
        return {
            **self.capital.fields(),
            "estimated_balance": d_str(self.equity, 2),
            "wallet_balance": d_str(self.equity - self.floating, 2),
            "floating_pnl": d_str(self.floating, 2),
            "floating_pnl_pct": d_str(self.floating_pct, 2),
            "round_realized_pnl": d_str(total - self.floating, 2) if total is not None else None,
            "round_pnl": d_str(total, 2),
            "round_pnl_pct": d_str(percentage(total, principal), 2) if total is not None else None,
            "total_notional": d_str(self.notional, 2),
            "net_exposure": d_str(self.net, 2),
            "one_pct_down_pnl": d_str(-self.net / 100, 2),
            "nominal_leverage": d_str(self.leverage, 2),
        }


def _joint_distances(
    positions: dict[PositionKey, Exposure], equity: Decimal, schedules: Schedules,
) -> tuple[Decimal | None, Decimal | None]:
    """Solve equity = maintenance between every two consecutive common price multipliers."""
    values = {key: p.mark * p.quantity for key, p in positions.items()}
    net = sum((v if key[1] == "LONG" else -v for key, v in values.items()), ZERO)
    cap = min(schedules[key[0]][-1].cap / v for key, v in values.items())
    boundaries = {ZERO, Decimal(1), cap}
    for key, value in values.items():
        boundaries.update(t.cap / value for t in schedules[key[0]] if t.cap / value < cap)
    bounds = sorted(boundaries)
    down = up = None
    for lo, hi in pairwise(bounds):
        mid = (lo + hi) / 2
        slope = net
        intercept = equity - net
        for key, value in values.items():
            tier = next(t for t in schedules[key[0]] if t.floor <= value * mid <= t.cap)
            slope -= value * tier.rate
            intercept += tier.deduction
        if not slope:
            continue
        scale = -intercept / slope
        if lo <= scale <= hi and scale > ZERO:
            if scale < 1:
                down = (1 - scale) * HUNDRED
            elif scale > 1 and up is None:
                up = (scale - 1) * HUNDRED
    return down, up


def cross_liquidations(
    positions: dict[PositionKey, Exposure], equity: Decimal, schedules: Schedules,
) -> CrossRisk:
    """Solve equity(P) = other maintenance + abs(qty)*P*rate - deduction in each tier."""
    if not positions:
        return CrossRisk({})
    if equity <= ZERO:
        return CrossRisk.unavailable(positions, "权益不足或缺失")
    if any(p.isolated for p in positions.values()):
        return CrossRisk.unavailable(positions, "含逐仓持仓")
    if len({symbol for symbol, _ in positions}) != len(positions):
        return CrossRisk.unavailable(positions, "同合约双向持仓")
    maintenance: dict[PositionKey, Decimal] = {}
    for key, pos in positions.items():
        if pos.mark <= ZERO or pos.quantity <= ZERO:
            return CrossRisk.unavailable(positions, "缺少标记价或数量")
        value = pos.mark * pos.quantity
        tier = next((t for t in schedules.get(key[0], []) if t.floor <= value <= t.cap), None)
        if tier is None:
            return CrossRisk.unavailable(positions, "缺少维持保证金档位")
        maintenance[key] = value * tier.rate - tier.deduction

    total = sum(maintenance.values(), ZERO)
    if equity <= total:
        reason = "已达预估强平线"
        return CrossRisk(dict.fromkeys(positions, Liquidation(reason)), reason, total)

    results: dict[PositionKey, Liquidation] = {}
    for key, pos in positions.items():
        symbol, side = key
        signed_qty = pos.quantity if side == "LONG" else -pos.quantity
        other = total - maintenance[key]
        if side == "LONG" and equity - pos.mark * pos.quantity >= other:
            results[key] = Liquidation("无正强平价")
            continue
        results[key] = Liquidation("超出档位范围")
        for tier in schedules[symbol]:
            price = (signed_qty * pos.mark + other - equity - tier.deduction) / (
                signed_qty - pos.quantity * tier.rate
            )
            if price <= ZERO or not tier.floor <= price * pos.quantity <= tier.cap:
                continue
            if (pos.mark - price) * signed_qty <= ZERO:
                continue
            results[key] = Liquidation("", price, percentage(abs(price - pos.mark), pos.mark))
            break
    down, up = _joint_distances(positions, equity, schedules)
    return CrossRisk(results, maintenance=total, down_pct=down, up_pct=up)


def risk_fields(
    pos: Exposure, capital: RoundCapital, pnl: Decimal, liquidation: Liquidation,
) -> dict[str, str | bool | int | None]:
    notional = pos.quantity * pos.entry if pos.entry > ZERO else None
    return {
        "entry_notional": d_str(notional, 2),
        "entry_notional_pct": d_str(percentage(notional, capital.principal), 2) if notional is not None else None,
        "entry_pct_estimated": capital.estimated,
        "account_pnl_pct": d_str(percentage(pnl, capital.principal), 2),
        "liquidation_price": d_str(liquidation.price, 10),
        "liquidation_distance_pct": d_str(liquidation.distance_pct, 2),
        "liquidation_reason": liquidation.reason or None,
    }
