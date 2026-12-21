from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session


def insert_or_ignore(_session: Session, model: Any, *, values: dict[str, Any], index_elements: list[str]) -> Any:
    """Build a SQLite INSERT ... ON CONFLICT DO NOTHING statement."""
    return sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
