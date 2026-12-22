from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.db import immediate_transaction, now_ms
from app.main import create_app
from app.models import (
    AccountSnapshot,
    CopyistLifecycle,
    DailyEquityCashflow,
    FeedEvent,
    NotificationTarget,
    Operation,
    OrderRecord,
    OutboxTask,
    Position,
    PositionReport,
    ProjectionHead,
    ProjectionRun,
    ProxyNode,
    RiskHistory,
    RiskRule,
    RiskState,
    SubscriptionOverride,
    SyncState,
    Trader,
    TradingRound,
    TransferContextProjection,
    TransferRecord,
)


def test_pwa_defaults_and_no_telegram_group(authed_client: TestClient) -> None:
    # PWA target created without explicit topic flags -> defaults to ALL 3 True!
    pwa = authed_client.post(
        "/api/settings/targets/webpush",
        json={
            "label": "iPhone 16 Pro",
            "endpoint": "https://web.push.apple.com/test-sub-1",
            "p256dh": "BTestKey1234567890",
            "auth": "AuthSecret1234567890",
        },
    )
    assert pwa.status_code == 201
    p_data = pwa.json()
    assert p_data["default_position"] is True
    assert p_data["default_funds"] is True
    assert p_data["default_risk"] is True

    # Telegram group chat_id (negative) is rejected
    bad_tg = authed_client.post(
        "/api/settings/targets/telegram",
        json={"label": "Telegram 成交群", "chat_id": "-1001234567890"},
    )
    assert bad_tg.status_code == 400

    # Telegram private chat accepted
    good_tg = authed_client.post(
        "/api/settings/targets/telegram",
        json={"label": "Telegram 私聊", "chat_id": "987654321", "bot_token": "123:secret"},
    )
    assert good_tg.status_code == 201
    assert good_tg.json()["has_custom_token"] is True
    assert "secret" not in good_tg.text

    # VAPID public key auto-generated
    vk = authed_client.get("/api/settings/vapid-public-key")
    assert vk.status_code == 200
    assert len(vk.json()["public_key"]) > 40


def test_proxy_and_rules_endpoints(authed_client: TestClient) -> None:
    # Built-in DIRECT proxy exists and cannot be deleted
    proxies = authed_client.get("/api/settings/proxies").json()
    assert any(p["id"] == "DIRECT" and p["is_builtin"] for p in proxies)
    assert authed_client.delete("/api/settings/proxies/DIRECT").status_code == 400

    created = authed_client.post(
        "/api/settings/proxies",
        json={
            "name": "JP-1",
            "protocol": "SOCKS5",
            "host": "127.0.0.1",
            "port": 1080,
            "username": "u",
            "password": "super-secret-password",
            "region": "Tokyo",
        },
    )
    assert created.status_code == 201
    assert created.json()["has_password"] is True
    assert "super-secret-password" not in created.text

    # Batch import
    batch = authed_client.post(
        "/api/settings/proxies/batch",
        json={"lines": "http://10.0.0.1:8080#SG-1\nsocks5://a:b@10.0.0.2:1080#HK-1\n"},
    )
    assert batch.status_code == 201
    assert len(batch.json()) == 2

    # Risk rule version bump and strict numeric threshold validation
    rules = authed_client.get("/api/settings/rules").json()
    lev = next(r for r in rules if r["metric"] == "nominal_leverage")
    for bad_body in (
        {"trigger_value": ""},
        {"trigger_value": "abc"},
        {"trigger_value": "0"},
        {"trigger_value": "-5"},
        {"trigger_value": "5", "recover_value": "6"},
        {"recover_value": "-1"},
    ):
        assert authed_client.patch(f"/api/settings/rules/{lev['id']}", json=bad_body).status_code == 400
    upd = authed_client.patch(f"/api/settings/rules/{lev['id']}", json={"trigger_value": "8", "recover_value": "5"})
    assert upd.status_code == 200
    assert upd.json()["version"] == lev["version"] + 1


