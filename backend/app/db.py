from __future__ import annotations

import logging
import os
import random
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .config import Settings
from .storage.base import Base as Base
from .storage.migrations import adopt_and_upgrade, verify_schema_at_head

logger = logging.getLogger(__name__)


def _configure_sqlite_connection(dbapi_conn: Any, _record: Any) -> None:
    if not isinstance(dbapi_conn, sqlite3.Connection):
        return
    # Let SQLAlchemy manage explicit transactions via BEGIN IMMEDIATE when needed
    dbapi_conn.isolation_level = None
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=15000")
        for attempt in range(8):
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1) + random.uniform(0, 0.05))
    finally:
        cursor.close()


def _on_begin(conn: Any) -> None:
    conn.exec_driver_sql("BEGIN")


def create_db_engine(settings: Settings) -> Engine:
    url = settings.sqlalchemy_url
    if url == "sqlite:///:memory:":
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30.0},
            poolclass=StaticPool,
            future=True,
        )
    else:
        settings.db_file.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30.0},
            pool_pre_ping=True,
            future=True,
        )
    event.listen(engine, "connect", _configure_sqlite_connection)
    event.listen(engine, "begin", _on_begin)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


def init_schema(engine: Engine, settings: Settings) -> None:
    """Ensure database schema is at Alembic head.

    In Docker production (`AUTO_MIGRATE=false`), the dedicated one-shot `migrate` service runs
    `adopt_and_upgrade()` before `api` and `worker` start, so this only verifies revision compatibility.
    In local dev/tests (`AUTO_MIGRATE=true`), this adopts/upgrades safely under an exclusive lock.
    """
    if not settings.auto_migrate:
        verify_schema_at_head(engine)
        return

    lock_path = None if settings.database_path == ":memory:" else settings.db_file.with_suffix(".init.lock")
    lock_fd: int | None = None
    if lock_path is not None:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 30.0
        while True:
            try:
                lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(lock_fd, str(os.getpid()).encode("ascii"))
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > 60:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for migration lock {lock_path}") from None
                time.sleep(0.1)

    try:
        adopt_and_upgrade(engine)
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            if lock_path is not None:
                lock_path.unlink(missing_ok=True)


@contextmanager
def immediate_transaction(session: Session) -> Iterator[None]:
    """Run a serialized SQLite write transaction using BEGIN IMMEDIATE and commit on exit."""
    if session.info.get("_in_immediate_tx"):
        with session.begin_nested():
            yield
        return

    had_writes = False
    if session.in_transaction():
        if session.new or session.dirty or session.deleted:
            session.flush()
            had_writes = True
        else:
            # End read-only autobegin so we can acquire BEGIN IMMEDIATE cleanly
            session.rollback()

    session.info["_in_immediate_tx"] = True
    try:
        conn = session.connection()
        if conn.dialect.name == "sqlite" and not had_writes:
            dbapi = conn.connection.dbapi_connection
            if dbapi is not None:
                if dbapi.in_transaction:
                    dbapi.execute("ROLLBACK")
                for attempt in range(12):
                    try:
                        dbapi.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or attempt == 11:
                            raise
                        time.sleep(0.05 * (attempt + 1) + random.uniform(0, 0.05))
        yield
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.info.pop("_in_immediate_tx", None)


def now_ms() -> int:
    return int(time.time() * 1000)


def check_db_ok(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
