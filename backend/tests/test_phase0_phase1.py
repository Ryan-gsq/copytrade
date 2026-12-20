from __future__ import annotations

import ast
import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app import models  # noqa: F401
from app.adapters.market_ws import MarkPriceCache
from app.config import Settings
from app.db import create_db_engine, create_session_factory, immediate_transaction, init_schema, now_ms
from app.domain.engine import update_mfe_mae
from app.domain.identity import PortfolioKey
from app.domain.types import PositionSnapshotItem, TransferFact
from app.main import create_app
from app.models import (
    ActivePosition,
    AppSecret,
    FeedEvent,
    NotificationTarget,
    OutboxTask,
    ProjectionHead,
    ProjectionRun,
    SyncState,
    Trader,
    TransferContextProjection,
    TransferRecord,
)
from app.ports.channel import DeliveryResult
from app.ports.exchange import ExchangeCapabilities, SourceUnavailableError
from app.queries.analytics import get_trader_analytics
from app.queries.traders import get_transfers_with_context, list_trader_summaries
from app.security import InvalidEncryptionKey, encrypt_secret, hash_password
from app.services.bootstrap import ensure_bootstrap
from app.services.collector import CollectorService
from app.services.credentials import (
    ADMIN_PASSWORD_HASH_KEY,
    DEFAULT_ADMIN_PASSWORD,
    VAPID_PRIVATE_SECRET,
    VAPID_PUBLIC_SECRET,
    load_stored_password_hash,
)
from app.services.ingest import flush_due_merge_windows, ingest_position_snapshot, ingest_transfers
from app.services.outbox import OutboxDispatcher
from app.storage.base import Base
from app.storage.migrations import (
    SchemaAdoptionError,
    adopt_and_upgrade,
    make_alembic_config,
    run_sqlite_integrity_check,
)
from app.storage.progress import (
    advance_sync_state,
    get_backfill_cursor,
    get_sync_state,
    increment_empty_streak,
    is_stream_complete,
    set_backfill_cursor,
)
from app.storage.projections import (
    active_transfer_contexts,
    mark_projection_dirty,
    publish_projection_run,
    start_projection_run,
)

APP_ROOT = Path(__file__).resolve().parents[1] / "app"


def _add_trader(session: Session, tid: str = "binance:1000000000000000001", *, pos_show: bool = True) -> Trader:
    ts = now_ms()
    pid = tid.split(":", 1)[1]
    t = Trader(
        id=tid,
        exchange="binance",
        portfolio_id=pid,
        nickname=f"Trader-{pid[-4:]}",
        position_show=pos_show,
        margin_balance="10000",
        sync_started_at_ms=ts - 10_000,
        initial_sync_done=True,
        created_at_ms=ts - 20_000,
    )
    session.add(t)
    session.flush()
    return t


def test_wrong_secret_key_does_not_overwrite_vapid_or_fallback_password(tmp_path: Path) -> None:
    db_file = tmp_path / "sec.sqlite3"
    cfg1 = Settings(database_path=str(db_file), secret_key="key-alpha-1", admin_password="env-password-1")
    eng = create_db_engine(cfg1)
    init_schema(eng, cfg1)
    sf = create_session_factory(eng)
    try:
        with sf() as session:
            ensure_bootstrap(session, cfg1)
            with immediate_transaction(session):
                session.merge(
                    AppSecret(
                        key=ADMIN_PASSWORD_HASH_KEY,
                        encrypted_value=encrypt_secret(hash_password("stored-password-9"), cfg1.resolved_secret_key()),
                        updated_at_ms=now_ms(),
                    )
                )
            pub_before = session.get(AppSecret, VAPID_PUBLIC_SECRET)
            priv_before = session.get(AppSecret, VAPID_PRIVATE_SECRET)
            assert pub_before is not None and priv_before is not None
            pub_ct = pub_before.encrypted_value
            priv_ct = priv_before.encrypted_value

        cfg_wrong = Settings(database_path=str(db_file), secret_key="key-beta-WRONG", admin_password="env-password-1")
        with sf() as session:
            with pytest.raises(InvalidEncryptionKey):
                load_stored_password_hash(session, cfg_wrong)
            with pytest.raises(InvalidEncryptionKey):
                ensure_bootstrap(session, cfg_wrong)
            # Ciphertext rows must remain untouched (never overwritten)
            assert session.get(AppSecret, VAPID_PUBLIC_SECRET).encrypted_value == pub_ct  # type: ignore[union-attr]
            assert session.get(AppSecret, VAPID_PRIVATE_SECRET).encrypted_value == priv_ct  # type: ignore[union-attr]
    finally:
        eng.dispose()


