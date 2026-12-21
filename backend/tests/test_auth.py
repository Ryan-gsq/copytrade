from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient


def test_login_30_day_token_and_logout(client: TestClient) -> None:
    # Unauthenticated blocked
    assert client.get("/api/traders").status_code == 401
    # Public health allowed
    assert client.get("/api/health").status_code == 200

    # Wrong password rejected
    bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    # Valid login
    ok = client.post("/api/auth/login", json={"username": "admin", "password": "test-strong-password-123"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["username"] == "admin"
    assert body["session_ttl_days"] == 30
    assert body["access_token"]
    exp = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
    delta_days = (exp - datetime.now(UTC)).total_seconds() / 86400
    assert 29.9 <= delta_days <= 30.1

    set_cookie = ok.headers.get("set-cookie", "")
    assert "ct_session=" in set_cookie
    assert "Max-Age=2592000" in set_cookie
    assert "HttpOnly" in set_cookie

    # Cookie auth works
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["username"] == "admin"

    # Bearer token also works without cookie
    token = body["access_token"]
    client.cookies.clear()
    assert client.get("/api/auth/me").status_code == 401
    bearer_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert bearer_me.status_code == 200

    # Logout revokes token
    out = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_change_password(authed_client: TestClient) -> None:
    # Create a second independent session representing another device
    other_login = authed_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "test-strong-password-123"},
    )
    assert other_login.status_code == 200
    other_token = other_login.json()["access_token"]

    # Log in again so authed_client holds a distinct current session cookie
    cur_login = authed_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "test-strong-password-123"},
    )
    assert cur_login.status_code == 200

    resp = authed_client.post(
        "/api/auth/change-password",
        json={"current_password": "test-strong-password-123", "new_password": "new-secure-password-456"},
    )
    assert resp.status_code == 200
    # Current session remains active while other device's session is revoked immediately
    assert authed_client.get("/api/auth/me").status_code == 200
    assert authed_client.get("/api/auth/me", headers={"Authorization": f"Bearer {other_token}"}).status_code == 401

    authed_client.cookies.clear()
    assert authed_client.post("/api/auth/login", json={"username": "admin", "password": "test-strong-password-123"}).status_code == 401
    assert authed_client.post("/api/auth/login", json={"username": "admin", "password": "new-secure-password-456"}).status_code == 200
