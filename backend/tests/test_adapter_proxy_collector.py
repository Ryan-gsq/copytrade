from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app.adapters.binance import BinanceAdapter
from app.adapters.market_ws import MarkPriceCache
from app.config import Settings
from app.db import create_db_engine, create_session_factory, immediate_transaction, now_ms
from app.domain.identity import PortfolioKey
from app.domain.types import PositionSnapshotItem, TransferFact
from app.main import create_app
from app.models import ActivePosition, ClosedPosition, FeedEvent, OrderRecord, ProxyNode, RiskState, Trader
from app.ports.exchange import RateLimitError, RegionBlockedError
from app.services.bootstrap import ensure_bootstrap
from app.services.collector import CollectorService
from app.services.ingest import ingest_position_snapshot
from app.services.proxy import candidate_proxies_global, record_proxy_failure
from app.storage.migrations import adopt_and_upgrade, make_alembic_config
from app.storage.progress import advance_sync_state


def _mock_adapter(handler: Any) -> BinanceAdapter:
    adapter = BinanceAdapter()
    adapter._clients["__DIRECT__"] = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return adapter


@pytest.mark.asyncio
async def test_binance_adapter_parsing_and_error_classification() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/common/brackets"):
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": {
                        "brackets": [
                            {
                                "symbol": "BTCUSDT",
                                "riskBrackets": [
                                    {"bracketNotionalFloor": 0, "bracketNotionalCap": 50000, "bracketMaintenanceMarginRate": 0.004, "cumFastMaintenanceAmount": 0},
                                    {"bracketNotionalFloor": 50000, "bracketNotionalCap": 250000, "bracketMaintenanceMarginRate": 0.005, "cumFastMaintenanceAmount": 50},
                                ],
                            },
                            {
                                "symbol": "BADUSDT",
                                "riskBrackets": [
                                    {"bracketNotionalFloor": 100, "bracketNotionalCap": 500, "bracketMaintenanceMarginRate": 0.01, "cumFastMaintenanceAmount": 0},
                                ],
                            },
                        ]
                    },
                },
            )
        if path.endswith("/lead-data/positions"):
            pid = req.url.params.get("portfolioId")
            if pid == "451":
                return httpx.Response(451)
            if pid == "429":
                return httpx.Response(429)
            if pid == "ratelimit":
                return httpx.Response(200, json={"code": "11012005", "message": "too frequent"})
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": [
                        {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmount": "-2", "entryPrice": "50000", "markPrice": "49000", "leverage": "10", "isolated": False, "unrealizedProfit": "2000"},
                        {"symbol": "ETHUSDT", "positionSide": "LONG", "positionAmt": "0", "entryPrice": "3000", "markPrice": "3000"},
                    ],
                },
            )
        if path.endswith("/transfer-history"):
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": {
                        "total": 2,
                        "list": [
                            {"time": 1000, "transType": "LEAD_DEPOSIT", "coin": "USDT", "amount": "500"},
                            {"time": 2000, "transType": "LEAD_WITHDRAW", "coin": "USDT", "amount": "-200"},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    adapter = _mock_adapter(handler)
    try:
        schedules, _ = await adapter.get_maintenance_schedules()
        assert "BTCUSDT" in schedules and len(schedules["BTCUSDT"]) == 2
        assert "BADUSDT" not in schedules

        items, one_way, _ = await adapter.get_positions("ok")
        assert len(items) == 1
        assert items[0].symbol == "BTCUSDT" and items[0].quantity == Decimal("-2")
        assert one_way == {"BTCUSDT"}

        with pytest.raises(RegionBlockedError):
            await adapter.get_positions("451")
        with pytest.raises(RateLimitError) as rl:
            await adapter.get_positions("ratelimit")
        assert rl.value.per_portfolio is True
        with pytest.raises(RateLimitError):
            await adapter.get_positions("429")

        facts, total, _ = await adapter.get_transfers("ok")
        assert total == 2
        assert [(f.direction, f.amount) for f in facts] == [("DEPOSIT", Decimal("500")), ("WITHDRAW", Decimal("200"))]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_proxy_failover_circuit_breaker_and_global_order(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    ts = now_ms()
    with session_factory() as s, immediate_transaction(s):
        s.add_all(
            [
                ProxyNode(id="p1", name="P1", protocol="HTTP", host="10.0.0.1", port=8080, enabled=True, status="online", created_at_ms=ts),
                ProxyNode(id="p2", name="P2", protocol="HTTP", host="10.0.0.2", port=8080, enabled=True, status="online", created_at_ms=ts + 1),
                Trader(
                    id="binance:9001",
                    portfolio_id="9001",
                    nickname="T",
                    primary_proxy_id="p1",
                    fallback_proxy_ids_json=json.dumps(["p2"]),
                    sync_started_at_ms=ts,
                    created_at_ms=ts,
                ),
            ]
        )

    # Global ordering prefers custom enabled proxies ahead of DIRECT
    with session_factory() as s:
        cands = candidate_proxies_global(s, tmp_settings.resolved_secret_key())
        assert [c.id for c in cands] == ["p1", "p2", "DIRECT"]

    calls: list[str | None] = []

    class _FailoverStub:
        name = "binance"

        def parse_portfolio(self, raw: str) -> PortfolioKey | None:
            return PortfolioKey("binance", raw) if raw.isdigit() else None

        async def aclose(self) -> None:
            pass

    collector = CollectorService(session_factory, tmp_settings, _FailoverStub(), MarkPriceCache())  # type: ignore[arg-type]

    async def _fail_p1(proxy: Any) -> tuple[str, int]:
        calls.append(proxy.id)
        if proxy.id == "p1":
            raise RegionBlockedError("451")
        return "ok", 42

    # 3 consecutive failures trip p1 into circuit_open and fail over to p2
    for _ in range(3):
        res, used, _ = await collector._call_with_failover("binance:9001", _fail_p1)
        assert res == "ok" and used.id == "p2"
    with session_factory() as s:
        p1 = s.get(ProxyNode, "p1")
        assert p1 is not None and p1.status == "circuit_open"
        # Next global list places healthy p2 before cooled p1
        assert candidate_proxies_global(s, tmp_settings.resolved_secret_key())[0].id == "p2"

    # Per-portfolio rate limit must NOT fail over or trip circuit breaker on p2
    async def _per_portfolio_rl(proxy: Any) -> tuple[str, int]:
        calls.append(f"rl:{proxy.id}")
        raise RateLimitError("cooldown", code="11012005", per_portfolio=True)

    with pytest.raises(RateLimitError):
        await collector._call_with_failover("binance:9001", _per_portfolio_rl)
    assert calls[-1] == "rl:p2"
    with session_factory() as s:
        p2 = s.get(ProxyNode, "p2")
        assert p2 is not None and p2.consecutive_failures == 0
        record_proxy_failure(s, "p2", "err", count_toward_circuit=True)


@pytest.mark.asyncio
async def test_empty_position_snapshot_requires_two_polls_and_bounded_orders(
    session_factory: sessionmaker[Session], tmp_settings: Settings
) -> None:
    ts = now_ms()
    with session_factory() as s, immediate_transaction(s):
        s.add(
            Trader(
                id="binance:9002",
                portfolio_id="9002",
                nickname="Pub",
                position_show=True,
                margin_balance="10000",
                sync_started_at_ms=ts - 10_000,
                initial_sync_done=True,
                created_at_ms=ts - 10_000,
            )
        )
        s.add(
            Trader(
                id="binance:9003",
                portfolio_id="9003",
                nickname="Hid",
                position_show=False,
                margin_balance="10000",
                sync_started_at_ms=ts - 10_000,
                initial_sync_done=True,
                created_at_ms=ts - 10_000,
            )
        )
        s.flush()
        # Seed old closed symbol + active symbol orders for bounded query test
        s.add(
            ClosedPosition(
                trader_id="binance:9003",
                lifecycle_id="bn:old:0",
                symbol="OLDUSDT",
                position_side="LONG",
                opened_at_ms=1_000,
                closed_at_ms=2_000,
                source="binance",
            )
        )
        s.add_all(
            [
                OrderRecord(
                    trader_id="binance:9003",
                    source_id="o-old-1",
                    symbol="OLDUSDT",
                    side="BUY",
                    position_side="BOTH",
                    executed_qty="10",
                    avg_price="1",
                    quote_value="10",
                    realized_pnl="0",
                    order_time_ms=1_000,
                    order_update_time_ms=1_000,
                ),
                OrderRecord(
                    trader_id="binance:9003",
                    source_id="o-old-2",
                    symbol="OLDUSDT",
                    side="SELL",
                    position_side="BOTH",
                    executed_qty="10",
                    avg_price="1",
                    quote_value="10",
                    realized_pnl="0",
                    order_time_ms=2_000,
                    order_update_time_ms=2_000,
                ),
                OrderRecord(
                    trader_id="binance:9003",
                    source_id="o-btc-1",
                    symbol="BTCUSDT",
                    side="BUY",
                    position_side="BOTH",
                    executed_qty="1",
                    avg_price="50000",
                    quote_value="50000",
                    realized_pnl="0",
                    order_time_ms=ts - 500,
                    order_update_time_ms=ts - 500,
                ),
            ]
        )
        advance_sync_state(s, "binance:9003", "orders", "live", at_ms=ts)
        advance_sync_state(s, "binance:9003", "orders", "backfill", coverage="complete", at_ms=ts)

    with session_factory() as s:
        ingest_position_snapshot(
            s,
            trader_id="binance:9002",
            items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("50000"))],
            one_way_symbols=set(),
            at_ms=ts - 2000,
            historical=True,
        )

    class _EmptyPosStub:
        name = "binance"

        async def get_maintenance_schedules(self, **_kw: Any) -> tuple[dict[str, Any], int]:
            return {}, 1

        async def get_positions(self, _pid: str, **_kw: Any) -> tuple[list[PositionSnapshotItem], set[str], int]:
            return [], set(), 1

        async def get_position_history(self, _pid: str, **_kw: Any) -> tuple[list[dict[str, Any]], int, int]:
            return [], 0, 1

        async def get_mark_prices(self, symbols: list[str], **_kw: Any) -> dict[str, Decimal]:
            return {sym: Decimal("51000") for sym in symbols}

    collector = CollectorService(session_factory, tmp_settings, _EmptyPosStub(), MarkPriceCache())  # type: ignore[arg-type]

    # 1st empty poll keeps position and emits NO CLOSE event
    assert await collector._sync_positions("binance:9002", "9002", pos_show=True, historical=False)
    with session_factory() as s:
        assert len(s.scalars(select(ActivePosition).where(ActivePosition.trader_id == "binance:9002")).all()) == 1
        assert s.scalars(select(FeedEvent).where(FeedEvent.trader_id == "binance:9002")).all() == []

    # 2nd consecutive empty poll confirms close
    assert await collector._sync_positions("binance:9002", "9002", pos_show=True, historical=False)
    with session_factory() as s:
        assert s.scalars(select(ActivePosition).where(ActivePosition.trader_id == "binance:9002")).all() == []
        evs = list(s.scalars(select(FeedEvent).where(FeedEvent.trader_id == "binance:9002")).all())
        assert [e.action for e in evs] == ["CLOSE"]

    # Hidden trader bounded query skips OLDUSDT and reconstructs BTCUSDT accurately
    assert await collector._sync_positions("binance:9003", "9003", pos_show=False, historical=True)
    with session_factory() as s:
        rows = list(s.scalars(select(ActivePosition).where(ActivePosition.trader_id == "binance:9003")).all())
        assert [(r.symbol, r.quantity) for r in rows] == [("BTCUSDT", "1")]


