from __future__ import annotations

import json
import time
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.orm import Session

from ..models import ProjectionHead, ProjectionRun, Trader, TransferContextProjection


def _now_ms() -> int:
    return int(time.time() * 1000)


def get_projection_head(session: Session, trader_id: str, name: str) -> ProjectionHead | None:
    return session.get(ProjectionHead, (trader_id, name))


def _ensure_head(session: Session, trader_id: str, name: str) -> ProjectionHead | None:
    head = session.get(ProjectionHead, (trader_id, name))
    if head is not None:
        return head
    if session.get(Trader, trader_id) is None:
        return None
    head = ProjectionHead(trader_id=trader_id, name=name, input_revision=0, dirty_from_ms=None, active_run_id=None)
    session.add(head)
    session.flush()
    return head


def mark_projection_dirty(
    session: Session, trader_id: str, name: str, *, from_ms: int | None = None
) -> ProjectionHead | None:
    """Increment `input_revision` on the projection head so the next rebuild picks up fresh inputs."""
    head = _ensure_head(session, trader_id, name)
    if head is None:
        return None
    head.input_revision += 1
    if from_ms is not None:
        head.dirty_from_ms = min(head.dirty_from_ms, from_ms) if head.dirty_from_ms is not None else from_ms
    session.flush()
    return head


def mark_all_dirty(
    session: Session,
    *,
    trader_id: str | None = None,
    names: list[str] | None = None,
) -> int:
    target_names = names or ["daily_equity", "transfer_context", "excursions"]
    if trader_id is not None:
        tids = [trader_id] if session.get(Trader, trader_id) is not None else []
    else:
        tids = list(session.scalars(select(Trader.id)).all())
    touched = 0
    for tid in tids:
        for nm in target_names:
            if mark_projection_dirty(session, tid, nm) is not None:
                touched += 1
    return touched


def needs_rebuild(
    session: Session,
    trader_id: str,
    name: str,
    *,
    algorithm_version: int = 1,
    parameters_hash: str = "",
) -> bool:
    head = session.get(ProjectionHead, (trader_id, name))
    if head is None or head.active_run_id is None:
        return True
    run = session.get(ProjectionRun, head.active_run_id)
    if run is None or run.status != "published":
        return True
    if run.algorithm_version != algorithm_version:
        return True
    if run.input_revision != head.input_revision:
        return True
    return bool(parameters_hash and run.parameters_hash != parameters_hash)


def start_projection_run(
    session: Session,
    trader_id: str,
    name: str,
    *,
    algorithm_version: int,
    input_revision: int,
    parameters_hash: str = "",
    started_at_ms: int | None = None,
) -> ProjectionRun | None:
    if session.get(Trader, trader_id) is None:
        return None
    _ensure_head(session, trader_id, name)
    run = ProjectionRun(
        trader_id=trader_id,
        name=name,
        algorithm_version=algorithm_version,
        input_revision=input_revision,
        parameters_hash=parameters_hash,
        status="running",
        started_at_ms=started_at_ms if started_at_ms is not None else _now_ms(),
        result_count=0,
        quality_json="{}",
    )
    session.add(run)
    session.flush()
    return run


def publish_projection_run(
    session: Session,
    run_id: int,
    *,
    expected_input_revision: int,
    result_count: int,
    covered_from_ms: int | None = None,
    covered_to_ms: int | None = None,
    quality: dict[str, Any] | None = None,
    clear_dirty: bool = True,
) -> bool:
    """Atomically promote a projection run to active using CAS on `projection_heads.input_revision`.

    Returns False (and marks the run 'superseded') if new inputs bumped `input_revision` while computing.
    """
    run = session.get(ProjectionRun, run_id)
    if run is None:
        return False
    ts = _now_ms()
    head = _ensure_head(session, run.trader_id, run.name)
    if head is None:
        run.status = "superseded"
        run.finished_at_ms = ts
        return False
    prev_run_id = head.active_run_id

    # Flush pending ORM updates (e.g. mark_projection_dirty in same autoflush=False session) before CAS UPDATE
    session.flush()
    values: dict[str, Any] = {"active_run_id": run.id}
    if clear_dirty:
        values["dirty_from_ms"] = None
    res = cast(
        CursorResult[Any],
        session.execute(
            update(ProjectionHead)
            .where(
                ProjectionHead.trader_id == run.trader_id,
                ProjectionHead.name == run.name,
                ProjectionHead.input_revision == expected_input_revision,
            )
            .values(**values)
        ),
    )
    if (res.rowcount or 0) == 0:
        run.status = "superseded"
        run.finished_at_ms = ts
        run.result_count = result_count
        run.quality_json = json.dumps({**(quality or {}), "cas_conflict": True}, ensure_ascii=False)
        return False

    run.status = "published"
    run.finished_at_ms = ts
    run.result_count = result_count
    run.covered_from_ms = covered_from_ms
    run.covered_to_ms = covered_to_ms
    run.quality_json = json.dumps(quality or {}, ensure_ascii=False)

    if prev_run_id is not None and prev_run_id != run.id:
        prev = session.get(ProjectionRun, prev_run_id)
        if prev is not None and prev.status == "published":
            prev.status = "superseded"
    return True


def fail_projection_run(session: Session, run_id: int, *, error_code: str) -> None:
    run = session.get(ProjectionRun, run_id)
    if run is None:
        return
    run.status = "failed"
    run.finished_at_ms = _now_ms()
    run.error_code = error_code[:64]


def active_transfer_contexts(session: Session, trader_id: str) -> dict[int, TransferContextProjection]:
    head = session.get(ProjectionHead, (trader_id, "transfer_context"))
    if head is None or head.active_run_id is None:
        return {}
    rows = list(
        session.scalars(
            select(TransferContextProjection).where(TransferContextProjection.run_id == head.active_run_id)
        ).all()
    )
    return {r.transfer_id: r for r in rows}


def batch_active_transfer_contexts(
    session: Session, trader_ids: list[str]
) -> dict[int, TransferContextProjection]:
    """Load active transfer context rows for multiple traders in a single JOIN SELECT."""
    if not trader_ids:
        return {}
    rows = list(
        session.scalars(
            select(TransferContextProjection)
            .join(ProjectionHead, ProjectionHead.active_run_id == TransferContextProjection.run_id)
            .where(
                ProjectionHead.trader_id.in_(trader_ids),
                ProjectionHead.name == "transfer_context",
            )
        ).all()
    )
    return {r.transfer_id: r for r in rows}


def prune_old_runs(session: Session, trader_id: str, name: str, *, keep: int = 2) -> int:
    head = session.get(ProjectionHead, (trader_id, name))
    active_id = head.active_run_id if head is not None else None
    ids = list(
        session.scalars(
            select(ProjectionRun.id)
            .where(ProjectionRun.trader_id == trader_id, ProjectionRun.name == name)
            .order_by(ProjectionRun.id.desc())
        ).all()
    )
    to_drop = [rid for rid in ids[max(1, keep) :] if rid != active_id]
    if not to_drop:
        return 0
    res = cast(CursorResult[Any], session.execute(delete(ProjectionRun).where(ProjectionRun.id.in_(to_drop))))
    return int(res.rowcount or 0)
