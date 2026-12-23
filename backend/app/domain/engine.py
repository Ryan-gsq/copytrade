from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from .types import (
    HUNDRED,
    ZERO,
    EventAction,
    HysteresisRule,
    HysteresisTransition,
    NormalizedPosition,
    OverrideState,
    PositionSide,
    PositionSnapshotItem,
    QuietHoursConfig,
    TargetSubscription,
    Topic,
    d_str,
    ms_to_utc8,
)
from .valuation import percentage, position_roe_pct


def normalize_positions(items: list[PositionSnapshotItem]) -> dict[tuple[str, str], NormalizedPosition]:
    """Normalize raw exchange positions into non-zero (symbol, LONG|SHORT) entries."""
    result: dict[tuple[str, str], NormalizedPosition] = {}
    for item in items:
        symbol = item.symbol.strip().upper()
        if not symbol:
            continue
        raw_side = item.position_side.strip().upper()
        is_one_way = raw_side == "BOTH"
        qty = item.quantity
        if qty == ZERO:
            continue
        if is_one_way:
            side = PositionSide.LONG if qty > ZERO else PositionSide.SHORT
            abs_qty = abs(qty)
        elif raw_side == "SHORT":
            side = PositionSide.SHORT
            abs_qty = abs(qty)
        else:
            side = PositionSide.LONG
            abs_qty = abs(qty)

        effective_mark = item.mark_price if item.mark_price > ZERO else item.entry_price
        notional = abs(item.notional_value) if item.notional_value != ZERO else abs_qty * effective_mark
        lev = item.leverage if item.leverage > ZERO else Decimal("1")
        if item.unrealized_pnl is not None:
            upnl = item.unrealized_pnl
        elif item.entry_price > ZERO and item.mark_price > ZERO:
            price_diff = (item.mark_price - item.entry_price) if side == PositionSide.LONG else (item.entry_price - item.mark_price)
            upnl = price_diff * abs_qty
        else:
            upnl = ZERO
        pnl_pct = position_roe_pct(upnl, abs_qty, effective_mark, lev)

        result[(symbol, side.value)] = NormalizedPosition(
            symbol=symbol,
            side=side,
            quantity=abs_qty,
            entry_price=item.entry_price,
            mark_price=effective_mark,
            leverage=lev,
            isolated=item.isolated,
            unrealized_pnl=upnl,
            unrealized_pnl_pct=pnl_pct,
            notional_value=notional,
            is_estimated=item.is_estimated,
            is_one_way=is_one_way,
            opened_at_ms=item.opened_at_ms,
        )
    return result


@dataclass(frozen=True)
class ExistingPositionState:
    symbol: str
    side: str  # LONG | SHORT
    lifecycle_id: str
    quantity: Decimal
    entry_price: Decimal
    mark_price: Decimal
    leverage: Decimal
    unrealized_pnl: Decimal
    unrealized_pnl_pct: Decimal
    mfe_pct: Decimal
    mfe_pnl: Decimal
    mfe_at_ms: int
    mae_pct: Decimal
    mae_pnl: Decimal
    mae_at_ms: int
    is_estimated: bool
    opened_at_ms: int


@dataclass(frozen=True)
class PositionDelta:
    action: EventAction
    symbol: str
    side: str  # new/affected side
    prev_side: str | None
    qty_before: Decimal
    qty_after: Decimal
    price: Decimal
    entry_price_before: Decimal | None
    entry_price_after: Decimal | None
    leverage: Decimal
    behavior_tag: str | None
    unrealized_pnl: Decimal
    is_estimated: bool
    previous_state: ExistingPositionState | NormalizedPosition | None = None
    order_id: int | None = None
    fill_pnl: Decimal | None = None


