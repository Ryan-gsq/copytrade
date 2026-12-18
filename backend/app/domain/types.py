from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Shanghai"
TZ_UTC8 = timezone(timedelta(hours=8))


def resolve_tz(tz_name: str | None = None) -> tzinfo:
    """Resolve IANA timezone name, falling back to system TZ env, then Asia/Shanghai (UTC+8)."""
    candidate = (tz_name or os.environ.get("TZ") or DEFAULT_TIMEZONE).strip()
    if candidate:
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    try:
        return ZoneInfo(DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return TZ_UTC8


def format_tz_label(tz: tzinfo, *, at_ms: int | None = None) -> str:
    """Format a timezone offset as compact label like UTC+8, UTC+5:30, UTC-5, UTC."""
    ref = datetime.fromtimestamp((at_ms / 1000.0), tz=tz) if at_ms is not None else datetime.now(tz)
    offset = ref.utcoffset()
    if offset is None:
        return "UTC+8"
    total_min = int(offset.total_seconds() // 60)
    if total_min == 0:
        return "UTC"
    sign = "+" if total_min > 0 else "-"
    abs_min = abs(total_min)
    h, m = divmod(abs_min, 60)
    return f"UTC{sign}{h}" if m == 0 else f"UTC{sign}{h}:{m:02d}"


class Topic(StrEnum):
    POSITION = "position"
    FUNDS = "funds"
    RISK = "risk"


class EventAction(StrEnum):
    OPEN = "OPEN"
    ADD = "ADD"
    REDUCE = "REDUCE"
    CLOSE = "CLOSE"
    REVERSE = "REVERSE"
    DEPOSIT = "DEPOSIT"
    WITHDRAW = "WITHDRAW"
    RISK_BREACH = "RISK_BREACH"


class PositionSide(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class SyncStatus(StrEnum):
    SYNCING = "syncing"
    HEALTHY = "healthy"
    STALE = "stale"
    PAUSED = "paused"


class OverrideState(StrEnum):
    INHERIT = "inherit"
    ON = "on"
    OFF = "off"


class Channel(StrEnum):
    TELEGRAM = "telegram"
    WEBPUSH = "webpush"


ZERO = Decimal("0")
HUNDRED = Decimal("100")


def to_decimal(value: Any, default: Decimal = ZERO) -> Decimal:
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    try:
        res = Decimal(str(value).strip())
        return res if res.is_finite() else default
    except (InvalidOperation, ValueError, TypeError):
        return default


def d_str(value: Decimal | None, places: int | None = None) -> str | None:
    if value is None:
        return None
    v = value
    if places is not None:
        q = Decimal(10) ** -places
        v = v.quantize(q)
    text = format(v, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


def ms_to_utc_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")


def ms_to_utc8(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=resolve_tz())


def ms_to_tz(ms: int, tz: tzinfo | str | None = None) -> datetime:
    resolved = tz if isinstance(tz, tzinfo) else resolve_tz(tz)
    return datetime.fromtimestamp(ms / 1000.0, tz=resolved)


@dataclass(frozen=True)
class PositionSnapshotItem:
    symbol: str
    position_side: str  # LONG, SHORT, or BOTH
    quantity: Decimal  # signed when BOTH, positive otherwise
    entry_price: Decimal
    mark_price: Decimal
    leverage: Decimal = Decimal("1")
    isolated: bool = False
    unrealized_pnl: Decimal | None = None
    notional_value: Decimal = ZERO
    is_estimated: bool = False
    opened_at_ms: int | None = None


@dataclass(frozen=True)
class NormalizedPosition:
    symbol: str
    side: PositionSide
    quantity: Decimal
    entry_price: Decimal
    mark_price: Decimal
    leverage: Decimal
    isolated: bool
    unrealized_pnl: Decimal
    unrealized_pnl_pct: Decimal
    notional_value: Decimal
    is_estimated: bool
    is_one_way: bool
    opened_at_ms: int | None = None


@dataclass(frozen=True)
class TransferFact:
    source_id: str
    occurred_at_ms: int
    direction: str  # DEPOSIT, WITHDRAW
    trans_type: str  # LEAD_INVEST, LEAD_DEPOSIT, LEAD_WITHDRAW
    coin: str
    amount: Decimal
    from_account: str | None = None
    to_account: str | None = None


@dataclass(frozen=True)
class TargetSubscription:
    target_id: str
    channel: str
    label: str
    enabled: bool
    default_position: bool
    default_funds: bool
    default_risk: bool
    overrides: dict[str, str] = field(default_factory=dict)  # topic -> inherit/on/off


@dataclass(frozen=True)
class QuietHoursConfig:
    global_mute: bool = False
    dnd_enabled: bool = False
    dnd_start_hhmm: str = "23:00"  # UTC+8
    dnd_end_hhmm: str = "08:00"  # UTC+8
    allow_risk_breakthrough: bool = True


@dataclass(frozen=True)
class HysteresisRule:
    rule_id: str
    name: str
    metric: str
    unit: str
    comparator: str  # gte, lte
    trigger_value: Decimal
    recover_value: Decimal
    enabled: bool
    version: int


@dataclass(frozen=True)
class HysteresisTransition:
    new_triggered: bool
    transition: str | None  # TRIGGERED, RECOVERED, None
