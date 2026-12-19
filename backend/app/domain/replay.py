from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from typing import Any

from .engine import ExistingPositionState, PositionDelta, diff_positions, normalize_positions
from .types import ZERO, EventAction, NormalizedPosition, PositionSnapshotItem, to_decimal

# Binance position timestamps can lag their corresponding fills by one millisecond.
_POSITION_LAG_MS = 1


def _order_sort_key(o: dict[str, Any]) -> tuple[int, int, int, int]:
    ut = int(o.get("order_update_time_ms") or 0)
    ot = int(o.get("order_time_ms") or ut)
    # On exact same-ms tie, process closing fills (realized_pnl != 0) before opening fills
    is_open_fill = 0 if to_decimal(o.get("realized_pnl")) != ZERO else 1
    return (ut, ot, is_open_fill, int(o.get("id") or 0))


def _apply_fill(net: Decimal, avg: Decimal, change: Decimal, price: Decimal) -> tuple[Decimal, Decimal]:
    """Signed quantity and moving entry price after a fill, including one-way reversals."""
    after = net + change
    if net == ZERO or net * after < ZERO:
        avg = price
    elif net * change > ZERO:
        avg = (avg * abs(net) + price * abs(change)) / abs(after)
    return after, avg


def replay_live_deltas(
    previous: dict[tuple[str, str], ExistingPositionState],
    current: dict[tuple[str, str], NormalizedPosition],
    fills: list[dict[str, Any]],
    untrusted: set[str],
) -> list[tuple[int, PositionDelta]]:
    """Keep intrapoll round trips only when the final quantities match the full replay."""
    positions: dict[tuple[str, str], ExistingPositionState | NormalizedPosition] = dict(previous)
    changes: list[tuple[int, PositionDelta]] = []
    for order in sorted(fills, key=_order_sort_key):
        symbol = order["symbol"]
        if symbol in untrusted:
            continue
        mode = order["position_side"]
        one_way = mode == "BOTH"
        before = {k: p for k, p in positions.items() if k[0] == symbol and (one_way or k[1] == mode)}
        if len(before) > 1 or mode not in ("LONG", "SHORT", "BOTH") or order["side"] not in ("BUY", "SELL"):
            untrusted.add(symbol)
            continue
        old = next(iter(before.values()), None)
        net = old.quantity if old else ZERO
        if old and old.side == "SHORT":
            net = -net
        price = to_decimal(order["avg_price"])
        qty = to_decimal(order["executed_qty"])
        change = qty if order["side"] == "BUY" else -qty
        if price <= ZERO or qty <= ZERO or (net * change >= ZERO and to_decimal(order["realized_pnl"]) != ZERO):
            untrusted.add(symbol)
            continue
        after, entry = _apply_fill(net, old.entry_price if old else ZERO, change, price)
        side = "LONG" if after > ZERO else "SHORT"
        if after != ZERO and not one_way and side != mode:
            untrusted.add(symbol)
            continue
        reference = current.get((symbol, side)) or old
        item = PositionSnapshotItem(
            symbol, side, abs(after), entry, price,
            leverage=reference.leverage if reference else Decimal("1"),
            is_estimated=True,
        )
        updated = normalize_positions([item])
        (delta,) = diff_positions(before, updated, one_way_symbols={symbol} if one_way else set())
        if delta.action == EventAction.CLOSE:
            delta = replace(delta, price=price, unrealized_pnl=to_decimal(order["realized_pnl"]))
        changes.append((order["order_update_time_ms"], delta))
        for key in before:
            del positions[key]
        positions.update(updated)

    for key in positions.keys() | current.keys():
        if key not in positions or key not in current or positions[key].quantity != current[key].quantity:
            untrusted.add(key[0])
    return [(ts, delta) for ts, delta in changes if delta.symbol not in untrusted]


def replay_position_at_time(
    sym_orders: list[dict[str, Any]],
    *,
    start_ms: int,
    target_ms: int,
    side: str,
    is_hedge: bool = False,
) -> tuple[Decimal, Decimal] | None:
    """Replay sorted orders from a clean zero-position `start_ms` up to `target_ms`.

    Returns `(qty, moving_avg_entry)` for the matching `side`, or `None` if no matching fills.
    """
    ordered = sorted(sym_orders, key=_order_sort_key)
    want_side = side.upper()
    if is_hedge:
        net = ZERO
        avg = ZERO
        seen = False
        for o in ordered:
            if str(o.get("position_side") or "").upper() != want_side:
                continue
            ut = int(o.get("order_update_time_ms") or 0)
            if ut < start_ms or ut > target_ms:
                continue
            q = to_decimal(o.get("executed_qty"))
            p = to_decimal(o.get("avg_price"))
            if q <= ZERO:
                continue
            seen = True
            o_side = str(o.get("side") or "BUY").upper()
            is_inc = (want_side == "LONG" and o_side == "BUY") or (want_side == "SHORT" and o_side == "SELL")
            net, avg = _apply_fill(net, avg, q if is_inc else -min(q, net), p)
        return (net, avg) if seen else None

    net_signed = ZERO
    avg = ZERO
    seen = False
    for o in ordered:
        ut = int(o.get("order_update_time_ms") or 0)
        if ut < start_ms or ut > target_ms:
            continue
        q = to_decimal(o.get("executed_qty"))
        p = to_decimal(o.get("avg_price"))
        if q <= ZERO:
            continue
        seen = True
        delta = q if str(o.get("side") or "BUY").upper() == "BUY" else -q
        net_signed, avg = _apply_fill(net_signed, avg, delta, p)
    if not seen:
        return None
    if want_side == "LONG":
        return (max(ZERO, net_signed), avg)
    return (max(ZERO, -net_signed), avg)