def diff_positions(
    previous: Mapping[tuple[str, str], ExistingPositionState | NormalizedPosition],
    current: dict[tuple[str, str], NormalizedPosition],
    *,
    one_way_symbols: set[str] | None = None,
) -> list[PositionDelta]:
    """Compare trusted previous active positions against trusted current snapshot.

    In one-way mode (positionSide == BOTH), flipping from LONG to SHORT (or vice versa)
    emits a single REVERSE event. In hedge mode (separate LONG and SHORT), both coexist
    without falsely emitting REVERSE.
    """
    deltas: list[PositionDelta] = []
    handled_prev: set[tuple[str, str]] = set()
    handled_curr: set[tuple[str, str]] = set()
    one_way = set(one_way_symbols or set())
    for (sym, _), pos in current.items():
        if pos.is_one_way:
            one_way.add(sym)

    # First detect one-way reversals where a symbol has exactly 1 prev side and switched to the opposite side
    all_symbols = {sym for sym, _ in previous} | {sym for sym, _ in current}
    for sym in sorted(all_symbols):
        if sym not in one_way:
            continue
        prev_keys = [k for k in previous if k[0] == sym]
        curr_keys = [k for k in current if k[0] == sym]
        if len(prev_keys) == 1 and len(curr_keys) == 1 and prev_keys[0][1] != curr_keys[0][1]:
            p = previous[prev_keys[0]]
            c = current[curr_keys[0]]
            deltas.append(
                PositionDelta(
                    action=EventAction.REVERSE,
                    symbol=sym,
                    side=c.side.value,
                    prev_side=p.side,
                    qty_before=p.quantity,
                    qty_after=c.quantity,
                    price=c.entry_price if c.entry_price > ZERO else c.mark_price,
                    entry_price_before=p.entry_price,
                    entry_price_after=c.entry_price,
                    leverage=c.leverage,
                    behavior_tag="反手",
                    unrealized_pnl=c.unrealized_pnl,
                    is_estimated=c.is_estimated,
                    previous_state=p,
                )
            )
            handled_prev.add(prev_keys[0])
            handled_curr.add(curr_keys[0])

    # Remaining keys: independent (symbol, side) lifecycle
    for key in sorted(set(previous) | set(current)):
        if key in handled_prev or key in handled_curr:
            continue
        sym, side = key
        prev_state = previous.get(key)
        curr_pos = current.get(key)
        if prev_state is None and curr_pos is not None:
            deltas.append(
                PositionDelta(
                    action=EventAction.OPEN,
                    symbol=sym,
                    side=side,
                    prev_side=None,
                    qty_before=ZERO,
                    qty_after=curr_pos.quantity,
                    price=curr_pos.entry_price if curr_pos.entry_price > ZERO else curr_pos.mark_price,
                    entry_price_before=None,
                    entry_price_after=curr_pos.entry_price,
                    leverage=curr_pos.leverage,
                    behavior_tag="开仓",
                    unrealized_pnl=curr_pos.unrealized_pnl,
                    is_estimated=curr_pos.is_estimated,
                    previous_state=None,
                )
            )
        elif prev_state is not None and curr_pos is None:
            deltas.append(
                PositionDelta(
                    action=EventAction.CLOSE,
                    symbol=sym,
                    side=side,
                    prev_side=side,
                    qty_before=prev_state.quantity,
                    qty_after=ZERO,
                    price=prev_state.mark_price if prev_state.mark_price > ZERO else prev_state.entry_price,
                    entry_price_before=prev_state.entry_price,
                    entry_price_after=None,
                    leverage=prev_state.leverage,
                    behavior_tag="全平",
                    unrealized_pnl=prev_state.unrealized_pnl,
                    is_estimated=prev_state.is_estimated,
                    previous_state=prev_state,
                )
            )
        elif prev_state is not None and curr_pos is not None:
            if curr_pos.quantity > prev_state.quantity:
                tag = classify_add_behavior(side, prev_state.entry_price, curr_pos.mark_price or curr_pos.entry_price)
                deltas.append(
                    PositionDelta(
                        action=EventAction.ADD,
                        symbol=sym,
                        side=side,
                        prev_side=side,
                        qty_before=prev_state.quantity,
                        qty_after=curr_pos.quantity,
                        price=curr_pos.mark_price if curr_pos.mark_price > ZERO else curr_pos.entry_price,
                        entry_price_before=prev_state.entry_price,
                        entry_price_after=curr_pos.entry_price,
                        leverage=curr_pos.leverage,
                        behavior_tag=tag,
                        unrealized_pnl=curr_pos.unrealized_pnl,
                        is_estimated=curr_pos.is_estimated,
                        previous_state=prev_state,
                    )
                )
            elif curr_pos.quantity < prev_state.quantity:
                tag = "分批止盈" if curr_pos.unrealized_pnl > ZERO else "减仓止损"
                deltas.append(
                    PositionDelta(
                        action=EventAction.REDUCE,
                        symbol=sym,
                        side=side,
                        prev_side=side,
                        qty_before=prev_state.quantity,
                        qty_after=curr_pos.quantity,
                        price=curr_pos.mark_price if curr_pos.mark_price > ZERO else curr_pos.entry_price,
                        entry_price_before=prev_state.entry_price,
                        entry_price_after=curr_pos.entry_price,
                        leverage=curr_pos.leverage,
                        behavior_tag=tag,
                        unrealized_pnl=curr_pos.unrealized_pnl,
                        is_estimated=curr_pos.is_estimated,
                        previous_state=prev_state,
                    )
                )
    return deltas


