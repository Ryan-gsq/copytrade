from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, inspect, text

from alembic import command

logger = logging.getLogger(__name__)

BASELINE_REVISIONS: tuple[str, ...] = ("0001_initial", "0002_order_records")


class SchemaAdoptionError(RuntimeError):
    """Raised when an existing database cannot be safely adopted into Alembic."""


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


def _normalize_type(col_type: Any) -> str:
    return str(col_type).strip().upper()


def _schema_snapshot(conn: Connection) -> dict[str, Any]:
    insp = inspect(conn)
    tables: dict[str, Any] = {}
    for tbl in sorted(insp.get_table_names()):
        if tbl == "alembic_version" or tbl.startswith("sqlite_"):
            continue
        cols = [
            {
                "name": c["name"],
                "type": _normalize_type(c["type"]),
                "nullable": bool(c.get("nullable", True)),
                "default": str(c.get("default")) if c.get("default") is not None else None,
            }
            for c in insp.get_columns(tbl)
        ]
        pk = sorted(insp.get_pk_constraint(tbl).get("constrained_columns") or [])
        fks = sorted(
            (
                tuple(fk.get("constrained_columns") or ()),
                str(fk.get("referred_table") or ""),
                tuple(fk.get("referred_columns") or ()),
                str((fk.get("options") or {}).get("ondelete") or "").upper(),
            )
            for fk in insp.get_foreign_keys(tbl)
        )
        uqs = sorted(
            (str(u.get("name") or ""), tuple(u.get("column_names") or ()))
            for u in insp.get_unique_constraints(tbl)
        )
        idxs = sorted(
            (str(i.get("name") or ""), tuple(i.get("column_names") or ()), bool(i.get("unique", False)))
            for i in insp.get_indexes(tbl)
        )
        tables[tbl] = {"columns": cols, "pk": pk, "fks": fks, "uqs": uqs, "indexes": idxs}
    return tables


def _fingerprint(snapshot: dict[str, Any]) -> str:
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _diff_snapshots(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    exp_keys = set(expected)
    act_keys = set(actual)
    for t in sorted(exp_keys - act_keys):
        diffs.append(f"missing table: {t}")
    for t in sorted(act_keys - exp_keys):
        diffs.append(f"unexpected table: {t}")
    for t in sorted(exp_keys & act_keys):
        if expected[t] != actual[t]:
            for section in ("columns", "pk", "fks", "uqs", "indexes"):
                if expected[t][section] != actual[t][section]:
                    diffs.append(f"table {t}.{section} mismatch")
    return diffs


@lru_cache(maxsize=4)
def _baseline_snapshot(revision: str, ini_str: str) -> tuple[str, dict[str, Any]]:
    mem_engine = create_engine("sqlite:///:memory:")
    try:
        cfg = make_alembic_config(Path(ini_str))
        with mem_engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
            snap = _schema_snapshot(conn)
        return _fingerprint(snap), snap
    finally:
        mem_engine.dispose()


@dataclass(frozen=True)
class MigrationReport:
    previous_revision: str | None
    stamped_revision: str | None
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
    """Safely inspect, adopt an unversioned B21/B22 SQLite DB via exact fingerprint match, and upgrade to head."""
    ini = ini_path or find_alembic_ini()
    cfg = make_alembic_config(ini)
    head = get_head_revision(ini)

    with engine.connect() as conn:
        cfg.attributes["connection"] = conn
        prev_rev = get_current_revision(conn)
        actual_snap = _schema_snapshot(conn)
        stamped: str | None = None

        if not actual_snap:
            command.upgrade(cfg, "head")
        elif prev_rev is None:
            actual_fp = _fingerprint(actual_snap)
            matched: str | None = None
            diff_notes: list[str] = []
            for cand_rev in BASELINE_REVISIONS:
                exp_fp, exp_snap = _baseline_snapshot(cand_rev, str(ini))
                if actual_fp == exp_fp:
                    matched = cand_rev
                    break
                diffs = _diff_snapshots(exp_snap, actual_snap)
                diff_notes.append(f"{cand_rev}: {', '.join(diffs[:6])}")
            if matched is None:
                raise SchemaAdoptionError(
                    "Refusing to adopt unversioned database: schema does not match any frozen baseline. "
                    + " | ".join(diff_notes)
                )
            logger.info("Adopting unversioned database matching frozen baseline %s", matched)
            command.stamp(cfg, matched)
            stamped = matched
            command.upgrade(cfg, "head")
        else:
            command.upgrade(cfg, "head")

        conn.commit()
        cur_rev = get_current_revision(conn)
        final_count = len(_schema_snapshot(conn))

    return MigrationReport(
        previous_revision=prev_rev,
        stamped_revision=stamped,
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
