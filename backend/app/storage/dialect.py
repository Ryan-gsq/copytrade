from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session


def insert_or_ignore(session: Session, model: Any, *, values: dict[str, Any], index_elements: list[str]) -> Any:
    """Build a dialect-appropriate INSERT ... ON CONFLICT DO NOTHING statement (SQLite & PostgreSQL)."""
    bind = session.get_bind()
    dialect = bind.dialect.name if bind is not None else "sqlite"
    if dialect == "postgresql":
        return pg_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
    return sqlite_insert(model).values(**values).on_conflict_do_nothing(index_elements=index_elements)
