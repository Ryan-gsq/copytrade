from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import create_db_engine, create_session_factory, init_schema
from app.main import create_app
from app.services.bootstrap import ensure_bootstrap


@pytest.fixture()
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(
        admin_username="admin",
        admin_password="test-strong-password-123",
        session_ttl_days=30,
        secret_key="unit-test-secret-key-do-not-use-in-prod",
        database_path=str(tmp_path / "test.sqlite3"),
        seed_demo=False,
        enable_market_ws=False,
        merge_window_seconds=15,
    )


@pytest.fixture()
def session_factory(tmp_settings: Settings) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(tmp_settings)
    init_schema(engine, tmp_settings)
    sf = create_session_factory(engine)
    with sf() as session:
        ensure_bootstrap(session, tmp_settings)
    yield sf
    engine.dispose()


@pytest.fixture()
def client(tmp_settings: Settings) -> Iterator[TestClient]:
    app = create_app(tmp_settings)
    with TestClient(app) as tc:
        yield tc


@pytest.fixture()
def authed_client(client: TestClient) -> TestClient:
    resp = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "test-strong-password-123"},
    )
    assert resp.status_code == 200
    return client
