from __future__ import annotations

from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..models import AdminSession
from ..ports.exchange import ExchangeAdapter, ExchangeRegistry
from ..security import hash_session_token


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


def get_exchange_registry(request: Request) -> ExchangeRegistry:
    return request.app.state.exchanges  # type: ignore[no-any-return]


def get_binance(request: Request) -> ExchangeAdapter:
    return request.app.state.binance  # type: ignore[no-any-return]


def get_db(request: Request) -> Iterator[Session]:
    sf = request.app.state.session_factory
    session: Session = sf()
    try:
        yield session
    finally:
        session.close()


def _extract_raw_token(request: Request, cookie_name: str) -> str | None:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    cookie_val = request.cookies.get(cookie_name)
    if cookie_val:
        return cookie_val.strip()
    return None


def require_admin(
    request: Request,
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AdminSession:
    raw = _extract_raw_token(request, settings.session_cookie_name)
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录管理员账号")
    token_hash = hash_session_token(raw)
    ts = now_ms()
    admin_sess = session.scalar(
        select(AdminSession).where(
            AdminSession.token_hash == token_hash,
            AdminSession.revoked_at_ms.is_(None),
            AdminSession.expires_at_ms > ts,
        )
    )
    if admin_sess is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期或已注销，请重新登录")

    # Throttle last_seen update to at most once every 5 minutes to avoid SQLite write noise on GETs
    if ts - admin_sess.last_seen_at_ms > 300_000:
        with immediate_transaction(session):
            admin_sess.last_seen_at_ms = ts
    return admin_sess


def require_admin_short(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> str:
    """Authenticate without keeping a request-scoped DB Session open (for long-lived SSE streams)."""
    raw = _extract_raw_token(request, settings.session_cookie_name)
    if not raw:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录管理员账号")
    token_hash = hash_session_token(raw)
    ts = now_ms()
    sf = request.app.state.session_factory
    with sf() as session:
        admin_sess = session.scalar(
            select(AdminSession).where(
                AdminSession.token_hash == token_hash,
                AdminSession.revoked_at_ms.is_(None),
                AdminSession.expires_at_ms > ts,
            )
        )
        if admin_sess is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期或已注销，请重新登录")
        sess_id = str(admin_sess.id)
        if ts - admin_sess.last_seen_at_ms > 300_000:
            with immediate_transaction(session):
                admin_sess.last_seen_at_ms = ts
        return sess_id
