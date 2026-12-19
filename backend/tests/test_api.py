from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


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

    # Risk rule version bump
    rules = authed_client.get("/api/settings/rules").json()
    lev = next(r for r in rules if r["metric"] == "nominal_leverage")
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