def test_add_then_reduce_inside_merge_window_no_unique_error(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session, immediate_transaction(session):
        t = _add_trader(session)
        tid = t.id

    base_ts = now_ms()
    with session_factory() as session:
        # Initial baseline: 1 BTC LONG
        ingest_position_snapshot(
            session,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("50000"))],
            one_way_symbols=set(),
            at_ms=base_ts,
            historical=True,
        )
        # ADD to 2 BTC inside window
        ingest_position_snapshot(
            session,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("2"), Decimal("50000"), Decimal("50100"))],
            one_way_symbols=set(),
            at_ms=base_ts + 2_000,
            historical=False,
            merge_window_seconds=15,
        )
        # REDUCE to 1.5 BTC inside the SAME 15s window (must reuse row in place, no IntegrityError)
        ingest_position_snapshot(
            session,
            trader_id=tid,
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1.5"), Decimal("50000"), Decimal("50200"))],
            one_way_symbols=set(),
            at_ms=base_ts + 5_000,
            historical=False,
            merge_window_seconds=15,
        )
        flush_due_merge_windows(session, current_ms=base_ts + 30_000)

        events = list(session.scalars(select(FeedEvent).where(FeedEvent.trader_id == tid).order_by(FeedEvent.seq.asc())).all())
        actions = [e.action for e in events]
        assert actions == ["ADD", "REDUCE"]


class _RecordingChannel:
    channel = "telegram"

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, **kwargs: Any) -> DeliveryResult:
        self.sent.append(str(kwargs["event_id"]))
        return DeliveryResult(receipt=f"ok:{kwargs['event_id']}")