def reconstruct_hidden_positions(
    position_history: list[dict[str, Any]],
    mark_prices: dict[str, Decimal],
    *,
    orders: list[dict[str, Any]] | None = None,
    last_all_closed_by_symbol: dict[str, int] | None = None,
    last_all_closed_by_key: dict[tuple[str, str], int] | None = None,
    last_leverage_by_symbol: dict[str, Decimal] | None = None,
    closed_windows_by_symbol: dict[str, list[tuple[int, int, str]]] | None = None,
    oldest_order_ms: int | None = None,
    untrusted_out: set[str] | None = None,
) -> tuple[list[PositionSnapshotItem], set[str]]:
    """Reconstruct open positions when positionShow=false by combining position-history + order replay.

    Key invariants:
      1. When order history covers the clean lifecycle anchor, ALWAYS use the replayed moving-average
         `avg_entry` (live entryPrice) instead of `position-history.avgCost` (cumulative mean of all
         buy fills ignoring partial closes).
      2. For one-way (`BOTH`) positions, walk back only through adjacent lifecycles linked by
         an order spanning both the previous close and the next open, including same-ms flips.
      3. Never fabricate positions from arbitrary 25% guesses or truncated history when orders don't
         cover the anchor; report affected symbols via `untrusted_out` so callers keep the last trusted
         position state instead of falsely deleting it.
    """
    pc_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    pc_by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in position_history:
        if str(row.get("status") or "").lower() != "partially closed":
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if not sym:
            continue
        side = "SHORT" if str(row.get("side") or "").strip().upper() == "SHORT" else "LONG"
        pc_by_key[(sym, side)] = row
        pc_by_symbol[sym].append(row)

    orders_by_sym: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for o in orders or []:
        sym = str(o.get("symbol") or "").strip().upper()
        if sym:
            orders_by_sym[sym].append(o)
    for sym_orders in orders_by_sym.values():
        sym_orders.sort(key=_order_sort_key)

    closed_sym = last_all_closed_by_symbol or {}
    closed_key = last_all_closed_by_key or {}
    lev_sym = last_leverage_by_symbol or {}
    windows_sym = closed_windows_by_symbol or {}

    items: list[PositionSnapshotItem] = []
    one_way: set[str] = set()
    all_symbols = sorted(set(pc_by_symbol) | set(orders_by_sym))

    def _closing_fill_index(
        sym_orders: list[dict[str, Any]], closed_ms: int, closed_side: str, next_open_ms: int,
    ) -> int | None:
        closing_side = "BUY" if closed_side.upper() == "SHORT" else "SELL"
        earliest_update = closed_ms - _POSITION_LAG_MS if closed_ms == next_open_ms else next_open_ms
        for index in range(len(sym_orders) - 1, -1, -1):
            order = sym_orders[index]
            updated = int(order.get("order_update_time_ms") or 0)
            if updated < earliest_update:
                break
            if (
                int(order.get("order_time_ms") or updated) <= closed_ms
                and str(order.get("side") or "").upper() == closing_side
                and str(order.get("position_side") or "BOTH").upper() == "BOTH"
                and to_decimal(order.get("executed_qty")) > ZERO
            ):
                return index
        return None

    for sym in all_symbols:
        sym_orders = orders_by_sym.get(sym, [])
        pcs = pc_by_symbol.get(sym, [])
        sym_wins = sorted(windows_sym.get(sym, []), key=lambda w: (w[1], w[0]))
        mark = mark_prices.get(sym) or ZERO

        # Determine hedge mode from the CURRENT lifecycle's orders (not stale historical mode),
        # or if BOTH LONG & SHORT Partially Closed entries coexist simultaneously.
        pc_sides = {("SHORT" if str(r.get("side") or "").strip().upper() == "SHORT" else "LONG") for r in pcs}
        latest_anchor = max(
            [int(r.get("opened") or 0) for r in pcs] + [int(closed_sym.get(sym, 0))] + [w[1] for w in sym_wins[-1:]],
            default=0,
        )
        recent_orders = [o for o in sym_orders if int(o.get("order_update_time_ms") or 0) >= latest_anchor]
        if not recent_orders:
            recent_orders = sym_orders[-10:]
        is_hedge = len(pc_sides) > 1 or any(
            str(o.get("position_side") or "BOTH").upper() in ("LONG", "SHORT") for o in recent_orders
        )

        if is_hedge:
            for side in ("LONG", "SHORT"):
                pc = pc_by_key.get((sym, side))
                anchor = int(pc.get("opened") or 0) if pc else int(closed_key.get((sym, side), 0))
                side_orders = [o for o in sym_orders if str(o.get("position_side") or "").upper() == side]
                orders_cover = (
                    oldest_order_ms is None
                    or (anchor > 0 and oldest_order_ms <= anchor)
                    or (anchor == 0 and pc is None)
                )
                net = ZERO
                avg_entry = ZERO
                first_open: int | None = None
                first_has_pnl = False
                replayed_any = False

                if orders_cover and side_orders:
                    for o in side_orders:
                        ut = int(o.get("order_update_time_ms") or 0)
                        if (pc and ut < anchor) or (not pc and ut <= anchor):
                            continue
                        q = to_decimal(o.get("executed_qty"))
                        p = to_decimal(o.get("avg_price"))
                        if q <= ZERO:
                            continue
                        if not replayed_any:
                            first_has_pnl = to_decimal(o.get("realized_pnl")) != ZERO
                        replayed_any = True
                        o_side = str(o.get("side") or "BUY").upper()
                        is_increase = (side == "LONG" and o_side == "BUY") or (side == "SHORT" and o_side == "SELL")
                        if is_increase and net == ZERO:
                            first_open = ut
                        net, avg_entry = _apply_fill(net, avg_entry, q if is_increase else -min(q, net), p)
                        if net == ZERO:
                            first_open = None
                elif pc is not None:
                    # Orders don't cover Partially Closed anchor: fall back strictly to maxOI - closedVol if > 0
                    if untrusted_out is not None:
                        untrusted_out.add(sym)
                    max_oi = to_decimal(pc.get("maxOpenInterest"))
                    closed_vol = to_decimal(pc.get("closedVolume"))
                    if max_oi - closed_vol > ZERO:
                        net = max_oi - closed_vol
                    else:
                        continue
                else:
                    continue

                if net <= ZERO:
                    continue
                if pc is None and anchor == 0 and oldest_order_ms is not None and (
                    (first_open is not None and first_open <= oldest_order_ms) or first_has_pnl
                ):
                    continue
                # Prefer replayed moving-avg entry when orders cover anchor
                entry = (
                    avg_entry
                    if (orders_cover and replayed_any and avg_entry > ZERO)
                    else (to_decimal(pc.get("avgCost")) if pc and to_decimal(pc.get("avgCost")) > ZERO else avg_entry)
                )
                if entry <= ZERO:
                    continue
                mp = mark if mark > ZERO else (to_decimal(pc.get("avgClosePrice")) if pc else entry) or entry
                lev = to_decimal(pc.get("leverage"), ZERO) if pc else lev_sym.get(sym, ZERO)
                if lev <= ZERO:
                    lev = Decimal("1")
                upnl = (mp - entry) * net if side == "LONG" else (entry - mp) * net
                opened = int(pc.get("opened") or 0) if pc else (first_open or 0)
                items.append(
                    PositionSnapshotItem(
                        symbol=sym,
                        position_side=side,
                        quantity=net,
                        entry_price=entry,
                        mark_price=mp,
                        leverage=lev,
                        isolated=bool(pc and str(pc.get("isolated", "")).lower() == "isolated"),
                        unrealized_pnl=upnl,
                        notional_value=net * mp,
                        is_estimated=True,
                        opened_at_ms=opened if opened > 0 else None,
                    )
                )
            continue

        # One-way mode (positionSide == BOTH)
        pc = pcs[0] if pcs else None
        last_close = max(int(closed_sym.get(sym, 0)), sym_wins[-1][1] if sym_wins else 0)
        anchor = int(pc.get("opened") or 0) if pc else last_close
        anchor_side = str(pc.get("side") or "").upper() if pc else ""
        closing_fills: set[int] = set()
        for opened_ms, closed_ms, closed_side in reversed(sym_wins):
            if closed_ms > anchor or (not closing_fills and closed_ms != last_close):
                break
            # A late fill from an older cycle cannot bridge a gap to a later opening.
            closing_index = _closing_fill_index(sym_orders, closed_ms, closed_side, anchor)
            if closing_index is None:
                break
            if oldest_order_ms is not None and opened_ms < oldest_order_ms:
                # A delayed close cannot be split into close and reversal without the opening fills.
                updated_ms = int(sym_orders[closing_index].get("order_update_time_ms") or 0)
                if updated_ms > closed_ms or pc or closing_fills:
                    anchor = opened_ms
                    if untrusted_out is not None:
                        untrusted_out.add(sym)
                break
            closing_fills.add(closing_index)
            anchor = opened_ms
            anchor_side = closed_side.upper()

        start_ms = anchor + 1 if pc is None and not closing_fills else anchor
        # Never extend the opening boundary into an earlier confirmed close.
        early_fill_ms = anchor - _POSITION_LAG_MS
        opening_side = "BUY" if anchor_side == "LONG" else "SELL"
        allow_early_open = bool(anchor_side) and last_close != early_fill_ms and all(
            closed != early_fill_ms for _, closed, _ in sym_wins
        )

        # For a brand-new symbol (pc is None and anchor == 0), still replay; truncated guard runs below.
        orders_cover_anchor = (
            not sym_orders
            or oldest_order_ms is None
            or (oldest_order_ms <= anchor if anchor > 0 else pc is None)
        )
        net_signed = ZERO
        avg_entry = ZERO
        first_open = None
        first_has_pnl = False
        replayed_any = False

        if orders_cover_anchor and (pc is not None or anchor > 0 or sym_orders):
            for index, o in enumerate(sym_orders):
                ut = int(o.get("order_update_time_ms") or 0)
                if ut < start_ms and not (
                    allow_early_open and ut == early_fill_ms
                    and str(o.get("side") or "").upper() == opening_side
                    and to_decimal(o.get("realized_pnl")) == ZERO
                ):
                    continue
                q = to_decimal(o.get("executed_qty"))
                p = to_decimal(o.get("avg_price"))
                if q <= ZERO:
                    continue
                if not replayed_any:
                    first_has_pnl = to_decimal(o.get("realized_pnl")) != ZERO
                replayed_any = True
                delta = q if str(o.get("side") or "BUY").upper() == "BUY" else -q
                new_net, avg_entry = _apply_fill(net_signed, avg_entry, delta, p)
                # A confirmed close discards any same-side residue from missing fills.
                # Only the excess of a reversal can survive in the fill's direction.
                if index in closing_fills and new_net * delta < ZERO:
                    new_net = ZERO
                if net_signed == ZERO or net_signed * new_net < ZERO:
                    first_open = ut
                elif new_net == ZERO:
                    first_open = None
                net_signed = new_net

        used_replay = replayed_any and orders_cover_anchor and bool(sym_orders)
        if not used_replay:
            if pc is None:
                continue
            # A quantity inferred from peak exposure is useful for display only.
            if untrusted_out is not None:
                untrusted_out.add(sym)
            max_oi = to_decimal(pc.get("maxOpenInterest"))
            closed_vol = to_decimal(pc.get("closedVolume"))
            est_qty = max_oi - closed_vol
            if est_qty <= ZERO:
                continue
            pc_side = "SHORT" if str(pc.get("side") or "").strip().upper() == "SHORT" else "LONG"
            net_signed = est_qty if pc_side == "LONG" else -est_qty

        if net_signed == ZERO:
            continue
        if pc is None and anchor == 0 and oldest_order_ms is not None and (
            (first_open is not None and first_open <= oldest_order_ms) or first_has_pnl
        ):
            continue

        side = "LONG" if net_signed > ZERO else "SHORT"
        qty = abs(net_signed)
        entry = (
            avg_entry
            if (used_replay and avg_entry > ZERO)
            else (to_decimal(pc.get("avgCost")) if pc and to_decimal(pc.get("avgCost")) > ZERO else avg_entry)
        )
        if entry <= ZERO:
            continue
        mp = mark if mark > ZERO else (to_decimal(pc.get("avgClosePrice")) if pc else entry) or entry
        lev = to_decimal(pc.get("leverage"), ZERO) if pc else lev_sym.get(sym, ZERO)
        if lev <= ZERO:
            lev = Decimal("1")
        upnl = (mp - entry) * qty if side == "LONG" else (entry - mp) * qty
        opened = (
            int(pc.get("opened") or 0)
            if (pc and not closing_fills)
            else (first_open or (int(pc.get("opened") or 0) if pc else 0))
        )
        one_way.add(sym)
        items.append(
            PositionSnapshotItem(
                symbol=sym,
                position_side=side,
                quantity=qty,
                entry_price=entry,
                mark_price=mp,
                leverage=lev,
                isolated=bool(pc and str(pc.get("isolated", "")).lower() == "isolated"),
                unrealized_pnl=upnl,
                notional_value=qty * mp,
                is_estimated=True,
                opened_at_ms=opened if opened > 0 else None,
            )
        )
    return items, one_way
