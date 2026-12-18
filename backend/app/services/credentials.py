from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from ..config import Settings
from ..models import AppSecret
from ..security import (
    InvalidEncryptionKey,
    decrypt_secret,
    encrypt_secret,
    generate_vapid_keypair,
    verify_vapid_keypair,
)

logger = logging.getLogger(__name__)

ADMIN_PASSWORD_HASH_KEY = "admin_password_hash"
VAPID_PUBLIC_SECRET = "vapid_public_key"
VAPID_PRIVATE_SECRET = "vapid_private_key"
DEFAULT_ADMIN_PASSWORD = "change-this-strong-password"


def load_stored_password_hash(session: Session, settings: Settings) -> str | None:
    """Return decrypted admin password hash if stored, None if absent.

    Raises InvalidEncryptionKey when ciphertext exists but cannot be decrypted — never falls back
    silently to the environment password.
    """
    row = session.get(AppSecret, ADMIN_PASSWORD_HASH_KEY)
    if row is None or not row.encrypted_value:
        return None
    val = decrypt_secret(row.encrypted_value, settings.resolved_secret_key())
    if not val:
        raise InvalidEncryptionKey("已保存的管理员密码哈希解密后为空")
    return val


def is_effective_password_default(session: Session, settings: Settings) -> bool:
    stored = load_stored_password_hash(session, settings)
    if stored is not None:
        return False
    return settings.admin_password == DEFAULT_ADMIN_PASSWORD


def verify_stored_secrets_readable(session: Session, settings: Settings) -> None:
    """Fail fast at startup if an existing admin password hash cannot be decrypted with SECRET_KEY."""
    load_stored_password_hash(session, settings)


def ensure_vapid_keypair(session: Session, settings: Settings, *, ts_ms: int) -> tuple[str, str, str]:
    """Load or generate the VAPID P-256 keypair inside an active write transaction.

    CRITICAL: If either encrypted row already exists in `app_secrets` and cannot be decrypted
    or paired, this raises InvalidEncryptionKey and NEVER overwrites the existing ciphertext.
    Returns (public_b64, private_pem, public_fingerprint).
    """
    if settings.vapid_public_key.strip() and settings.vapid_private_key.strip():
        pub = settings.vapid_public_key.strip()
        priv = settings.vapid_private_key.strip().replace("\\n", "\n")
        fp = verify_vapid_keypair(pub, priv)
        return pub, priv, fp

    secret_key = settings.resolved_secret_key()
    pub_row = session.get(AppSecret, VAPID_PUBLIC_SECRET)
    priv_row = session.get(AppSecret, VAPID_PRIVATE_SECRET)
    has_pub = pub_row is not None and bool(pub_row.encrypted_value)
    has_priv = priv_row is not None and bool(priv_row.encrypted_value)

    if has_pub or has_priv:
        if not (has_pub and has_priv):
            raise InvalidEncryptionKey("数据库中仅存在半对 VAPID 密钥，拒绝自动覆盖，请人工检查 app_secrets")
        assert pub_row is not None and priv_row is not None
        pub = decrypt_secret(pub_row.encrypted_value, secret_key)
        priv = decrypt_secret(priv_row.encrypted_value, secret_key)
        fp = verify_vapid_keypair(pub, priv)
        return pub, priv, fp

    pub, priv = generate_vapid_keypair()
    fp = verify_vapid_keypair(pub, priv)
    session.merge(
        AppSecret(
            key=VAPID_PUBLIC_SECRET,
            encrypted_value=encrypt_secret(pub, secret_key),
            updated_at_ms=ts_ms,
        )
    )
    session.merge(
        AppSecret(
            key=VAPID_PRIVATE_SECRET,
            encrypted_value=encrypt_secret(priv, secret_key),
            updated_at_ms=ts_ms,
        )
    )
    logger.info("Auto-generated persistent Web Push VAPID keypair (fp=%s)", fp)
    return pub, priv, fp


def get_vapid_keys(session: Session, settings: Settings) -> tuple[str, str]:
    if settings.vapid_public_key.strip() and settings.vapid_private_key.strip():
        return settings.vapid_public_key.strip(), settings.vapid_private_key.strip().replace("\\n", "\n")
    secret_key = settings.resolved_secret_key()
    pub_row = session.get(AppSecret, VAPID_PUBLIC_SECRET)
    priv_row = session.get(AppSecret, VAPID_PRIVATE_SECRET)
    if pub_row is None or priv_row is None or not pub_row.encrypted_value or not priv_row.encrypted_value:
        return "", ""
    return (
        decrypt_secret(pub_row.encrypted_value, secret_key),
        decrypt_secret(priv_row.encrypted_value, secret_key),
    )