def test_demo_seed_endpoints(tmp_path: Path) -> None:
    cfg = Settings(
        admin_username="admin",
        admin_password="demo-password-123",
        database_path=str(tmp_path / "demo.sqlite3"),
        seed_demo=True,
        enable_market_ws=False,
    )
    with TestClient(create_app(cfg)) as tc:
        assert tc.post("/api/auth/login", json={"username": "admin", "password": "demo-password-123"}).status_code == 200
        traders = tc.get("/api/traders").json()
        assert len(traders) == 4
        targets = tc.get("/api/settings/targets").json()
        assert all("成交群" not in t["label"] for t in targets)

        nomal = tc.get("/api/traders/binance:demo-nomal").json()
        assert len(nomal["positions"]) == 2
        assert nomal["positions"][0]["mfe_pct"]
        summary = next(t for t in traders if t["id"] == nomal["id"])
        assert nomal["round_principal"] and nomal["principal_estimated"]
        for key in ("round_principal", "round_pnl_pct", "floating_pnl_pct", "nominal_leverage"):
            assert nomal[key] == summary[key]

        eq = tc.get("/api/traders/binance:demo-nomal/equity-cashflow?range=30D").json()
        assert len(eq["points"]) == 19
        assert len(eq["drawdown_zones"]) >= 1

        an = tc.get("/api/traders/binance:demo-nomal/analytics").json()
        assert any(s["symbol"] == "SOXLUSDT" for s in an["symbol_pnl"])
        assert "Top N" in an["copyist_cohorts"]["coverage_note"]
        assert "K 线" in an["mfe_mae"]["sampling_note"]
        assert an["range"] == "30D"
        assert an["kpis"]["displayed_roi"] == "1393.4"
        for period in ("7D", "30D", "90D", "180D"):
            params = {"range": period, "tz": "America/New_York"}
            report = tc.get("/api/traders/binance:demo-nomal/analytics", params=params).json()
            curve = tc.get("/api/traders/binance:demo-nomal/equity-cashflow", params=params).json()
            assert report["range"] == curve["range"] == period
            assert report["kpis"]["cumulative_pnl"] == curve["points"][-1]["cumulative_pnl"]
            assert report["kpis"]["displayed_roi"] == report["locked_denominator"]["displayed_roi_pct"]
            if period == "7D":
                assert len(curve["points"]) == 7
                assert curve["points"][0]["cumulative_pnl"] == curve["points"][0]["daily_pnl_change"]
                assert report["kpis"]["displayed_roi"] == "57.56"
                assert report["kpis"]["mdd"] == "26.2"
                assert report["kpis"]["total_copiers_pnl"] == "18500"
                assert report["copyist_cohorts"]["active_copiers"] == 120
                assert len(report["copyist_cohorts"]["cohorts"]) == 2
                assert report["cashflow_stats"]["total_deposit"] == "0"
                assert report["mfe_mae"]["sample_count"] < an["mfe_mae"]["sample_count"]
                assert report["entry_hours"]["total_entries"] < an["entry_hours"]["total_entries"]
                assert report["symbol_pnl"] != an["symbol_pnl"]

        feed = tc.get("/api/feed?topics=risk").json()
        assert any(e["id"] == "evt:demo:lz-transfer-2000" for e in feed["items"])

        landing = tc.get("/api/events/evt:demo:lz-transfer-2000").json()
        assert landing["event"]["has_risk"] is True
        assert landing["cashflow_profile"]["total_deposit"]

        orders = tc.get("/api/traders/binance:demo-nomal/orders").json()
        assert orders["total"] == 0 and orders["items"] == []


