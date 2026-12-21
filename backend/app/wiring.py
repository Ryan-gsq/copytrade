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
from .ports.exchange import ExchangeAdapter


@dataclass
class AppRuntime:
    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    exchange: ExchangeAdapter
    market_cache: MarkPriceCache

    async def aclose(self) -> None:
        await self.exchange.aclose()
        self.engine.dispose()


def build_channel_adapters(settings: Settings, vapid_private_key: str) -> dict[str, ChannelAdapter]:
    return {
        "telegram": TelegramAdapter(settings.telegram_bot_token),
        "webpush": WebPushAdapter(vapid_private_key=vapid_private_key, vapid_subject=settings.vapid_subject),
    }


def build_runtime(settings: Settings) -> AppRuntime:
    """Construct shared database, exchange adapter, and live mark-price cache."""
    if not settings.auto_migrate:
        settings.resolved_secret_key(allow_create=False)
    engine = create_db_engine(settings)
    init_schema(engine, settings)
    sf = create_session_factory(engine)
    return AppRuntime(
        settings=settings,
        engine=engine,
        session_factory=sf,
        exchange=BinanceAdapter(),
        market_cache=MarkPriceCache(),
    )