def classify_add_behavior(side: str, old_entry: Decimal, current_price: Decimal) -> str:
    if old_entry <= ZERO or current_price <= ZERO:
        return "加仓"
    if side == PositionSide.LONG.value:
        return "顺势加仓" if current_price >= old_entry else "逆势摊平"
    return "顺势加仓" if current_price <= old_entry else "逆势摊平"


def update_mfe_mae(
    *,
    prev_mfe_pct: Decimal,
    prev_mfe_pnl: Decimal,
    prev_mfe_at_ms: int,
    prev_mae_pct: Decimal,
    prev_mae_pnl: Decimal,
    prev_mae_at_ms: int,
    cur_pnl: Decimal,
    cur_pnl_pct: Decimal,
    at_ms: int,
) -> tuple[Decimal, Decimal, int, Decimal, Decimal, int]:
    """Monotonically update MFE (max favorable) and MAE (max adverse) excursions.

    Tracks percentage and USD PnL peaks independently so partial closes cannot shrink
    an already-recorded peak USD profit (or mask a deeper USD drawdown).
    """
    mfe_pct, mfe_pnl, mfe_at = prev_mfe_pct, prev_mfe_pnl, prev_mfe_at_ms
    mae_pct, mae_pnl, mae_at = prev_mae_pct, prev_mae_pnl, prev_mae_at_ms

    if cur_pnl_pct > mfe_pct:
        mfe_pct = cur_pnl_pct
        mfe_at = at_ms
    if cur_pnl > mfe_pnl:
        mfe_pnl = cur_pnl
        if cur_pnl_pct >= mfe_pct:
            mfe_at = at_ms
    if cur_pnl_pct < mae_pct:
        mae_pct = cur_pnl_pct
        mae_at = at_ms
    if cur_pnl < mae_pnl:
        mae_pnl = cur_pnl
        if cur_pnl_pct <= mae_pct:
            mae_at = at_ms
    return mfe_pct, mfe_pnl, mfe_at, mae_pct, mae_pnl, mae_at


def compute_mfe_capture_ratio(realized_pnl: Decimal, mfe_pnl: Decimal | None) -> Decimal | None:
    """Per DESIGN.md: mfe_pnl > 0 -> realized_pnl / mfe_pnl, else None."""
    if mfe_pnl is None or mfe_pnl <= ZERO:
        return None
    return realized_pnl / mfe_pnl


UNDERWATER_RECOVERY_PROFIT_PCT = Decimal("0.5")
UNDERWATER_RECOVERY_HOLD_MS = 30 * 60_000


