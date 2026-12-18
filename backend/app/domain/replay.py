from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from .types import ZERO, PositionSnapshotItem, to_decimal


def _order_sort_key(o: dict[str, Any]) -> tuple[int, int, int, int]:
    ut = int(o.get("order_update_time_ms") or 0)
    ot = int(o.get("order_time_ms") or ut)
    # On exact same-ms tie, process closing fills (realized_pnl != 0) before opening fills
    is_open_fill = 0 if to_decimal(o.get("realized_pnl")) != ZERO else 1
    return (ut, ot, is_open_fill, int(o.get("id") or 0))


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
            if is_inc:
                avg = p if net == ZERO else (avg * net + p * q) / (net + q)
                net += q
            else:
                net = max(ZERO, net - q)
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
        new_net = net_signed + delta
        if net_signed == ZERO or (net_signed > ZERO > new_net) or (net_signed < ZERO < new_net):
            avg = p
        elif (net_signed > ZERO and delta > ZERO) or (net_signed < ZERO and delta < ZERO):
            avg = (avg * abs(net_signed) + p * q) / abs(new_net)
        net_signed = new_net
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
      2. For one-way (`BOTH`) positions, if an anchor close timestamp is straddled by a flip order
         (`order_time_ms <= close <= order_update_time_ms`) or equals an adjacent lifecycle boundary,
         walk back to the nearest clean non-straddled `opened_at_ms` inside order coverage and replay
         from zero.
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

    def _straddles(sym_orders: list[dict[str, Any]], ts_ms: int) -> bool:
        for o in sym_orders:
            ut = int(o.get("order_update_time_ms") or 0)
            ot = int(o.get("order_time_ms") or ut)
            if ot <= ts_ms <= ut:
                return True
        return False

    def _walk_back_clean_open(
        sym_orders: list[dict[str, Any]],
        sym_wins: list[tuple[int, int, str]],
        start_ms: int,
    ) -> int:
        # Walk backwards across contiguous flip lifecycles or straddling orders
        ordered_wins = sorted(sym_wins, key=lambda w: (w[1], w[0]))
        cur = start_ms
        for _ in range(len(ordered_wins) + 1):
            prev = [
                w
                for w in ordered_wins
                if w[0] < cur
                and (
                    w[1] == cur
                    or (
                        w[1] < cur
                        and any(
                            int(o.get("order_time_ms") or o.get("order_update_time_ms") or 0)
                            <= w[1]
                            < int(o.get("order_update_time_ms") or 0)
                            for o in sym_orders
                        )
                    )
                )
            ]
            if not prev:
                break
            cand = prev[-1][0]
            if oldest_order_ms is not None and cand < oldest_order_ms:
                break
            cur = cand
        return cur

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
                        if is_increase:
                            if net == ZERO:
                                first_open = ut
                                avg_entry = p
                            else:
                                avg_entry = (avg_entry * net + p * q) / (net + q)
                            net += q
                        else:
                            net = max(ZERO, net - q)
                            if net == ZERO:
                                first_open = None
                elif pc is not None:
                    # Orders don't cover Partially Closed anchor: fall back strictly to maxOI - closedVol if > 0
                    max_oi = to_decimal(pc.get("maxOpenInterest"))
                    closed_vol = to_decimal(pc.get("closedVolume"))
                    if max_oi - closed_vol > ZERO:
                        net = max_oi - closed_vol
                    else:
                        if untrusted_out is not None:
                            untrusted_out.add(sym)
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
        walked_back_start = False
        if pc is not None:
            raw_anchor = int(pc.get("opened") or 0)
            if raw_anchor > 0 and sym_wins:
                walked = _walk_back_clean_open(sym_orders, sym_wins, raw_anchor)
                anchor = walked
                walked_back_start = walked < raw_anchor
            else:
                anchor = raw_anchor
            strict_gt = False
        else:
            last_close = max(int(closed_sym.get(sym, 0)), sym_wins[-1][1] if sym_wins else 0)
            if last_close > 0 and sym_wins and _straddles(sym_orders, last_close):
                matching = [w for w in sym_wins if w[1] == last_close]
                base_open = matching[0][0] if matching else sym_wins[-1][0]
                walked = _walk_back_clean_open(sym_orders, sym_wins, base_open)
                if oldest_order_ms is None or oldest_order_ms <= walked:
                    anchor = walked
                    strict_gt = False
                    walked_back_start = True
                else:
                    anchor = last_close
                    strict_gt = True
            else:
                anchor = last_close
                strict_gt = True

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
            for o in sym_orders:
                ut = int(o.get("order_update_time_ms") or 0)
                if (strict_gt and ut <= anchor) or (not strict_gt and ut < anchor):
                    continue
                q = to_decimal(o.get("executed_qty"))
                p = to_decimal(o.get("avg_price"))
                if q <= ZERO:
                    continue
                if not replayed_any:
                    first_has_pnl = to_decimal(o.get("realized_pnl")) != ZERO
                replayed_any = True
                delta = q if str(o.get("side") or "BUY").upper() == "BUY" else -q
                new_net = net_signed + delta
                if net_signed == ZERO:
                    first_open = ut
                    avg_entry = p
                elif (net_signed > ZERO and delta > ZERO) or (net_signed < ZERO and delta < ZERO):
                    avg_entry = (avg_entry * abs(net_signed) + p * q) / abs(new_net)
                elif (net_signed > ZERO and new_net < ZERO) or (net_signed < ZERO and new_net > ZERO):
                    first_open = ut
                    avg_entry = p
                elif new_net == ZERO:
                    first_open = None
                net_signed = new_net

        used_replay = replayed_any and orders_cover_anchor and bool(sym_orders)
        if not used_replay:
            if pc is None:
                continue
            max_oi = to_decimal(pc.get("maxOpenInterest"))
            closed_vol = to_decimal(pc.get("closedVolume"))
            est_qty = max_oi - closed_vol
            if est_qty <= ZERO:
                if untrusted_out is not None:
                    untrusted_out.add(sym)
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
            if (pc and not walked_back_start)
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
