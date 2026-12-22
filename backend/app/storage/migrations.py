from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, inspect, text

from alembic import command

logger = logging.getLogger(__name__)


class SchemaAdoptionError(RuntimeError):
    """Raised when an existing database cannot be safely migrated by Alembic."""


def find_alembic_ini() -> Path:
    candidates = [
        Path.cwd() / "alembic.ini",
        Path(__file__).resolve().parents[2] / "alembic.ini",
        Path("/app/alembic.ini"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Cannot locate alembic.ini in {[str(c) for c in candidates]}")


def make_alembic_config(ini_path: Path | None = None) -> Config:
    ini = ini_path or find_alembic_ini()
    cfg = Config(str(ini))
    cfg.set_main_option("script_location", str(ini.parent / "alembic"))
    cfg.attributes["skip_logging_config"] = True
    return cfg


def _user_table_count(conn: Connection) -> int:
    return sum(
        1 for tbl in inspect(conn).get_table_names()
        if tbl != "alembic_version" and not tbl.startswith("sqlite_")
    )


@dataclass(frozen=True)
class MigrationReport:
    previous_revision: str | None
    current_revision: str | None
    head_revision: str
    table_count: int


def get_head_revision(ini_path: Path | None = None) -> str:
    cfg = make_alembic_config(ini_path)
    script = ScriptDirectory.from_config(cfg)
    head = script.get_current_head()
    if head is None:
        raise SchemaAdoptionError("Alembic script directory has no head revision")
    return head


def get_current_revision(conn: Connection) -> str | None:
    mc = MigrationContext.configure(conn)
    return mc.get_current_revision()


def adopt_and_upgrade(engine: Engine, *, ini_path: Path | None = None) -> MigrationReport:
    """Upgrade an empty or Alembic-versioned SQLite DB to head; refuse unversioned non-empty DBs."""
    ini = ini_path or find_alembic_ini()
    cfg = make_alembic_config(ini)
    head = get_head_revision(ini)

    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        prev_rev = get_current_revision(conn)
        if prev_rev is None and _user_table_count(conn) > 0:
            raise SchemaAdoptionError("Refusing to migrate unversioned non-empty database.")
        command.upgrade(cfg, "head")
        conn.commit()
        cur_rev = get_current_revision(conn)
        final_count = _user_table_count(conn)

    return MigrationReport(
        previous_revision=prev_rev,
        current_revision=cur_rev,
        head_revision=head,
        table_count=final_count,
    )


def verify_schema_at_head(engine: Engine, *, ini_path: Path | None = None) -> str:
    """Verify the database revision matches Alembic head (used by API/Worker when auto_migrate=false)."""
    head = get_head_revision(ini_path)
    with engine.connect() as conn:
        cur = get_current_revision(conn)
    if cur != head:
        raise SchemaAdoptionError(
            f"Database revision mismatch: current={cur!r}, expected head={head!r}. "
            "Run `python -m app.cli migrate` before starting API/Worker."
        )
    return head


def backup_sqlite_database(src_path: Path, dst_path: Path) -> int:
    """Create a consistent SQLite snapshot using the Online Backup API (safe under WAL)."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dst_path))
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dst_path.stat().st_size


def run_sqlite_integrity_check(engine: Engine) -> tuple[bool, int]:
    """Return (integrity_ok, foreign_key_error_count)."""
    with engine.connect() as conn:
        if conn.dialect.name != "sqlite":
            return True, 0
        chk = conn.execute(text("PRAGMA integrity_check")).scalar()
        fks = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
    return (str(chk).lower() == "ok"), len(fks)