def test_cancelled_outbox_does_not_block_pending(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    ts = now_ms()
    with session_factory() as session, immediate_transaction(session):
        t = _add_trader(session)
        tgt_off = NotificationTarget(
            id="tgt:off",
            channel="telegram",
            label="Disabled",
            destination="111",
            enabled=False,
            default_position=True,
            default_funds=True,
            default_risk=True,
            created_at_ms=ts,
        )
        tgt_on = NotificationTarget(
            id="tgt:on",
            channel="telegram",
            label="Enabled",
            destination="222",
            enabled=True,
            default_position=True,
            default_funds=True,
            default_risk=True,
            created_at_ms=ts,
        )
        session.add_all([tgt_off, tgt_on])
        ev1 = FeedEvent(
            id="evt:1",
            trader_id=t.id,
            trader_name=t.nickname,
            primary_topic="position",
            matched_topics_json='["position"]',
            action="OPEN",
            title="t1",
            summary="s1",
            occurred_at_ms=ts,
            created_at_ms=ts,
        )
        ev2 = FeedEvent(
            id="evt:2",
            trader_id=t.id,
            trader_name=t.nickname,
            primary_topic="position",
            matched_topics_json='["position"]',
            action="OPEN",
            title="t2",
            summary="s2",
            occurred_at_ms=ts + 1,
            created_at_ms=ts + 1,
        )
        session.add_all([ev1, ev2])
        session.flush()
        # Earlier task targets disabled recipient -> CANCELLED; must not block evt:2
        session.add_all(
            [
                OutboxTask(
                    event_id="evt:1",
                    target_id="tgt:off",
                    channel="telegram",
                    target_label="Disabled",
                    status="pending",
                    next_attempt_at_ms=ts - 1000,
                    created_at_ms=ts - 1000,
                ),
                OutboxTask(
                    event_id="evt:2",
                    target_id="tgt:on",
                    channel="telegram",
                    target_label="Enabled",
                    status="pending",
                    next_attempt_at_ms=ts,
                    created_at_ms=ts,
                ),
            ]
        )

    rec = _RecordingChannel()
    dispatcher = OutboxDispatcher(session_factory, tmp_settings, {"telegram": rec})
    handled = asyncio.run(dispatcher.dispatch_one())
    assert handled is True
    assert rec.sent == ["evt:2"]
    with session_factory() as session:
        t1 = session.scalar(select(OutboxTask).where(OutboxTask.event_id == "evt:1"))
        t2 = session.scalar(select(OutboxTask).where(OutboxTask.event_id == "evt:2"))
        assert t1 is not None and t1.status == "cancelled"
        assert t2 is not None and t2.status == "sent"


def test_login_rate_limiter_and_reset(client: TestClient) -> None:
    for _ in range(5):
        r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        assert r.status_code == 401
    r6 = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert r6.status_code == 429
    assert "Retry-After" in r6.headers

    # Expire lockout manually and verify success resets counter
    client.app.state._login_lockouts.clear()  # type: ignore[attr-defined]
    ok = client.post("/api/auth/login", json={"username": "admin", "password": "test-strong-password-123"})
    assert ok.status_code == 200
    assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401


def test_public_deployment_refuses_default_password(tmp_path: Path) -> None:
    cfg = Settings(
        database_path=str(tmp_path / "pub.sqlite3"),
        secret_key="pub-test-key",
        site_address="copytrade.example.com",
        admin_password=DEFAULT_ADMIN_PASSWORD,
        enable_market_ws=False,
    )
    app = create_app(cfg)
    with pytest.raises(RuntimeError, match="默认管理员密码"), TestClient(app):
        pass


def test_estimated_position_transfer_does_not_fire_confirmed_risk(session_factory: sessionmaker[Session]) -> None:
    ts = now_ms()
    with session_factory() as session, immediate_transaction(session):
        t = _add_trader(session, pos_show=False)
        session.add(
            ActivePosition(
                trader_id=t.id,
                symbol="BTCUSDT",
                position_side="LONG",
                lifecycle_id="lc:est:1",
                quantity="1",
                entry_price="60000",
                mark_price="55000",
                leverage="10",
                unrealized_pnl="-5000",
                unrealized_pnl_pct="-83",
                notional_value="55000",
                is_estimated=True,
                opened_at_ms=ts - 60_000,
                updated_at_ms=ts,
                mfe_pct="0",
                mfe_pnl="0",
                mfe_at_ms=ts,
                mae_pct="-83",
                mae_pnl="-5000",
                mae_at_ms=ts,
            )
        )
        tid = t.id

    with session_factory() as session:
        ingest_transfers(
            session,
            trader_id=tid,
            facts=[TransferFact("tr:est:1", ts + 1000, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("5000"))],
            historical=False,
        )
        ev = session.scalar(select(FeedEvent).where(FeedEvent.trader_id == tid))
        assert ev is not None
        assert ev.primary_topic == "funds"
        assert ev.has_risk is False
        assert "risk" not in json.loads(ev.matched_topics_json)


def test_alembic_adoption_and_metadata_sync(tmp_path: Path) -> None:
    # 1. Empty DB upgrades to head and matches Base.metadata with 0 diffs
    empty_eng = create_db_engine(Settings(database_path=str(tmp_path / "empty.sqlite3"), secret_key="k"))
    try:
        r = adopt_and_upgrade(empty_eng)
        assert r.current_revision == "0006_open_position_loss_rule"
        assert r.table_count == 27
        ok, fk = run_sqlite_integrity_check(empty_eng)
        assert ok and fk == 0
        with empty_eng.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
            assert diffs == [], f"Unexpected Alembic diffs: {diffs}"
        # Idempotent double upgrade
        r2 = adopt_and_upgrade(empty_eng)
        assert r2.stamped_revision is None and r2.current_revision == "0006_open_position_loss_rule"
    finally:
        empty_eng.dispose()

    # 2. Unversioned B21 & B22 DBs adopt accurately
    for baseline in ("0001_initial", "0002_order_records"):
        b_eng = create_db_engine(Settings(database_path=str(tmp_path / f"{baseline}.sqlite3"), secret_key="k"))
        try:
            with b_eng.connect() as conn:
                cfg = make_alembic_config()
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, baseline)
                conn.execute(text("DROP TABLE alembic_version"))
                conn.commit()
            rep = adopt_and_upgrade(b_eng)
            assert rep.stamped_revision == baseline
            assert rep.current_revision == "0006_open_position_loss_rule"
        finally:
            b_eng.dispose()

    # 3. Mutated unversioned DB is refused
    m_eng = create_db_engine(Settings(database_path=str(tmp_path / "mutated.sqlite3"), secret_key="k"))
    try:
        with m_eng.connect() as conn:
            conn.execute(text("CREATE TABLE rogue_table (id INTEGER PRIMARY KEY)"))
            conn.commit()
        with pytest.raises(SchemaAdoptionError):
            adopt_and_upgrade(m_eng)
    finally:
        m_eng.dispose()


