from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    admin_username: str = "admin"
    admin_password: str = "change-this-strong-password"
    session_ttl_days: int = 30
    session_cookie_name: str = "ct_session"

    secret_key: str = ""
    database_path: str = "./data/copytrade.sqlite3"

    telegram_bot_token: str = ""
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@copytrade.local"

    site_address: str = ":80"
    seed_demo: bool = False
    merge_window_seconds: int = 15
    enable_market_ws: bool = True
    log_level: str = "INFO"
    tz: str = "Asia/Shanghai"
    auto_migrate: bool = True

    cors_origins: str = ""
    trusted_proxy_ips: str = "127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

    @property
    def is_public_deployment(self) -> bool:
        addr = self.site_address.strip().lower()
        if not addr or addr.startswith(":"):
            return False
        for host in ("http://", "https://"):
            if addr.startswith(host):
                addr = addr[len(host) :]
        host_only = addr.split("/")[0].split(":")[0]
        return host_only not in ("", "localhost", "127.0.0.1")

    @property
    def db_file(self) -> Path:
        return Path(self.database_path).expanduser().resolve()

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_path == ":memory:":
            return "sqlite:///:memory:"
        return f"sqlite:///{self.db_file.as_posix()}"

    @property
    def session_ttl_seconds(self) -> int:
        return max(1, self.session_ttl_days) * 86400

    def resolved_secret_key(self, *, allow_create: bool = True) -> str:
        if self.secret_key.strip():
            return self.secret_key.strip()
        if self.database_path == ":memory:":
            return "in-memory-ephemeral-secret-key-for-tests-only"
        key_path = self.db_file.parent / ".secret_key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if key_path.exists():
            val = key_path.read_text(encoding="utf-8").strip()
            if val:
                return val
        if not allow_create:
            raise RuntimeError("SECRET_KEY 未配置且 .secret_key 文件不存在，请先执行 migrate 初始化")
        generated = secrets.token_urlsafe(48)
        try:
            # Atomic exclusive creation eliminates concurrent api/worker initialization races
            fd = os.open(str(key_path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                os.write(fd, generated.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
            return generated
        except FileExistsError:
            val = key_path.read_text(encoding="utf-8").strip()
            if val:
                return val
            raise RuntimeError(".secret_key 文件存在但为空，请检查持久化密钥文件") from None


@lru_cache
def get_settings() -> Settings:
    return Settings()
