from __future__ import annotations

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Single SQLAlchemy DeclarativeBase isolated from database/engine helpers to avoid import cycles."""
