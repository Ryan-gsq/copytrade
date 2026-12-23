from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from .types import ZERO

type EquityStatus = Literal["verified", "provisional", "suspect", "unavailable"]
type Interval = tuple[Decimal, Decimal]

MIN_CALIBRATION_TOLERANCE = Decimal("5")
CALIBRATION_TOLERANCE_RATE = Decimal("0.0001")
DRIFT_RATE_PER_HOUR = Decimal("0.00005")
VERIFIED_BASE_HALF_WIDTH = Decimal("100")
VERIFIED_BUFFER_RATE = Decimal("0.05")
WINDOW_LOOKBACK_MS = 15 * 60_000
WINDOW_PREV_BUFFER_MS = 5 * 60_000
OBS_MAX_AGE_MS = 60 * 60_000
OBS_MAX_COUNT = 3
RECHECK_BACKOFF_MS: tuple[int, ...] = (60_000, 120_000, 300_000, 600_000)
ORDER_RATE_LIMIT_BACKOFF_MS: tuple[int, ...] = (5_000, 10_000, 20_000, 40_000, 60_000)


def parse_strict_decimal(value: Any) -> Decimal | None:
    """Parse a finite Decimal, preserving valid zero and rejecting missing/bool/NaN/Inf."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            d = Decimal(stripped)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        d = Decimal(str(value).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def is_isolated(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "isolated", "1"}


def freshness_thresholds(poll_interval_seconds: int, equity_interval_seconds: int) -> tuple[int, int, int]:
    """Return (position_max_age_ms, detail_max_age_ms, calibration_max_age_ms)."""
    pos_ms = max(60_000, 3 * max(5, poll_interval_seconds) * 1000)
    detail_ms = max(15 * 60_000, 3 * max(60, equity_interval_seconds) * 1000)
    cal_ms = max(30 * 60_000, 2 * max(60, equity_interval_seconds) * 1000 + 15 * 60_000)
    return pos_ms, detail_ms, cal_ms


def obs_max_age_ms(equity_interval_seconds: int = 300) -> int:
    return max(OBS_MAX_AGE_MS, 2 * max(60, equity_interval_seconds) * 1000 + 15 * 60_000)


def calibration_tolerance(total_notional: Decimal) -> Decimal:
    return max(MIN_CALIBRATION_TOLERANCE, CALIBRATION_TOLERANCE_RATE * max(total_notional, ZERO))


def verified_half_width_limit(liquidation_buffer: Decimal | None) -> Decimal:
    buf = max(liquidation_buffer, ZERO) if liquidation_buffer is not None else ZERO
    return max(VERIFIED_BASE_HALF_WIDTH, VERIFIED_BUFFER_RATE * buf)


def drift_widening(total_notional: Decimal, elapsed_ms: int) -> Decimal:
    if elapsed_ms <= 0 or total_notional <= ZERO:
        return ZERO
    hours = Decimal(elapsed_ms) / Decimal(3_600_000)
    return DRIFT_RATE_PER_HOUR * total_notional * hours


@dataclass(frozen=True)
class SettlementRow:
    id: int
    lifecycle_id: str
    effective_at_ms: int
    gross_pnl: Decimal
    net_pnl: Decimal

    @property
    def adjustment(self) -> Decimal:
        return self.net_pnl - self.gross_pnl


def wallet_settlement_adjustment(
    settlements: list[SettlementRow],
    anchor_ms: int,
    through_ms: int | None = None,
) -> Decimal:
    """Compute R(a, t]: per-lifecycle delta between latest adjustment <= t and latest <= a."""
    if not settlements:
        return ZERO
    by_life: dict[str, list[SettlementRow]] = defaultdict(list)
    for row in settlements:
        by_life[row.lifecycle_id].append(row)
    total = ZERO
    for rows in by_life.values():
        rows.sort(key=lambda r: (r.effective_at_ms, r.id))
        base = ZERO
        latest = ZERO
        for row in rows:
            if row.effective_at_ms <= anchor_ms:
                base = row.adjustment
            if through_ms is None or row.effective_at_ms <= through_ms:
                latest = row.adjustment
        total += latest - base
    return total


def merge_intervals(intervals: list[Interval]) -> list[Interval]:
    if not intervals:
        return []
    ordered = sorted((min(lo, hi), max(lo, hi)) for lo, hi in intervals)
    merged: list[Interval] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def shift_intervals(intervals: list[Interval], delta: Decimal, *, widen: Decimal = ZERO) -> list[Interval]:
    if not intervals:
        return []
    w = max(widen, ZERO)
    return [(lo + delta - w, hi + delta + w) for lo, hi in intervals]


def intersect_interval_sets(a: list[Interval], b: list[Interval]) -> list[Interval]:
    out: list[Interval] = []
    for a_lo, a_hi in a:
        for b_lo, b_hi in b:
            lo = max(a_lo, b_lo)
            hi = min(a_hi, b_hi)
            if lo <= hi:
                out.append((lo, hi))
    return merge_intervals(out)


def interval_contains(intervals: list[Interval], value: Decimal, tol: Decimal = ZERO) -> bool:
    t = max(tol, ZERO)
    return any(lo - t <= value <= hi + t for lo, hi in intervals)


def nearest_discrepancy(value: Decimal, intervals: list[Interval]) -> Decimal:
    """Return signed `value - nearest_bound` (0 if inside any interval)."""
    if not intervals:
        return ZERO
    best: Decimal | None = None
    for lo, hi in intervals:
        if lo <= value <= hi:
            return ZERO
        dist = value - lo if value < lo else value - hi
        if best is None or abs(dist) < abs(best):
            best = dist
    return best if best is not None else ZERO


def compute_interval_from_window(
    raw_balance: Decimal, u_min: Decimal, u_max: Decimal, delta_w_to_t: Decimal,
) -> Interval:
    """Shift observation window [B - U_max, B - U_min] forward to ledger time t."""
    return (raw_balance - u_max + delta_w_to_t, raw_balance - u_min + delta_w_to_t)


def pick_representative_interval(
    intervals: list[Interval], preferred: Decimal | None = None,
) -> Interval:
    """Pick containing interval if preferred matches, else narrowest interval."""
    merged = merge_intervals(intervals)
    if preferred is not None:
        containing = [iv for iv in merged if iv[0] <= preferred <= iv[1]]
        if containing:
            return min(containing, key=lambda iv: iv[1] - iv[0])
    return min(merged, key=lambda iv: iv[1] - iv[0])


@dataclass(frozen=True)
class CalibrationObservation:
    changed_at_ms: int
    raw_margin_balance: Decimal
    intervals: list[Interval]
    as_of_ms: int
    total_notional: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_at_ms": self.changed_at_ms,
            "raw_margin_balance": format(self.raw_margin_balance, "f"),
            "intervals": [[format(lo, "f"), format(hi, "f")] for lo, hi in self.intervals],
            "as_of_ms": self.as_of_ms,
            "total_notional": format(self.total_notional, "f"),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CalibrationObservation | None:
        bal = parse_strict_decimal(raw.get("raw_margin_balance"))
        notional = parse_strict_decimal(raw.get("total_notional"))
        changed_at = raw.get("changed_at_ms")
        as_of = raw.get("as_of_ms")
        ivs_raw = raw.get("intervals")
        if bal is None or not isinstance(changed_at, int) or not isinstance(as_of, int) or not isinstance(ivs_raw, list):
            return None
        ivs: list[Interval] = []
        for pair in ivs_raw:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                lo = parse_strict_decimal(pair[0])
                hi = parse_strict_decimal(pair[1])
                if lo is not None and hi is not None:
                    ivs.append((min(lo, hi), max(lo, hi)))
        if not ivs:
            return None
        return cls(
            changed_at_ms=changed_at,
            raw_margin_balance=bal,
            intervals=ivs,
            as_of_ms=as_of,
            total_notional=notional if notional is not None else ZERO,
        )


@dataclass(frozen=True)
class CalibrationDecision:
    wallet_anchor: Decimal | None
    wallet_anchor_at_ms: int | None
    wallet_lower: Decimal | None
    wallet_upper: Decimal | None
    equity_suspect: bool
    equity_discrepancy: Decimal | None
    verified: bool
    anchor_changed: bool
    status: EquityStatus
    next_backoff_step: int
    reason: str


def calibrate_wallet(
    *,
    current_anchor: Decimal | None,
    current_anchor_at_ms: int | None,
    current_wallet: Decimal | None,
    current_lower: Decimal | None,
    current_upper: Decimal | None,
    new_obs: CalibrationObservation,
    recent_obs: list[CalibrationObservation],
    delta_w_by_obs_as_of: dict[int, Decimal],
    is_flat_window: bool,
    streams_complete: bool,
    total_notional: Decimal,
    liquidation_buffer: Decimal | None,
    prev_backoff_step: int = 0,
    prev_mismatch_count: int = 0,
    now_ms_val: int | None = None,
    fallback_point: bool = False,
    prev_equity_suspect: bool = False,
    prev_equity_discrepancy: Decimal | None = None,
    prev_verified: bool = False,
    max_obs_age_ms: int = OBS_MAX_AGE_MS,
) -> tuple[CalibrationDecision, int]:
    """Pure envelope calibration returning (decision, new_mismatch_count)."""
    t = new_obs.as_of_ms
    tol = calibration_tolerance(total_notional)
    cur_ivs = merge_intervals(new_obs.intervals)
    chosen = pick_representative_interval(cur_ivs, preferred=current_wallet)

    # 1. Flat-account exact calibration
    if is_flat_window and streams_complete:
        b = new_obs.raw_margin_balance
        return (
            CalibrationDecision(
                wallet_anchor=b,
                wallet_anchor_at_ms=t,
                wallet_lower=b,
                wallet_upper=b,
                equity_suspect=False,
                equity_discrepancy=ZERO,
                verified=True,
                anchor_changed=True,
                status="verified",
                next_backoff_step=0,
                reason="flat_exact",
            ),
            0,
        )

    # 2. Startup when no anchor exists yet
    if current_anchor is None or current_wallet is None or current_anchor_at_ms is None:
        lo, hi = chosen
        mid = (lo + hi) / Decimal(2)
        return (
            CalibrationDecision(
                wallet_anchor=mid,
                wallet_anchor_at_ms=t,
                wallet_lower=None if fallback_point else lo,
                wallet_upper=None if fallback_point else hi,
                equity_suspect=False,
                equity_discrepancy=ZERO,
                verified=False,
                anchor_changed=True,
                status="provisional",
                next_backoff_step=0,
                reason="startup_fallback" if fallback_point else "startup_open",
            ),
            0,
        )

    # 2b. Transient markPriceKlines failure: preserve existing anchor, bounds, suspect & mismatch state
    if fallback_point:
        status: EquityStatus = "suspect" if prev_equity_suspect else ("verified" if prev_verified else "provisional")
        return (
            CalibrationDecision(
                wallet_anchor=current_anchor,
                wallet_anchor_at_ms=current_anchor_at_ms,
                wallet_lower=current_lower,
                wallet_upper=current_upper,
                equity_suspect=prev_equity_suspect,
                equity_discrepancy=prev_equity_discrepancy,
                verified=prev_verified,
                anchor_changed=False,
                status=status,
                next_backoff_step=prev_backoff_step,
                reason="fallback_preserve",
            ),
            prev_mismatch_count,
        )

    # 3. Ongoing calibration: check if current wallet fits inside any candidate interval within tol
    if interval_contains(cur_ivs, current_wallet, tol):
        # Gather compatible recent observations (including current) within max_obs_age_ms
        ref_ms = now_ms_val if now_ms_val is not None else t
        shifted_sets: list[list[Interval]] = [cur_ivs]
        for obs in recent_obs:
            if obs.changed_at_ms == new_obs.changed_at_ms:
                continue
            if ref_ms - obs.changed_at_ms > max_obs_age_ms:
                continue
            dw = delta_w_by_obs_as_of.get(obs.as_of_ms, ZERO)
            widen = drift_widening(max(total_notional, obs.total_notional), t - obs.as_of_ms)
            shifted = shift_intervals(obs.intervals, dw, widen=widen)
            if interval_contains(shifted, current_wallet, tol):
                shifted_sets.append(merge_intervals(shifted))

        # Bounded intersection across compatible observations (tol-padded only when deciding inclusion)
        if current_lower is not None and current_upper is not None:
            inter = intersect_interval_sets([(current_lower, current_upper)], cur_ivs)
            if not inter:
                inter = cur_ivs
        else:
            inter = cur_ivs
        for s_ivs in shifted_sets[1:]:
            narrowed = intersect_interval_sets(inter, s_ivs)
            if narrowed:
                inter = narrowed
        # Ensure we keep a valid interval containing current_wallet if possible
        chosen_inter = pick_representative_interval(inter, preferred=current_wallet)
        new_lo, new_hi = chosen_inter
        new_anchor = current_anchor
        new_anchor_at = current_anchor_at_ms
        anchor_changed = False
        if not (new_lo - tol <= current_wallet <= new_hi + tol):
            # Project anchor only if multi-observation intersection excludes current point
            new_anchor = (new_lo + new_hi) / Decimal(2)
            new_anchor_at = t
            anchor_changed = True
        half_width = (new_hi - new_lo) / Decimal(2)
        indep_count = len(shifted_sets)
        exact_flat_preserved = (
            prev_verified
            and half_width == ZERO
            and current_lower is not None
            and current_lower == current_upper
        )
        can_verify = (
            not fallback_point
            and (indep_count >= 2 or exact_flat_preserved)
            and half_width <= verified_half_width_limit(liquidation_buffer)
        )
        return (
            CalibrationDecision(
                wallet_anchor=new_anchor,
                wallet_anchor_at_ms=new_anchor_at,
                wallet_lower=new_lo,
                wallet_upper=new_hi,
                equity_suspect=False,
                equity_discrepancy=ZERO,
                verified=can_verify,
                anchor_changed=anchor_changed,
                status="verified" if can_verify else "provisional",
                next_backoff_step=0,
                reason="compatible_verified" if can_verify else "compatible_provisional",
            ),
            0,
        )

    # 4. Current wallet is OUTSIDE all candidate intervals by > tol
    discrepancy = nearest_discrepancy(current_wallet, cur_ivs)
    new_mismatch = prev_mismatch_count + 1
    if streams_complete and not fallback_point and new_mismatch >= 2:
        # Check whether the latest prior distinct observation also excluded old wallet and is mutually compatible
        prior_distinct = [
            obs for obs in recent_obs if obs.changed_at_ms != new_obs.changed_at_ms
        ]
        if prior_distinct:
            prev_obs = sorted(prior_distinct, key=lambda o: o.changed_at_ms)[-1]
            dw_prev = delta_w_by_obs_as_of.get(prev_obs.as_of_ms, ZERO)
            widen_prev = drift_widening(max(total_notional, prev_obs.total_notional), t - prev_obs.as_of_ms)
            prev_shifted = shift_intervals(prev_obs.intervals, dw_prev, widen=widen_prev)
            if not interval_contains(prev_shifted, current_wallet, tol):
                padded_prev = shift_intervals(prev_shifted, ZERO, widen=tol)
                common = intersect_interval_sets(padded_prev, cur_ivs)
                if common:
                    lo, hi = pick_representative_interval(common)
                    mid = (lo + hi) / Decimal(2)
                    return (
                        CalibrationDecision(
                            wallet_anchor=mid,
                            wallet_anchor_at_ms=t,
                            wallet_lower=lo,
                            wallet_upper=hi,
                            equity_suspect=False,
                            equity_discrepancy=ZERO,
                            verified=False,
                            anchor_changed=True,
                            status="provisional",
                            next_backoff_step=0,
                            reason="reanchored_two_compatible",
                        ),
                        0,
                    )

    next_step = min(prev_backoff_step + 1, len(RECHECK_BACKOFF_MS))
    return (
        CalibrationDecision(
            wallet_anchor=current_anchor,
            wallet_anchor_at_ms=current_anchor_at_ms,
            wallet_lower=current_lower,
            wallet_upper=current_upper,
            equity_suspect=True,
            equity_discrepancy=discrepancy,
            verified=False,
            anchor_changed=False,
            status="suspect",
            next_backoff_step=next_step,
            reason="discrepancy_suspect",
        ),
        new_mismatch,
    )
