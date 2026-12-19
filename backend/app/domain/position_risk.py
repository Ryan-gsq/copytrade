from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple

from .engine import PositionDelta
from .types import HUNDRED, ZERO, EventAction, d_str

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


def percentage(amount: Decimal, equity: Decimal) -> Decimal | None:
    return amount * HUNDRED / equity if equity > ZERO else None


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


def remaining_entry_pct(
    delta: PositionDelta, previous: Decimal | None, change_pct: Decimal | None,
) -> Decimal | None:
    if delta.action in (EventAction.OPEN, EventAction.REVERSE):
        return change_pct
    if previous is None or delta.action == EventAction.CLOSE:
        return None
    if delta.action == EventAction.REDUCE:
        return previous * delta.qty_after / delta.qty_before
    return previous + change_pct if change_pct is not None else None


@dataclass(frozen=True)
class Liquidation:
    reason: str
    price: Decimal | None = None
    distance_pct: Decimal | None = None


def cross_liquidations(
    positions: dict[PositionKey, Exposure], equity: Decimal, schedules: Schedules,
) -> dict[PositionKey, Liquidation]:
    """Solve equity(P) = other maintenance + abs(qty)*P*rate - deduction in each tier."""
    def unavailable(reason: str) -> dict[PositionKey, Liquidation]:
        return dict.fromkeys(positions, Liquidation(reason))

    if equity <= ZERO:
        return unavailable("权益不足或缺失")
    if any(p.isolated for p in positions.values()):
        return unavailable("含逐仓持仓")
    if len({symbol for symbol, _ in positions}) != len(positions):
        return unavailable("同合约双向持仓")
    maintenance: dict[PositionKey, Decimal] = {}
    for key, pos in positions.items():
        if pos.mark <= ZERO or pos.quantity <= ZERO:
            return unavailable("缺少标记价或数量")
        value = pos.mark * pos.quantity
        tier = next((t for t in schedules.get(key[0], []) if t.floor <= value <= t.cap), None)
        if tier is None:
            return unavailable("缺少维持保证金档位")
        maintenance[key] = value * tier.rate - tier.deduction

    total = sum(maintenance.values(), ZERO)
    if equity <= total:
        return unavailable("已达预估强平线")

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
    return results


def risk_fields(
    pos: Exposure, entry_pct: Decimal | None, equity: Decimal, pnl: Decimal, liquidation: Liquidation,
) -> dict[str, str | bool | None]:
    notional = pos.quantity * pos.entry if pos.entry > ZERO else None
    fallback = entry_pct is None
    if fallback and notional is not None:
        entry_pct = percentage(notional, equity)
    return {
        "entry_notional": d_str(notional, 2),
        "entry_notional_pct": d_str(entry_pct, 2),
        "entry_pct_estimated": fallback,
        "account_pnl_pct": d_str(percentage(pnl, equity), 2),
        "liquidation_price": d_str(liquidation.price, 10),
        "liquidation_distance_pct": d_str(liquidation.distance_pct, 2),
        "liquidation_reason": liquidation.reason or None,
    }
