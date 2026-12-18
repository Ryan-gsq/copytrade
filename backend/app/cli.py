from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import text

from .config import get_settings
from .db import create_db_engine, create_session_factory
from .security import configure_logging, verify_vapid_keypair
from .services.bootstrap import ensure_bootstrap
from .services.credentials import get_vapid_keys
from .storage.migrations import (
    adopt_and_upgrade,
    backup_sqlite_database,
    run_sqlite_integrity_check,
    verify_schema_at_head,
)

PROTECTED_TABLES = (
    "admin_sessions",
    "traders",
    "order_records",
    "transfer_records",
    "closed_positions",
    "active_positions",
    "feed_events",
    "notification_targets",
    "outbox_tasks",
    "app_secrets",
)


def _cmd_migrate() -> int:
    cfg = get_settings()
    configure_logging(cfg.log_level)
    # Ensure secret key exists atomically before bootstrap
    cfg.resolved_secret_key(allow_create=True)
    engine = create_db_engine(cfg)
    try:
        report = adopt_and_upgrade(engine)
        sf = create_session_factory(engine)
        with sf() as session:
            ensure_bootstrap(session, cfg)
        ok, fk_errs = run_sqlite_integrity_check(engine)
        print(
            json.dumps(
                {
                    "ok": ok and fk_errs == 0,
                    "previous_revision": report.previous_revision,
                    "stamped_revision": report.stamped_revision,
                    "current_revision": report.current_revision,
                    "head_revision": report.head_revision,
                    "table_count": report.table_count,
                    "integrity_ok": ok,
                    "foreign_key_errors": fk_errs,
                }
            )
        )
        return 0 if (ok and fk_errs == 0) else 1
    finally:
        engine.dispose()


def _cmd_verify() -> int:
    cfg = get_settings()
    configure_logging(cfg.log_level)
    engine = create_db_engine(cfg)
    try:
        head = verify_schema_at_head(engine)
        ok, fk_errs = run_sqlite_integrity_check(engine)
        counts: dict[str, int] = {}
        with engine.connect() as conn:
            for tbl in PROTECTED_TABLES:
                counts[tbl] = int(conn.execute(text(f'SELECT count(*) FROM "{tbl}"')).scalar() or 0)
        vapid_fp: str | None = None
        vapid_ok = False
        sf = create_session_factory(engine)
        with sf() as session:
            pub, priv = get_vapid_keys(session, cfg)
            if pub and priv:
                vapid_fp = verify_vapid_keypair(pub, priv)
                vapid_ok = True
        all_ok = ok and fk_errs == 0 and (vapid_ok or counts["app_secrets"] == 0)
        print(
            json.dumps(
                {
                    "ok": all_ok,
                    "revision": head,
                    "integrity_ok": ok,
                    "foreign_key_errors": fk_errs,
                    "vapid_ok": vapid_ok,
                    "vapid_fingerprint": vapid_fp,
                    "counts": counts,
                }
            )
        )
        return 0 if all_ok else 1
    finally:
        engine.dispose()


def _cmd_backup(dest: str) -> int:
    cfg = get_settings()
    if cfg.database_path == ":memory:":
        print("Cannot back up in-memory database", file=sys.stderr)
        return 2
    size = backup_sqlite_database(cfg.db_file, Path(dest))
    print(json.dumps({"ok": True, "destination": str(dest), "bytes": size}))
    return 0


def _cmd_rebuild(trader_id: str | None, projection: str | None) -> int:
    """Mark projection heads dirty so Worker rebuilds them versioned with zero live alerts."""
    from .db import immediate_transaction
    from .storage.projections import mark_all_dirty

    cfg = get_settings()
    configure_logging(cfg.log_level)
    engine = create_db_engine(cfg)
    try:
        sf = create_session_factory(engine)
        names = [projection] if projection else ["daily_equity", "transfer_context", "excursions"]
        with sf() as session, immediate_transaction(session):
            touched = mark_all_dirty(session, trader_id=trader_id, names=names)
        print(json.dumps({"ok": True, "marked_dirty": touched, "names": names, "trader_id": trader_id}))
        return 0
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Copytrade maintenance CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="Adopt/upgrade SQLite schema via Alembic and run bootstrap")
    sub.add_parser("verify", help="Verify Alembic head, SQLite integrity, FK checks, and VAPID pairing")
    p_bak = sub.add_parser("backup", help="Create a consistent SQLite WAL backup")
    p_bak.add_argument("destination", help="Output SQLite file path")
    p_reb = sub.add_parser("rebuild", help="Mark derived projections dirty for versioned rebuild")
    p_reb.add_argument("--trader", default=None, help="Optional trader_id (defaults to all)")
    p_reb.add_argument("--projection", default=None, help="Optional projection name")
    args = parser.parse_args(argv)

    if args.cmd == "migrate":
        return _cmd_migrate()
    if args.cmd == "verify":
        return _cmd_verify()
    if args.cmd == "backup":
        return _cmd_backup(args.destination)
    if args.cmd == "rebuild":
        return _cmd_rebuild(args.trader, args.projection)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