class _StubExchange:
    name = "binance"
    capabilities = ExchangeCapabilities()

    def parse_portfolio(self, raw: str) -> PortfolioKey | None:
        return PortfolioKey("binance", raw) if raw.isdigit() else None

    async def aclose(self) -> None:
        pass

    async def probe_latency(self, proxy_url: str | None = None) -> int:
        return 1

    async def query_list(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int, int]:
        return [], 0, 1

    async def get_detail(self, portfolio_id: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
        return {}, 1

    async def get_maintenance_schedules(self, **kwargs: Any) -> tuple[dict[str, Any], int]:
        return {}, 1

    async def get_performance(self, portfolio_id: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
        return {}, 1

    async def get_positions(self, portfolio_id: str, **kwargs: Any) -> tuple[list[PositionSnapshotItem], set[str], int]:
        return [], set(), 1

    async def get_order_history(self, portfolio_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], str | None, int, int]:
        return [], None, 0, 1

    async def get_position_history(self, portfolio_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], int, int]:
        return [], 0, 1

    async def get_transfers(self, portfolio_id: str, **kwargs: Any) -> tuple[list[TransferFact], int, int]:
        return [], 0, 1

    async def get_copy_traders_page(self, portfolio_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], int, int]:
        return [], 0, 1

    async def get_chart_data(self, portfolio_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        return [], 1

    async def get_klines(self, symbol: str, **kwargs: Any) -> list[list[Any]] | None:
        # Return deterministic close=52000 for 1m bar
        start_ms = int(kwargs["start_ms"])
        return [[start_ms, "51000", "52500", "50500", "52000", "10"]]

    async def get_all_mark_prices(self, **kwargs: Any) -> dict[str, Decimal]:
        return {}

    async def get_mark_prices(self, symbols: list[str], **kwargs: Any) -> dict[str, Decimal]:
        return {}


@pytest.mark.asyncio
async def test_period_performance_cache_keeps_last_good_window(
    session_factory: sessionmaker[Session], tmp_settings: Settings,
) -> None:
    class Exchange(_StubExchange):
        async def get_performance(self, portfolio_id: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
            period = kwargs["time_range"]
            if period == "90D":
                raise SourceUnavailableError("temporary")
            days = int(period[:-1])
            return {"timeRange": period, "pnl": days * 5, "roi": days, "mdd": 2}, 1

    with session_factory() as s, immediate_transaction(s):
        trader = _add_trader(s)
        trader.performance_json = json.dumps({"90D": {"pnl": 450, "roi": 90}})
    collector = CollectorService(session_factory, tmp_settings, Exchange(), MarkPriceCache())
    assert await collector._sync_detail_and_chart(trader.id, trader.portfolio_id) == (True, True)
    with session_factory() as s:
        saved = s.get(Trader, trader.id)
        assert saved
        for days in (7, 30, 90, 180):
            report = get_trader_analytics(s, saved, range_str=f"{days}D")
            assert report.kpis["cumulative_pnl"] == str(days * 5)
            assert report.kpis["displayed_roi"] == str(days)
            assert report.kpis["implied_denominator"] == "500"


@pytest.mark.asyncio
async def test_hidden_trader_live_replay_and_notifications(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    orders: list[dict[str, Any]] = []
    start = now_ms() - 8000

    class Exchange(_StubExchange):
        async def get_order_history(self, portfolio_id: str, **kwargs: Any) -> tuple[list[dict[str, Any]], str | None, int, int]:
            return list(reversed(orders)), None, len(orders), 1

        async def get_mark_prices(self, symbols: list[str], **kwargs: Any) -> dict[str, Decimal]:
            return {"BTCUSDT": Decimal("55000")}

    with session_factory() as session, immediate_transaction(session):
        trader = _add_trader(session, pos_show=False)
        tid, pid = trader.id, trader.portfolio_id
        for channel in ("telegram", "webpush"):
            session.add(NotificationTarget(
                id=channel, channel=channel, label=channel, destination="test",
                default_position=True, default_funds=True, default_risk=True, created_at_ms=start,
            ))

    async def poll(*fills: tuple[str, str], historical: bool = False) -> None:
        for side, qty in fills:
            orders.append({
                "symbol": "BTCUSDT", "side": side, "positionSide": "BOTH",
                "executedQty": qty, "avgPrice": "60000", "orderUpdateTime": start + len(orders) * 500,
            })
        collector = CollectorService(session_factory, tmp_settings, Exchange(), MarkPriceCache())
        await collector._sync_orders(tid, pid)
        assert await collector._sync_positions(tid, pid, pos_show=False, historical=historical)

    await poll(("BUY", "0.1"), historical=True)
    await poll(("SELL", "0.1"), ("BUY", "1"))
    with session_factory() as session:
        events = list(session.scalars(select(FeedEvent).order_by(FeedEvent.seq)))
        assert [e.action for e in events] == ["CLOSE", "OPEN", "RISK_BREACH", "RISK_BREACH"]
        assert all("推算" in e.title and json.loads(e.payload_json)["is_estimated"] for e in events)
        ingest_transfers(session, trader_id=tid, facts=[
            TransferFact("deposit", start + 1100, "DEPOSIT", "LEAD_DEPOSIT", "USDT", Decimal("2000")),
            TransferFact("withdraw", start + 1200, "WITHDRAW", "LEAD_WITHDRAW", "USDT", Decimal("100")),
        ])
    await poll(("BUY", "1"), ("BUY", "1"), ("SELL", "1"), ("SELL", "3"))
    await poll(("BUY", "1"))
    await poll()
    with session_factory() as session:
        events = list(session.scalars(select(FeedEvent).order_by(FeedEvent.seq)))
        assert [e.action for e in events] == [
            "CLOSE", "OPEN", "RISK_BREACH", "RISK_BREACH", "DEPOSIT", "WITHDRAW", "ADD", "REDUCE", "REVERSE", "CLOSE",
        ]
        assert events[4].has_risk and "推算" in str(events[4].risk_reason)
        assert not events[5].has_risk
        assert events[6].merge_count == 2
        assert all("推算" in e.title for e in events if e.primary_topic == "position")
        assert session.scalar(select(func.count(OutboxTask.id))) == 2 * len(events)


def test_hidden_replay_guards_and_hedge_mode(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session, immediate_transaction(session):
        tid = _add_trader(session, pos_show=False).id
    ts = now_ms() - 5000
    fills: list[dict[str, Any]] = []

    def snapshot(*sides: str, historical: bool = False, priced: bool = False) -> None:
        with session_factory() as session:
            ingest_position_snapshot(
                session, trader_id=tid, one_way_symbols=set(), at_ms=ts + len(fills) * 100,
                items=[
                    PositionSnapshotItem("BTCUSDT", side, Decimal("1"), Decimal("60000"), Decimal("55000"),
                                         is_estimated=True, opened_at_ms=ts)
                    for side in sides
                ],
                historical=historical, replay_orders=fills, evaluate_risk=priced,
            )

    snapshot(historical=True)
    for i, (side, mode) in enumerate([("BUY", "LONG"), ("SELL", "SHORT"), ("SELL", "LONG")], 1):
        fills.append({
            "id": i, "symbol": "BTCUSDT", "side": side, "position_side": mode, "executed_qty": "1",
            "avg_price": "60000", "realized_pnl": "0", "order_update_time_ms": ts + 100 * i,
        })
    snapshot("SHORT")
    # Missing quotes suppress price-dependent rules. Missing positions alone cannot prove a close.
    snapshot(priced=True)
    with session_factory() as session:
        events = session.scalars(select(FeedEvent).order_by(FeedEvent.seq)).all()
        assert [(e.action, e.position_side) for e in events] == [
            ("OPEN", "LONG"), ("OPEN", "SHORT"), ("CLOSE", "LONG")
        ]
        assert session.scalar(select(ActivePosition.position_side)) == "SHORT"
        # A public snapshot after the mode switch establishes a new baseline.
        ingest_position_snapshot(session, trader_id=tid, items=[], one_way_symbols=set(), at_ms=ts + 1000)
        assert session.scalar(select(func.count(FeedEvent.seq))) == 3


def test_sync_state_projection_cas_zero_feed_events_and_cascade_delete(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    ts = now_ms()
    with session_factory() as session, immediate_transaction(session):
        t = _add_trader(session)
        tid = t.id
        increment_empty_streak(session, tid, "positions", "live")
        set_backfill_cursor(session, tid, "orders", "backfill", "cursor-page-2", coverage="partial")
        tr = TransferRecord(
            trader_id=tid,
            source_id="tr:proj:1",
            occurred_at_ms=ts - 60_000,
            direction="DEPOSIT",
            trans_type="LEAD_DEPOSIT",
            coin="USDT",
            amount="1000",
        )
        session.add(tr)

    # Fresh session verifies SyncState persistence
    with session_factory() as session:
        st_pos = get_sync_state(session, tid, "positions", "live")
        assert st_pos is not None and st_pos.empty_streak == 1
        assert get_backfill_cursor(session, tid, "orders", "backfill") == "cursor-page-2"
        assert is_stream_complete(session, tid, "orders", "backfill") is False
        with immediate_transaction(session):
            advance_sync_state(session, tid, "orders", "backfill", cursor=None, coverage="complete")
        assert is_stream_complete(session, tid, "orders", "backfill") is True

    # Run versioned transfer_context rebuild -> 0 FeedEvents emitted
    collector = CollectorService(session_factory, tmp_settings, _StubExchange(), MarkPriceCache())
    updated = asyncio.run(collector.backfill_transfer_context(tid, limit=10))
    assert updated == 1

    with session_factory() as session:
        assert session.scalar(select(func.count(FeedEvent.seq))) == 0
        ctx_map = active_transfer_contexts(session, tid)
        assert len(ctx_map) == 1
        page = get_transfers_with_context(session, tid)
        assert page.total == 1 and len(page.items) == 1

        # Verify CAS conflict supersedes stale run without clobbering active_run_id
        head = session.get(ProjectionHead, (tid, "transfer_context"))
        assert head is not None and head.active_run_id is not None
        prev_active = head.active_run_id
        with immediate_transaction(session):
            stale_run = start_projection_run(
                session, tid, "transfer_context", algorithm_version=2, input_revision=head.input_revision
            )
            assert stale_run is not None
            mark_projection_dirty(session, tid, "transfer_context")
            promoted = publish_projection_run(
                session, stale_run.id, expected_input_revision=0, result_count=0
            )
            assert promoted is False
            assert stale_run.status == "superseded"
        head_after = session.get(ProjectionHead, (tid, "transfer_context"))
        assert head_after is not None and head_after.active_run_id == prev_active

        # Cascade delete trader -> removes all sync_state, projection_runs, projection_heads, transfer_context
        with immediate_transaction(session):
            trader = session.get(Trader, tid)
            assert trader is not None
            session.delete(trader)

        assert session.scalar(select(func.count()).select_from(SyncState)) == 0
        assert session.scalar(select(func.count()).select_from(ProjectionRun)) == 0
        assert session.scalar(select(func.count()).select_from(ProjectionHead)) == 0
        assert session.scalar(select(func.count()).select_from(TransferContextProjection)) == 0
        assert session.scalar(select(func.count()).select_from(TransferRecord)) == 0


def test_watchlist_query_count_constant_for_30_traders(session_factory: sessionmaker[Session]) -> None:
    ts = now_ms()
    with session_factory() as session, immediate_transaction(session):
        for i in range(30):
            tid = f"binance:{1000000000000000100 + i}"
            t = _add_trader(session, tid)
            session.add(
                ActivePosition(
                    trader_id=tid,
                    symbol="BTCUSDT",
                    position_side="LONG",
                    lifecycle_id=f"lc:{i}",
                    quantity="1",
                    entry_price="50000",
                    mark_price="51000",
                    leverage="5",
                    unrealized_pnl="1000",
                    unrealized_pnl_pct="10",
                    notional_value="51000",
                    opened_at_ms=ts - 1000,
                    updated_at_ms=ts,
                    mfe_pct="10",
                    mfe_pnl="1000",
                    mfe_at_ms=ts,
                    mae_pct="0",
                    mae_pnl="0",
                    mae_at_ms=ts,
                )
            )
            session.add(
                TransferRecord(
                    trader_id=tid,
                    source_id=f"tr:{i}",
                    occurred_at_ms=ts - 500,
                    direction="DEPOSIT",
                    trans_type="LEAD_DEPOSIT",
                    coin="USDT",
                    amount="500",
                )
            )
            session.add(
                FeedEvent(
                    id=f"evt:w:{i}",
                    trader_id=tid,
                    trader_name=t.nickname,
                    primary_topic="position",
                    matched_topics_json='["position"]',
                    action="OPEN",
                    title=f"ev-{i}",
                    summary="s",
                    occurred_at_ms=ts - i,
                    created_at_ms=ts - i,
                )
            )

    with session_factory() as session:
        engine = session.get_bind()
        selects: list[str] = []

        def _before_cursor_execute(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        event.listen(engine, "before_cursor_execute", _before_cursor_execute)
        try:
            summaries = list_trader_summaries(session)
        finally:
            event.remove(engine, "before_cursor_execute", _before_cursor_execute)

        assert len(summaries) == 30
        assert len(selects) <= 8, f"Expected <= 8 SELECTs for 30 traders, got {len(selects)}"


def test_mfe_mae_independent_monotonic_on_partial_close() -> None:
    # Held 10 BTC at +10% (+$5,000), closed 9 BTC, remaining 1 BTC rises to +15% (+$750)
    mfe_p, mfe_v, _, _, _, _ = update_mfe_mae(
        prev_mfe_pct=Decimal("10"),
        prev_mfe_pnl=Decimal("5000"),
        prev_mfe_at_ms=1,
        prev_mae_pct=Decimal("0"),
        prev_mae_pnl=Decimal("0"),
        prev_mae_at_ms=1,
        cur_pnl=Decimal("750"),
        cur_pnl_pct=Decimal("15"),
        at_ms=2,
    )
    assert mfe_p == Decimal("15")
    assert mfe_v == Decimal("5000")


def test_webpush_pem_vapid_signing() -> None:
    import base64
    import os

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from pywebpush import webpush

    from app.adapters.webpush import WebPushAdapter, load_vapid_key
    from app.ports.channel import PermanentDeliveryError
    from app.security import generate_vapid_keypair

    pub, priv_pem = generate_vapid_keypair()
    rk = ec.generate_private_key(ec.SECP256R1())
    rpub = (
        base64.urlsafe_b64encode(
            rk.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    rauth = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")

    for raw_key in (priv_pem, priv_pem.replace("\n", "\\n")):
        vapid_obj = load_vapid_key(raw_key)
        rendered = webpush(
            subscription_info={"endpoint": "https://web.push.apple.com/test", "keys": {"p256dh": rpub, "auth": rauth}},
            data='{"title":"ping"}',
            vapid_private_key=vapid_obj,
            vapid_claims={"sub": "mailto:admin@example.com"},
            ttl=60,
            curl=True,
        )
        assert isinstance(rendered, str)
        assert "vapid t=" in rendered
        assert pub in rendered

    bad = WebPushAdapter(vapid_private_key="-----BEGIN PRIVATE KEY-----\nbad\n-----END PRIVATE KEY-----", vapid_subject="mailto:a@b.com")
    with pytest.raises(PermanentDeliveryError, match="VAPID 私钥格式无效"):
        asyncio.run(
            bad.send(
                destination="https://web.push.apple.com/test",
                config={"p256dh": rpub, "auth": rauth},
                event_id="e1",
                trader_id="t1",
                trader_name="n1",
                title="t",
                summary="s",
                primary_topic="risk",
                has_risk=False,
                risk_reason=None,
                payload={},
                base_url="",
            )
        )


def test_architecture_import_boundaries() -> None:
    forbidden_domain = {"sqlalchemy", "fastapi", "httpx", "websockets", "starlette", "alembic"}
    forbidden_domain_rel = {"adapters", "services", "api", "queries", "storage", "models", "db", "config"}

    for py in sorted(APP_ROOT.rglob("*.py")):
        rel = py.relative_to(APP_ROOT).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if rel.startswith("domain/"):
                        assert top not in forbidden_domain, f"{rel} imports forbidden {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                if rel.startswith("domain/"):
                    if node.level == 0:
                        assert top not in forbidden_domain, f"{rel} imports forbidden {mod}"
                        if mod.startswith("app."):
                            sub = mod.split(".", 2)[1]
                            assert sub not in forbidden_domain_rel, f"{rel} imports forbidden {mod}"
                    elif node.level >= 2 and top:
                        assert top not in forbidden_domain_rel, f"{rel} relative-imports forbidden {mod}"
                # BinanceAdapter may only be imported in adapters/ and wiring.py
                if any(a.name == "BinanceAdapter" for a in node.names):
                    assert rel.startswith("adapters/") or rel == "wiring.py", f"{rel} imports BinanceAdapter directly"
                # sqlite_insert may only be imported in storage/dialect.py
                if "dialects.sqlite" in mod:
                    assert rel == "storage/dialect.py", f"{rel} imports sqlalchemy.dialects.sqlite directly"
