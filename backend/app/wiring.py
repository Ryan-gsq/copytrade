from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from .adapters.binance import BinanceAdapter
from .adapters.market_ws import MarkPriceCache
from .adapters.telegram import TelegramAdapter
from .adapters.webpush import WebPushAdapter
from .config import Settings
from .db import create_db_engine, create_session_factory, init_schema
from .ports.channel import ChannelAdapter
from .ports.exchange import ExchangeAdapter, ExchangeRegistry


@dataclass
class AppRuntime:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    exchanges: ExchangeRegistry
    market_cache: MarkPriceCache

    @property
    def default_exchange(self) -> ExchangeAdapter:
        return self.exchanges.default()

    async def aclose(self) -> None:
        await self.exchanges.aclose_all()
        self.engine.dispose()


def build_exchange_registry() -> ExchangeRegistry:
    registry = ExchangeRegistry()
    registry.register(BinanceAdapter(), name="binance")
    return registry


def build_channel_adapters(settings: Settings, vapid_private_key: str) -> dict[str, ChannelAdapter]:
    return {
        "telegram": TelegramAdapter(settings.telegram_bot_token),
        "webpush": WebPushAdapter(vapid_private_key=vapid_private_key, vapid_subject=settings.vapid_subject),
    }


def build_runtime(settings: Settings) -> AppRuntime:
    """Construct shared database, exchange registry, and live mark-price cache."""
    if not settings.auto_migrate:
        settings.resolved_secret_key(allow_create=False)
    engine = create_db_engine(settings)
    init_schema(engine, settings)
    sf = create_session_factory(engine)
    return AppRuntime(
        settings=settings,
        engine=engine,
        session_factory=sf,
        exchanges=build_exchange_registry(),
        market_cache=MarkPriceCache(),
    )
