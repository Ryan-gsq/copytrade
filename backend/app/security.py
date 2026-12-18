from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


class CredentialError(Exception):
    """Base error for encrypted credential storage and verification."""


class InvalidEncryptionKey(CredentialError):
    """Raised when ciphertext exists in storage but cannot be decrypted or paired."""


class MissingCredential(CredentialError):
    """Raised when a required credential is absent and cannot be auto-created."""


_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}"), "bot<REDACTED>"),
    (re.compile(r"(?i)(authorization|cookie|set-cookie|ct_session)\s*[:=]\s*[^\s,;]+"), r"\1=<REDACTED>"),
    (re.compile(r"(?i)(https?|socks5h?)://([^:@\s/]+):([^@\s/]+)@"), r"\1://\2:<REDACTED>@"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*"), "Bearer <REDACTED>"),
    (re.compile(r"(https://[a-z0-9.-]*(?:push|notify|mozilla|googleapis|apple)[a-z0-9.-]*/[^\s]{12})[^\s]*", re.I), r"\1<REDACTED>"),
)


def sanitize_log_text(text: str) -> str:
    """Redact bot tokens, proxy credentials, cookies, bearer tokens, and push endpoint suffixes."""
    out = text
    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_log_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(sanitize_log_text(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {
                    k: (sanitize_log_text(v) if isinstance(v, str) else v) for k, v in record.args.items()
                }
        return True


def configure_logging(level_name: str = "INFO") -> None:
    """Configure root logging with redaction and silence httpx/httpcore URL INFO noise."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=False,
    )
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(f, SecretRedactingFilter) for f in root.filters):
        root.addFilter(SecretRedactingFilter())
    for handler in root.handlers:
        if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
            handler.addFilter(SecretRedactingFilter())
    # Prevent Telegram Bot API URLs (which contain bot tokens) from leaking at INFO level
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _fernet_from_secret(secret_key: str) -> Fernet:
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str, secret_key: str) -> str:
    if not plaintext:
        return ""
    return _fernet_from_secret(secret_key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str, secret_key: str) -> str:
    """Decrypt Fernet ciphertext; raises InvalidEncryptionKey if non-empty ciphertext cannot be decrypted."""
    if not ciphertext:
        return ""
    try:
        return _fernet_from_secret(secret_key).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise InvalidEncryptionKey("无法使用当前 SECRET_KEY 解密已保存的凭据，请核对密钥配置") from exc


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    used_salt = salt or secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=used_salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${base64.b64encode(used_salt).decode('ascii')}${base64.b64encode(derived).decode('ascii')}"


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False
    if stored.startswith("scrypt$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        try:
            salt = base64.b64decode(parts[1])
            expected = base64.b64decode(parts[2])
        except ValueError:
            return False
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(derived, expected)
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


def generate_session_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(36)
    return raw, hash_session_token(raw)


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def session_expiry(ttl_seconds: int, *, now: datetime | None = None) -> datetime:
    base = now or datetime.now(UTC)
    return base + timedelta(seconds=ttl_seconds)


def generate_vapid_keypair() -> tuple[str, str]:
    """Generate (public_key_b64url, private_key_pem) for Web Push VAPID (P-256)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_b64 = base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode("ascii")
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return public_b64, private_pem


def verify_vapid_keypair(public_b64: str, private_pem: str) -> str:
    """Verify P-256 VAPID public/private pairing and return a short SHA-256 fingerprint."""
    if not public_b64 or not private_pem:
        raise InvalidEncryptionKey("VAPID 公私钥不完整")
    try:
        key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise InvalidEncryptionKey("VAPID 私钥不是有效的 P-256 密钥")
        derived_pub = key.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        derived_b64 = base64.urlsafe_b64encode(derived_pub).rstrip(b"=").decode("ascii")
    except InvalidEncryptionKey:
        raise
    except Exception as exc:
        raise InvalidEncryptionKey("VAPID 私钥解析失败") from exc
    if not hmac.compare_digest(derived_b64, public_b64.strip().rstrip("=")):
        raise InvalidEncryptionKey("VAPID 公私钥不匹配")
    return hashlib.sha256(derived_b64.encode("ascii")).hexdigest()[:16]


def mask_secret(value: str | None) -> str | None:
    if not value:
        return None
    if len(value) <= 6:
        return "••••"
    return f"{value[:3]}••••{value[-2:]}"