def test_migration_0005_to_0007_clears_stale_drawdown_state_and_drops_dead_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "mig.sqlite3"
    cfg = Settings(database_path=str(db_file), secret_key="mig-test-key", auto_migrate=False)
    eng = create_db_engine(cfg)
    try:
        with eng.connect() as conn:
            acfg = make_alembic_config()
            acfg.attributes["connection"] = conn
            command.upgrade(acfg, "0005_position_risk")
            conn.commit()
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO proxy_nodes (id, name, protocol, enabled, is_builtin, status, consecutive_failures, created_at_ms) "
                    "VALUES ('DIRECT', 'DIRECT', 'DIRECT', 1, 1, 'online', 0, 1000)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO traders (id, exchange, portfolio_id, nickname, portfolio_type, position_show, close_lead_count, "
                    "profit_sharing_rate, sign_tradfi, margin_balance, estimated_balance, copy_aum, copier_pnl, "
                    "current_copy_count, max_copy_count, total_copy_count, pnl_7d, pnl_30d, roi_30d, mdd_30d, win_rate_30d, "
                    "sync_status, paused, muted, priority, poll_interval_seconds, primary_proxy_id, fallback_proxy_ids_json, "
                    "active_proxy_name, sync_started_at_ms, initial_sync_done, last_position_poll_ms, last_order_poll_ms, "
                    "last_transfer_poll_ms, last_detail_poll_ms, last_copier_poll_ms, config_version, created_at_ms) "
                    "VALUES ('binance:555', 'binance', '555', 'OldTrader', 'PUBLIC', 1, 0, '10', 0, '10000', '10000', '0', '0', "
                    "0, 0, 0, '0', '0', '0', '0', '0', 'healthy', 0, 0, 'A', 15, 'DIRECT', '[]', 'DIRECT', 1000, 1, 0, 0, 0, 0, 0, 1, 1000)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO risk_rules (id, trader_id, metric, name, description, unit, comparator, trigger_value, recover_value, enabled, version, updated_at_ms) "
                    "VALUES ('rule:drawdown_pct', NULL, 'drawdown_pct', '真实回撤超限', 'old', '%', 'gte', '20', '12', 1, 1, 1000)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO risk_states (trader_id, rule_id, scope_key, triggered, last_value, last_transition_at_ms, rule_version) "
                    "VALUES ('binance:555', 'rule:drawdown_pct', 'portfolio', 1, '93.93', 1000, 1)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO copyist_snapshots (trader_id, captured_at_ms, copy_portfolio_id, nickname, margin_balance, total_pnl, total_roi_pct, entry_time_ms) "
                    "VALUES ('binance:555', 1000, 'c1', 'u1', '100', '0', '0', 1000)"
                )
            )

        rep = adopt_and_upgrade(eng)
        assert rep.current_revision == "0007_audit_cleanup"

        sf = create_session_factory(eng)
        with sf() as s:
            ensure_bootstrap(s, cfg)
            # Stale triggered state from drawdown_pct must be gone
            assert s.scalars(select(RiskState).where(RiskState.trader_id == "binance:555")).all() == []
            # Fresh 25% floating loss triggers cleanly instead of being suppressed
            ingest_position_snapshot(
                s,
                trader_id="binance:555",
                items=[PositionSnapshotItem("BTCUSDT", "LONG", Decimal("1"), Decimal("50000"), Decimal("47500"))],
                one_way_symbols=set(),
                at_ms=5_000,
                historical=False,
            )
            breaches = list(s.scalars(select(FeedEvent).where(FeedEvent.action == "RISK_BREACH")).all())
            assert any(json.loads(b.payload_json).get("metric") == "open_position_loss_pct" for b in breaches)
    finally:
        eng.dispose()