def test_delete_trader_purges_all_associated_data(tmp_path: Path) -> None:
    cfg = Settings(
        admin_username="admin",
        admin_password="delete-password-123",
        database_path=str(tmp_path / "delete.sqlite3"),
        enable_market_ws=False,
    )
    app = create_app(cfg)
    with TestClient(app) as tc:
        assert tc.post("/api/auth/login", json={"username": "admin", "password": "delete-password-123"}).status_code == 200
        sf = app.state.session_factory
        ts = now_ms()
        del_id = "binance:1111111111111111111"
        keep_id = "binance:2222222222222222222"

        with sf() as s, immediate_transaction(s):
            target = NotificationTarget(
                id="tg-del-test",
                channel="telegram",
                label="TG",
                destination="123456",
                created_at_ms=ts,
            )
            s.add(target)
            for tid, pid, name in ((del_id, "1111111111111111111", "ToDelete"), (keep_id, "2222222222222222222", "ToKeep")):
                s.add(
                    Trader(
                        id=tid,
                        portfolio_id=pid,
                        nickname=name,
                        sync_started_at_ms=ts,
                        created_at_ms=ts,
                    )
                )
            s.flush()
            for tid in (del_id, keep_id):
                s.add(
                    Position(
                        trader_id=tid,
                        symbol="BTCUSDT",
                        position_side="LONG",
                        lifecycle_id=f"lc:{tid}",
                        quantity="1",
                        entry_price="50000",
                        mark_price="50000",
                        opened_at_ms=ts,
                        updated_at_ms=ts,
                        mfe_at_ms=ts,
                        mae_at_ms=ts,
                    )
                )
                s.add(
                    Position(
                        source="binance",
                        trader_id=tid,
                        lifecycle_id=f"closed:{tid}",
                        symbol="ETHUSDT",
                        position_side="SHORT",
                        opened_at_ms=ts - 10_000,
                        closed_at_ms=ts,
                    )
                )
                s.add(
                    OrderRecord(
                        trader_id=tid,
                        source_id=f"ord:{tid}",
                        symbol="BTCUSDT",
                        side="BUY",
                        executed_qty="1",
                        avg_price="50000",
                        order_time_ms=ts,
                        order_update_time_ms=ts,
                    )
                )
                tr = TransferRecord(
                    trader_id=tid,
                    source_id=f"tr:{tid}",
                    occurred_at_ms=ts,
                    direction="DEPOSIT",
                    trans_type="LEAD_DEPOSIT",
                    amount="1000",
                )
                s.add(tr)
                s.add(DailyEquityCashflow(trader_id=tid, date_utc="2026-12-21"))
                s.add(
                    CopyistLifecycle(
                        trader_id=tid,
                        copy_portfolio_id=f"cp:{tid}",
                        nickname="Copier",
                        entry_time_ms=ts,
                        first_seen_at_ms=ts,
                        last_seen_at_ms=ts,
                    )
                )
                s.add(
                    Operation(
                        trader_id=tid, id="op", lifecycle_id=f"lc:{tid}", symbol="BTCUSDT", position_side="LONG",
                        side="BUY", action="ADD", started_at_ms=ts, ended_at_ms=ts, qty_before="1",
                        qty_after="2", avg_price="50000", quote_value="50000", parts_json="[]",
                    )
                )
                s.add(TradingRound(trader_id=tid, started_at_ms=ts, closed_at_ms=0, opening_balance="10000"))
                s.add(PositionReport(trader_id=tid, source_id=f"rep:{tid}", observed_at_ms=ts, payload_json="{}"))
                s.add(
                    AccountSnapshot(
                        trader_id=tid, round_start_ms=ts, as_of_ms=ts, collected_at_ms=ts,
                        balance_at_ms=ts, reason="poll", reference=f"snap:{tid}", estimated=False, data_json="{}",
                    )
                )
                s.add(
                    RiskRule(
                        id=f"override:{tid}:nominal_leverage",
                        trader_id=tid,
                        metric="nominal_leverage",
                        name="名义杠杆超限",
                        trigger_value="8",
                        recover_value="6",
                        updated_at_ms=ts,
                    )
                )
                s.add(
                    RiskState(
                        trader_id=tid,
                        rule_id="rule:nominal_leverage",
                        scope_key="portfolio",
                        triggered=True,
                        last_value="9",
                        last_transition_at_ms=ts,
                    )
                )
                s.add(
                    RiskHistory(
                        trader_id=tid,
                        rule_id="rule:nominal_leverage",
                        rule_name="名义杠杆超限",
                        metric="nominal_leverage",
                        transition="TRIGGERED",
                        observed_value="9",
                        threshold_value="8",
                        occurred_at_ms=ts,
                    )
                )
                evt_id = f"evt:{tid}"
                s.add(
                    FeedEvent(
                        id=evt_id,
                        trader_id=tid,
                        trader_name=tid,
                        primary_topic="position",
                        matched_topics_json='["position"]',
                        action="OPEN",
                        title="开仓",
                        summary="摘要",
                        occurred_at_ms=ts,
                        created_at_ms=ts,
                    )
                )
                s.add(
                    SubscriptionOverride(
                        trader_id=tid,
                        target_id=target.id,
                        topic="position",
                        state="on",
                        updated_at_ms=ts,
                    )
                )
                s.add(SyncState(trader_id=tid, stream="positions", lane="live"))
                run = ProjectionRun(
                    trader_id=tid,
                    name="transfer_context",
                    started_at_ms=ts,
                )
                s.add(run)
                s.flush()
                s.add(ProjectionHead(trader_id=tid, name="transfer_context", active_run_id=run.id))
                s.add(TransferContextProjection(run_id=run.id, transfer_id=tr.id))
                s.add(
                    OutboxTask(
                        event_id=evt_id,
                        target_id=target.id,
                        channel="telegram",
                        target_label="TG",
                        next_attempt_at_ms=ts,
                        created_at_ms=ts,
                    )
                )

        res = tc.delete(f"/api/traders/{del_id}")
        assert res.status_code == 200 and res.json() == {"ok": True}
        assert tc.delete(f"/api/traders/{del_id}").status_code == 404

        with sf() as s:
            assert s.get(Trader, del_id) is None
            assert s.get(Trader, keep_id) is not None
            for model in (
                Position,
                OrderRecord,
                TransferRecord,
                DailyEquityCashflow,
                CopyistLifecycle,
                Operation,
                TradingRound,
                PositionReport,
                AccountSnapshot,
                RiskRule,
                RiskState,
                RiskHistory,
                FeedEvent,
                SubscriptionOverride,
                SyncState,
                ProjectionRun,
                ProjectionHead,
            ):
                assert s.scalar(select(func.count()).select_from(model).where(model.trader_id == del_id)) == 0
                assert s.scalar(select(func.count()).select_from(model).where(model.trader_id == keep_id)) == (2 if model is Position else 1)
            assert s.scalar(select(func.count()).select_from(OutboxTask).where(OutboxTask.event_id == f"evt:{del_id}")) == 0
            assert s.scalar(select(func.count()).select_from(OutboxTask).where(OutboxTask.event_id == f"evt:{keep_id}")) == 1
            assert s.scalar(select(func.count()).select_from(TransferContextProjection)) == 1
            # Global rules, targets, and proxies remain intact
            assert (s.scalar(select(func.count()).select_from(RiskRule).where(RiskRule.trader_id.is_(None))) or 0) >= 4
            assert s.get(NotificationTarget, "tg-del-test") is not None
            assert s.get(ProxyNode, "DIRECT") is not None