def is_underwater_recovered(
    *,
    pnl: Decimal,
    entry_notional: Decimal,
    profitable_since_ms: int | None,
    at_ms: int,
) -> bool:
    """Return True when a position is clearly out of loss (+0.5% vs entry cost or 30m continuous green)."""
    if pnl < ZERO:
        return False
    if entry_notional > ZERO and (pnl * HUNDRED / entry_notional) >= UNDERWATER_RECOVERY_PROFIT_PCT:
        return True
    return profitable_since_ms is not None and at_ms - profitable_since_ms >= UNDERWATER_RECOVERY_HOLD_MS


def advance_underwater_state(
    *,
    underwater_since_ms: int | None,
    profitable_since_ms: int | None,
    max_underwater_ms: int,
    at_ms: int,
    pnl: Decimal,
    entry_notional: Decimal,
    opened_at_ms: int,
    initial: bool = False,
) -> tuple[int | None, int | None, int, bool]:
    """Update continuous underwater tracking with a breakeven recovery buffer.

    Returns ``(underwater_since_ms, profitable_since_ms, max_underwater_ms, recovered)``.
    """
    if pnl < ZERO:
        if underwater_since_ms is None:
            underwater_since_ms = min(opened_at_ms, at_ms) if (initial and opened_at_ms > 0) else at_ms
        max_underwater_ms = max(max_underwater_ms, max(0, at_ms - underwater_since_ms))
        return underwater_since_ms, None, max_underwater_ms, False

    next_profitable = at_ms if profitable_since_ms is None else min(profitable_since_ms, at_ms)
    recovered = is_underwater_recovered(
        pnl=pnl,
        entry_notional=entry_notional,
        profitable_since_ms=next_profitable,
        at_ms=at_ms,
    )
    if recovered:
        if underwater_since_ms is not None:
            end_ms = profitable_since_ms if profitable_since_ms is not None else at_ms
            max_underwater_ms = max(max_underwater_ms, max(0, end_ms - underwater_since_ms))
            underwater_since_ms = None
        return underwater_since_ms, next_profitable, max_underwater_ms, True

    return underwater_since_ms, next_profitable, max_underwater_ms, False


def evaluate_hysteresis(rule: HysteresisRule, currently_triggered: bool, value: Decimal) -> HysteresisTransition:
    """Evaluate trigger/recovery hysteresis rule without duplicate firing while breached."""
    if not rule.enabled:
        return HysteresisTransition(new_triggered=currently_triggered, transition=None)
    if rule.comparator == "lte":
        if not currently_triggered and value <= rule.trigger_value:
            return HysteresisTransition(new_triggered=True, transition="TRIGGERED")
        if currently_triggered and value >= rule.recover_value:
            return HysteresisTransition(new_triggered=False, transition="RECOVERED")
        return HysteresisTransition(new_triggered=currently_triggered, transition=None)
    # Default: gte
    if not currently_triggered and value >= rule.trigger_value:
        return HysteresisTransition(new_triggered=True, transition="TRIGGERED")
    if currently_triggered and value <= rule.recover_value:
        return HysteresisTransition(new_triggered=False, transition="RECOVERED")
    return HysteresisTransition(new_triggered=currently_triggered, transition=None)


@dataclass(frozen=True)
class TransferEvaluation:
    direction: str
    principal_ratio_pct: Decimal | None
    context_tags: list[str]
    matched_topics: list[str]
    risk_reason: str | None
    rule_version: int | None