def test_discover_failover_and_parallel_preview(tmp_path: Path) -> None:
    cfg = Settings(
        admin_username="admin",
        admin_password="test-strong-password-123",
        secret_key="discover-test-key",
        database_path=str(tmp_path / "disc.sqlite3"),
        enable_market_ws=False,
    )
    app = create_app(cfg)
    seen_proxies: list[str | None] = []

    class _DiscoverStub:
        name = "binance"

        def parse_portfolio(self, raw: str) -> PortfolioKey | None:
            return PortfolioKey("binance", raw) if raw.isdigit() else None

        async def aclose(self) -> None:
            pass

        async def query_list(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int, int]:
            seen_proxies.append(kwargs.get("proxy_url"))
            if kwargs.get("proxy_url") == "http://bad:8080":
                raise RegionBlockedError("451")
            return [{"leadPortfolioId": "1234567890123456789", "nickname": "Alpha", "roi": "12", "pnl": "100"}], 1, 5

        async def get_detail(self, pid: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
            if kwargs.get("proxy_url") == "http://bad:8080":
                raise RegionBlockedError("451")
            return {"leadPortfolioId": pid, "nickname": "Alpha", "marginBalance": "1000", "copyAum": "5000"}, 5

        async def get_performance(self, _pid: str, **_kw: Any) -> tuple[dict[str, Any], int]:
            return {"roi": "12", "pnl": "100", "mdd": "5", "winRate": "70"}, 5

        async def get_chart_data(self, _pid: str, **_kw: Any) -> tuple[list[dict[str, Any]], int]:
            return [{"dateTime": 1000, "value": "10"}], 5

        async def get_transfers(self, _pid: str, **_kw: Any) -> tuple[list[TransferFact], int, int]:
            return [], 0, 5

        async def get_position_history(self, _pid: str, **_kw: Any) -> tuple[list[dict[str, Any]], int, int]:
            return [], 0, 5

        async def get_positions(self, _pid: str, **_kw: Any) -> tuple[list[PositionSnapshotItem], set[str], int]:
            return [], set(), 5

    with TestClient(app) as tc:
        app.state.binance = _DiscoverStub()
        assert tc.post("/api/auth/login", json={"username": "admin", "password": "test-strong-password-123"}).status_code == 200
        # Configure a broken primary proxy so Discover must fail over to DIRECT
        assert tc.post(
            "/api/settings/proxies",
            json={"name": "BadProxy", "protocol": "HTTP", "host": "bad", "port": 8080},
        ).status_code == 201

        res = tc.get("/api/discover/search?q=Alpha")
        assert res.status_code == 200
        assert res.json()["items"][0]["nickname"] == "Alpha"
        assert seen_proxies == ["http://bad:8080", None]

        prev = tc.get("/api/discover/preview/1234567890123456789")
        assert prev.status_code == 200
        assert prev.json()["candidate"]["nickname"] == "Alpha"
        assert prev.json()["aum_multiplier"] == "5"
