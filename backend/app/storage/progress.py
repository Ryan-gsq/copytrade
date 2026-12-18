from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy.orm import Session

from ..models import SyncState, Trader


def _now_ms() -> int:
    return int(time.time() * 1000)


def get_sync_state(session: Session, trader_id: str, stream: str, lane: str) -> SyncState | None:
    return session.get(SyncState, (trader_id, stream, lane))


def _ensure_sync_state(session: Session, trader_id: str, stream: str, lane: str) -> SyncState | None:
    row = session.get(SyncState, (trader_id, stream, lane))
    if row is not None:
        return row
    if session.get(Trader, trader_id) is None:
        return None
    row = SyncState(
        trader_id=trader_id,
        stream=stream,
        lane=lane,
        coverage="unknown",
        failure_count=0,
        empty_streak=0,
        revision=0,
    )
    session.add(row)
    return row


def advance_sync_state(
    session: Session,
    trader_id: str,
    stream: str,
    lane: str,
    *,
    cursor: Any = ...,
    covered_from_ms: int | None = None,
    covered_to_ms: int | None = None,
    coverage: str | None = None,
    next_due_ms: int | None = None,
    at_ms: int | None = None,
    bump_revision: bool = True,
) -> SyncState | None:
    """Update persistent sync progress inside an active write transaction."""
    row = _ensure_sync_state(session, trader_id, stream, lane)
    if row is None:
        return None
    ts = at_ms if at_ms is not None else _now_ms()
    if cursor is not ...:
        row.cursor_json = None if cursor is None else json.dumps(cursor, ensure_ascii=False)
    if covered_from_ms is not None:
        row.covered_from_ms = (
            min(row.covered_from_ms, covered_from_ms) if row.covered_from_ms is not None else covered_from_ms
        )
    if covered_to_ms is not None:
        row.covered_to_ms = max(row.covered_to_ms, covered_to_ms) if row.covered_to_ms is not None else covered_to_ms
    if coverage is not None:
        row.coverage = coverage
    row.last_attempt_ms = ts
    row.last_success_ms = ts
    if next_due_ms is not None:
        row.next_due_ms = next_due_ms
    row.failure_count = 0
    row.last_error_code = None
    if bump_revision:
        row.revision += 1
    return row


def record_sync_failure(
    session: Session,
    trader_id: str,
    stream: str,
    lane: str,
    *,
    error_code: str,
    next_due_ms: int | None = None,
    at_ms: int | None = None,
) -> SyncState | None:
    row = _ensure_sync_state(session, trader_id, stream, lane)
    if row is None:
        return None
    ts = at_ms if at_ms is not None else _now_ms()
    row.last_attempt_ms = ts
    row.failure_count += 1
    row.last_error_code = error_code[:64]
    if next_due_ms is not None:
        row.next_due_ms = next_due_ms
    return row


def increment_empty_streak(session: Session, trader_id: str, stream: str = "positions", lane: str = "live") -> int:
    row = _ensure_sync_state(session, trader_id, stream, lane)
    if row is None:
        return 0
    row.empty_streak += 1
    return row.empty_streak


def reset_empty_streak(session: Session, trader_id: str, stream: str = "positions", lane: str = "live") -> None:
    row = session.get(SyncState, (trader_id, stream, lane))
    if row is not None and row.empty_streak != 0:
        row.empty_streak = 0


def is_stream_complete(session: Session, trader_id: str, stream: str, lane: str = "backfill") -> bool:
    row = session.get(SyncState, (trader_id, stream, lane))
    return row is not None and row.coverage == "complete"


def get_backfill_cursor(session: Session, trader_id: str, stream: str, lane: str = "backfill") -> Any:
    row = session.get(SyncState, (trader_id, stream, lane))
    if row is None or not row.cursor_json:
        return None
    try:
        return json.loads(row.cursor_json)
    except ValueError:
        return None


def set_backfill_cursor(
    session: Session,
    trader_id: str,
    stream: str,
    lane: str,
    cursor: Any,
    *,
    coverage: str | None = None,
) -> SyncState | None:
    row = _ensure_sync_state(session, trader_id, stream, lane)
    if row is None:
        return None
    row.cursor_json = None if cursor is None else json.dumps(cursor, ensure_ascii=False)
    if coverage is not None:
        row.coverage = coverage
    row.last_attempt_ms = _now_ms()
    return row