def evaluate_transfer_context(
    *,
    direction: str,
    trans_type: str,
    amount: Decimal,
    principal_before: Decimal | None,
    floating_pnl: Decimal | None,
    in_position: bool,
    minutes_since_last_close: int | None,
    underwater_deposit_rule: HysteresisRule | None,
) -> TransferEvaluation:
    tags: list[str] = []
    matched = [Topic.FUNDS.value]
    risk_reason: str | None = None
    rule_version: int | None = None

    ratio = percentage(abs(amount), principal_before)

    if trans_type == "LEAD_INVEST":
        tags.append("初始建仓资金")
    elif direction == "DEPOSIT":
        if in_position:
            if floating_pnl is not None and floating_pnl < ZERO:
                tags.append("持仓中补仓")
                if (
                    underwater_deposit_rule is not None
                    and underwater_deposit_rule.enabled
                    and ratio is not None
                    and ratio >= underwater_deposit_rule.trigger_value
                ):
                    matched.append(Topic.RISK.value)
                    rule_version = underwater_deposit_rule.version
                    risk_reason = (
                        f"浮亏时转入占划转前本金 {d_str(ratio, 2)}% ≥ {d_str(underwater_deposit_rule.trigger_value, 2)}%"
                        f" · 规则 v{underwater_deposit_rule.version}"
                    )
            elif floating_pnl is None:
                tags.append("持仓中补金")
            else:
                tags.append("持仓加保证金")
        else:
            tags.append("空仓入金")
    else:
        if in_position:
            if floating_pnl is not None and floating_pnl > ZERO:
                tags.append("盈利提现")
            elif floating_pnl is None or floating_pnl == ZERO:
                tags.append("持仓中提现")
            else:
                tags.append("浮亏抽血")
        elif minutes_since_last_close is not None and 0 <= minutes_since_last_close <= 180:
            tags.append(f"全平后{minutes_since_last_close}m提走余款")
        else:
            tags.append("空仓提现")

    return TransferEvaluation(
        direction=direction,
        principal_ratio_pct=ratio,
        context_tags=tags,
        matched_topics=matched,
        risk_reason=risk_reason,
        rule_version=rule_version,
    )


def resolve_effective_topic(target: TargetSubscription, topic: str) -> tuple[bool, str]:
    """Return (effective_bool, source) where source is 'override' or 'global'."""
    override = target.overrides.get(topic, OverrideState.INHERIT.value)
    if override == OverrideState.ON.value:
        return True, "override"
    if override == OverrideState.OFF.value:
        return False, "override"
    if topic == Topic.POSITION.value:
        return target.default_position, "global"
    if topic == Topic.FUNDS.value:
        return target.default_funds, "global"
    return target.default_risk, "global"


def is_in_quiet_hours(at_ms: int, start_hhmm: str, end_hhmm: str) -> bool:
    """Check whether timestamp falls inside quiet hours in UTC+8 (supports overnight wrap)."""
    local = ms_to_utc8(at_ms)
    cur_min = local.hour * 60 + local.minute
    try:
        sh, sm = (int(x) for x in start_hhmm.split(":"))
        eh, em = (int(x) for x in end_hhmm.split(":"))
    except ValueError:
        return False
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def select_recipients(
    *,
    matched_topics: list[str],
    targets: list[TargetSubscription],
    trader_muted: bool,
    quiet: QuietHoursConfig,
    at_ms: int,
) -> list[TargetSubscription]:
    """Compute deduplicated union of targets matching any topic, respecting mute & DND."""
    if quiet.global_mute or trader_muted:
        return []
    in_dnd = quiet.dnd_enabled and is_in_quiet_hours(at_ms, quiet.dnd_start_hhmm, quiet.dnd_end_hhmm)
    topic_set = set(matched_topics)
    has_risk = Topic.RISK.value in topic_set

    chosen: list[TargetSubscription] = []
    seen_ids: set[str] = set()
    for target in sorted(targets, key=lambda t: (t.channel, t.target_id)):
        if not target.enabled or target.target_id in seen_ids:
            continue
        effective_map = {k: resolve_effective_topic(target, k)[0] for k in (Topic.POSITION.value, Topic.FUNDS.value, Topic.RISK.value)}
        if not any(effective_map.get(k, False) for k in topic_set):
            continue
        if in_dnd and not (quiet.allow_risk_breakthrough and has_risk and effective_map[Topic.RISK.value]):
            continue
        seen_ids.add(target.target_id)
        chosen.append(target)
    return chosen
