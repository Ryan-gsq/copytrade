from __future__ import annotations

import hmac
import math
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..domain.types import ms_to_iso
from ..models import AdminSession, AppSecret
from ..schemas import AuthUserResponse, ChangePasswordRequest, LoginRequest, LoginResponse
from ..security import (
    InvalidEncryptionKey,
    encrypt_secret,
    generate_session_token,
    hash_password,
    session_expiry,
    verify_password,
)
from ..services.credentials import (
    ADMIN_PASSWORD_HASH_KEY,
    DEFAULT_ADMIN_PASSWORD,
    load_stored_password_hash,
)
from .deps import get_app_settings, get_db, require_admin

router = APIRouter(prefix="/api/auth", tags=["auth"])


LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_FAILURES = 5
LOGIN_BASE_LOCKOUT_SECONDS = 30.0
LOGIN_MAX_LOCKOUT_SECONDS = 900.0
LOGIN_TRACKER_MAX_KEYS = 10_000


def _login_tracker(request: Request) -> tuple[dict[tuple[str, str], list[float]], dict[tuple[str, str], tuple[float, int]]]:
    state = request.app.state
    failures: dict[tuple[str, str], list[float]] | None = getattr(state, "_login_failures", None)
    lockouts: dict[tuple[str, str], tuple[float, int]] | None = getattr(state, "_login_lockouts", None)
    if failures is None:
        failures = {}
        state._login_failures = failures
    if lockouts is None:
        lockouts = {}
        state._login_lockouts = lockouts
    return failures, lockouts


def _prune_tracker(
    failures: dict[tuple[str, str], list[float]],
    lockouts: dict[tuple[str, str], tuple[float, int]],
    now: float,
) -> None:
    if len(failures) + len(lockouts) <= LOGIN_TRACKER_MAX_KEYS:
        return
    cutoff = now - LOGIN_WINDOW_SECONDS
    for k in [k for k, v in failures.items() if not v or v[-1] < cutoff]:
        failures.pop(k, None)
    for k in [k for k, (until, _) in lockouts.items() if until <= now]:
        lockouts.pop(k, None)


def _check_login_rate_limit(request: Request, key: tuple[str, str]) -> None:
    failures, lockouts = _login_tracker(request)
    now = time.monotonic()
    _prune_tracker(failures, lockouts, now)
    lock = lockouts.get(key)
    if lock is not None:
        until, _strikes = lock
        if now < until:
            retry_after = max(1, math.ceil(until - now))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"登录失败次数过多，请在 {retry_after} 秒后重试",
                headers={"Retry-After": str(retry_after)},
            )
    recent = [ts for ts in failures.get(key, []) if now - ts < LOGIN_WINDOW_SECONDS]
    if recent:
        failures[key] = recent
    else:
        failures.pop(key, None)
    if len(recent) >= LOGIN_MAX_FAILURES:
        strikes = (lock[1] if lock is not None else 0) + 1
        backoff = min(LOGIN_MAX_LOCKOUT_SECONDS, LOGIN_BASE_LOCKOUT_SECONDS * (2 ** (strikes - 1)))
        lockouts[key] = (now + backoff, strikes)
        failures.pop(key, None)
        retry_after = max(1, math.ceil(backoff))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录失败次数过多，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )


def _record_login_failure(request: Request, key: tuple[str, str]) -> None:
    failures, _ = _login_tracker(request)
    now = time.monotonic()
    recent = [ts for ts in failures.get(key, []) if now - ts < LOGIN_WINDOW_SECONDS]
    recent.append(now)
    failures[key] = recent


def _reset_login_failures(request: Request, key: tuple[str, str]) -> None:
    failures, lockouts = _login_tracker(request)
    failures.pop(key, None)
    lockouts.pop(key, None)


def _get_stored_password(session: Session, settings: Settings) -> tuple[str, bool]:
    """Return (stored_hash_or_plain, is_default_warning). Never falls back to env on decrypt failure."""
    try:
        stored = load_stored_password_hash(session, settings)
    except InvalidEncryptionKey as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="密钥配置异常，无法验证管理员凭据，请检查 SECRET_KEY",
        ) from exc
    if stored is not None:
        return stored, False
    is_default = settings.admin_password == DEFAULT_ADMIN_PASSWORD
    return settings.admin_password, is_default


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https"


@router.post("/login", response_model=LoginResponse)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LoginResponse:
    client_ip = request.client.host if request.client else "unknown"
    rate_key = (client_ip, body.username.strip())
    _check_login_rate_limit(request, rate_key)

    user_ok = hmac.compare_digest(body.username.strip().encode("utf-8"), settings.admin_username.strip().encode("utf-8"))
    stored_pw, is_default = _get_stored_password(session, settings)
    pw_ok = verify_password(body.password, stored_pw)
    if not (user_ok and pw_ok):
        _record_login_failure(request, rate_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")

    _reset_login_failures(request, rate_key)

    now_dt = datetime.now(UTC)
    exp_dt = session_expiry(settings.session_ttl_seconds, now=now_dt)
    ts = int(now_dt.timestamp() * 1000)
    exp_ms = int(exp_dt.timestamp() * 1000)
    raw_token, token_hash = generate_session_token()
    ua = (request.headers.get("user-agent") or "")[:500]

    with immediate_transaction(session):
        session.add(
            AdminSession(
                username=settings.admin_username.strip(),
                token_hash=token_hash,
                user_agent=ua or None,
                created_at_ms=ts,
                expires_at_ms=exp_ms,
                last_seen_at_ms=ts,
            )
        )

    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=settings.session_ttl_seconds,
        expires=exp_dt,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
    )
    return LoginResponse(
        username=settings.admin_username.strip(),
        expires_at=exp_dt.isoformat().replace("+00:00", "Z"),
        session_ttl_days=settings.session_ttl_days,
        default_password_warning=is_default,
        access_token=raw_token,
    )


@router.get("/me", response_model=AuthUserResponse)
def me(
    admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthUserResponse:
    _, is_default = _get_stored_password(session, settings)
    return AuthUserResponse(
        username=admin.username,
        expires_at=ms_to_iso(admin.expires_at_ms) or "",
        session_ttl_days=settings.session_ttl_days,
        default_password_warning=is_default,
    )


@router.post("/logout")
def logout(
    response: Response,
    admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, bool]:
    with immediate_transaction(session):
        admin.revoked_at_ms = now_ms()
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    return {"ok": True}


@router.post("/change-password")
def change_password(
    body: ChangePasswordRequest,
    admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, bool]:
    stored_pw, _ = _get_stored_password(session, settings)
    if not verify_password(body.current_password, stored_pw):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="当前密码不正确")
    new_hash = hash_password(body.new_password)
    ts = now_ms()
    with immediate_transaction(session):
        session.merge(
            AppSecret(
                key=ADMIN_PASSWORD_HASH_KEY,
                encrypted_value=encrypt_secret(new_hash, settings.resolved_secret_key()),
                updated_at_ms=ts,
            )
        )
        session.execute(
            update(AdminSession)
            .where(AdminSession.id != admin.id, AdminSession.revoked_at_ms.is_(None))
            .values(revoked_at_ms=ts)
        )
    return {"ok": True}
